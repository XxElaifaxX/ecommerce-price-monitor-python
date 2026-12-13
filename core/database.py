"""SQLite persistence layer for products, price history, and price-change alerts."""

from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Sequence

from adapters.base_adapter import ProductItem, utc_now_iso


def _to_decimal(value: float | Decimal) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@dataclass(slots=True)
class PriceAlert:
    """Represents a detected price drop, price increase, or availability change."""

    sku: str
    title: str
    alert_type: str  # "PRICE_DROP" | "PRICE_INCREASE" | "STOCK_CHANGE"
    old_price: float | None
    new_price: float | None
    change_pct: float | None
    old_stock: str | None
    new_stock: str | None
    currency: str
    url: str
    created_at: str
    id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class RecordResult:
    """Detailed outcome of persisting a single `ProductItem` observation."""

    sku: str
    is_new: bool
    price_direction: str  # "new" | "unchanged" | "down" | "up"
    old_price: float | None
    new_price: float
    change_pct: float | None
    stock_changed: bool
    alerts: list[PriceAlert]


SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS products (
    sku TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    category TEXT NOT NULL,
    currency TEXT NOT NULL,
    current_price REAL NOT NULL,
    stock_status TEXT NOT NULL,
    url TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS price_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sku TEXT NOT NULL,
    price REAL NOT NULL,
    currency TEXT NOT NULL,
    stock_status TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    FOREIGN KEY (sku) REFERENCES products (sku) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS price_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sku TEXT NOT NULL,
    title TEXT NOT NULL,
    alert_type TEXT NOT NULL,
    old_price REAL,
    new_price REAL,
    change_pct REAL,
    old_stock TEXT,
    new_stock TEXT,
    currency TEXT NOT NULL,
    url TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (sku) REFERENCES products (sku) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_price_history_sku_time
    ON price_history (sku, recorded_at);

CREATE INDEX IF NOT EXISTS idx_price_alerts_sku_time
    ON price_alerts (sku, created_at);
"""


class PriceDatabase:
    """Zero-config SQLite tracker with WAL concurrency, busy_timeout, and atomic batch commits.

    Supports both on-disk SQLite files (creating parent folders automatically)
    and `:memory:` databases for fast, isolated unit tests.
    """

    def __init__(self, db_path: str | Path = "data/price_monitor.db") -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

        self._conn = sqlite3.connect(self.db_path, timeout=10.0)
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute("PRAGMA foreign_keys = ON;")
            self._conn.execute("PRAGMA busy_timeout = 5000;")
            if self.db_path != ":memory:":
                self._conn.execute("PRAGMA journal_mode = WAL;")
            self.initialize_schema()
        except Exception:
            self._conn.close()
            raise

    def initialize_schema(self) -> None:
        """Create required tables and indexes if they do not yet exist."""
        with self._conn:
            self._conn.executescript(SCHEMA_SQL)

    def _record_product_in_tx(
        self,
        cur: sqlite3.Cursor,
        item: ProductItem,
        *,
        drop_threshold_pct: float,
        alert_on_increase: bool,
    ) -> RecordResult:
        """Execute read + upsert + alert generation inside an active transaction."""
        now = item.scraped_at or utc_now_iso()
        new_price_dec = _to_decimal(item.price)
        new_price_val = float(new_price_dec)
        threshold_dec = _to_decimal(drop_threshold_pct)

        existing = cur.execute(
            "SELECT current_price, stock_status FROM products WHERE sku = ?",
            (item.sku,),
        ).fetchone()

        if existing is None:
            cur.execute(
                """
                INSERT INTO products (
                    sku, title, category, currency, current_price,
                    stock_status, url, first_seen_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item.sku,
                    item.title,
                    item.category,
                    item.currency,
                    new_price_val,
                    item.stock_status,
                    item.url,
                    now,
                    now,
                ),
            )
            cur.execute(
                """
                INSERT INTO price_history (sku, price, currency, stock_status, recorded_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (item.sku, new_price_val, item.currency, item.stock_status, now),
            )
            return RecordResult(
                sku=item.sku,
                is_new=True,
                price_direction="new",
                old_price=None,
                new_price=new_price_val,
                change_pct=None,
                stock_changed=False,
                alerts=[],
            )

        old_price_dec = _to_decimal(float(existing["current_price"]))
        old_price_val = float(old_price_dec)
        old_stock = str(existing["stock_status"])

        change_pct_dec: Decimal | None = None
        if old_price_dec > Decimal("0"):
            change_pct_dec = (
                ((new_price_dec - old_price_dec) / old_price_dec) * Decimal("100")
            ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        change_pct = float(change_pct_dec) if change_pct_dec is not None else None

        if new_price_dec < old_price_dec:
            direction = "down"
        elif new_price_dec > old_price_dec:
            direction = "up"
        else:
            direction = "unchanged"

        stock_changed = old_stock.strip().lower() != item.stock_status.strip().lower()
        alerts: list[PriceAlert] = []

        cur.execute(
            """
            UPDATE products
            SET title = ?, category = ?, currency = ?, current_price = ?,
                stock_status = ?, url = ?, last_seen_at = ?
            WHERE sku = ?
            """,
            (
                item.title,
                item.category,
                item.currency,
                new_price_val,
                item.stock_status,
                item.url,
                now,
                item.sku,
            ),
        )
        cur.execute(
            """
            INSERT INTO price_history (sku, price, currency, stock_status, recorded_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (item.sku, new_price_val, item.currency, item.stock_status, now),
        )

        # Price drop alert when discount meets or exceeds threshold
        if direction == "down" and change_pct_dec is not None and abs(change_pct_dec) >= threshold_dec:
            alerts.append(
                self._insert_alert(
                    cur,
                    PriceAlert(
                        sku=item.sku,
                        title=item.title,
                        alert_type="PRICE_DROP",
                        old_price=old_price_val,
                        new_price=new_price_val,
                        change_pct=change_pct,
                        old_stock=old_stock,
                        new_stock=item.stock_status,
                        currency=item.currency,
                        url=item.url,
                        created_at=now,
                    ),
                )
            )

        # Optional price increase alert
        if (
            alert_on_increase
            and direction == "up"
            and change_pct_dec is not None
            and change_pct_dec >= threshold_dec
        ):
            alerts.append(
                self._insert_alert(
                    cur,
                    PriceAlert(
                        sku=item.sku,
                        title=item.title,
                        alert_type="PRICE_INCREASE",
                        old_price=old_price_val,
                        new_price=new_price_val,
                        change_pct=change_pct,
                        old_stock=old_stock,
                        new_stock=item.stock_status,
                        currency=item.currency,
                        url=item.url,
                        created_at=now,
                    ),
                )
            )

        # Stock availability transition alert
        if stock_changed:
            alerts.append(
                self._insert_alert(
                    cur,
                    PriceAlert(
                        sku=item.sku,
                        title=item.title,
                        alert_type="STOCK_CHANGE",
                        old_price=old_price_val,
                        new_price=new_price_val,
                        change_pct=change_pct,
                        old_stock=old_stock,
                        new_stock=item.stock_status,
                        currency=item.currency,
                        url=item.url,
                        created_at=now,
                    ),
                )
            )

        return RecordResult(
            sku=item.sku,
            is_new=False,
            price_direction=direction,
            old_price=old_price_val,
            new_price=new_price_val,
            change_pct=change_pct,
            stock_changed=stock_changed,
            alerts=alerts,
        )

    def record_product(
        self,
        item: ProductItem,
        *,
        drop_threshold_pct: float = 5.0,
        alert_on_increase: bool = False,
    ) -> RecordResult:
        """Atomically read, upsert product state, append history, and emit alerts."""
        with self._conn:
            cur = self._conn.cursor()
            return self._record_product_in_tx(
                cur,
                item,
                drop_threshold_pct=drop_threshold_pct,
                alert_on_increase=alert_on_increase,
            )

    def record_batch(
        self,
        items: Sequence[ProductItem],
        *,
        drop_threshold_pct: float = 5.0,
        alert_on_increase: bool = False,
    ) -> list[RecordResult]:
        """Persist an entire batch of scraped items inside one single atomic SQLite transaction."""
        results: list[RecordResult] = []
        with self._conn:
            cur = self._conn.cursor()
            for item in items:
                results.append(
                    self._record_product_in_tx(
                        cur,
                        item,
                        drop_threshold_pct=drop_threshold_pct,
                        alert_on_increase=alert_on_increase,
                    )
                )
        return results

    @staticmethod
    def _insert_alert(cursor: sqlite3.Cursor, alert: PriceAlert) -> PriceAlert:
        cursor.execute(
            """
            INSERT INTO price_alerts (
                sku, title, alert_type, old_price, new_price, change_pct,
                old_stock, new_stock, currency, url, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                alert.sku,
                alert.title,
                alert.alert_type,
                alert.old_price,
                alert.new_price,
                alert.change_pct,
                alert.old_stock,
                alert.new_stock,
                alert.currency,
                alert.url,
                alert.created_at,
            ),
        )
        alert.id = int(cursor.lastrowid) if cursor.lastrowid is not None else None
        return alert

    def get_product(self, sku: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM products WHERE sku = ?", (sku,)).fetchone()
        return dict(row) if row else None

    def get_all_products(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM products ORDER BY last_seen_at DESC, sku ASC").fetchall()
        return [dict(row) for row in rows]

    def get_price_history(self, sku: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM price_history WHERE sku = ? ORDER BY id ASC",
            (sku,),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_recent_alerts(self, limit: int = 50) -> list[PriceAlert]:
        rows = self._conn.execute(
            "SELECT * FROM price_alerts ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            PriceAlert(
                id=int(row["id"]),
                sku=str(row["sku"]),
                title=str(row["title"]),
                alert_type=str(row["alert_type"]),
                old_price=row["old_price"],
                new_price=row["new_price"],
                change_pct=row["change_pct"],
                old_stock=row["old_stock"],
                new_stock=row["new_stock"],
                currency=str(row["currency"]),
                url=str(row["url"]),
                created_at=str(row["created_at"]),
            )
            for row in rows
        ]

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> PriceDatabase:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()
