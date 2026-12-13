"""Unit tests for SQLite persistence, price variation tracking, alerts, and runner orchestration."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from adapters.base_adapter import BaseScraperAdapter, ProductItem
from core.database import PriceDatabase
from core.exporter import ReportExporter
from core.notifier import ConsoleNotifier, NotificationManager
from core.runner import MonitoringRunner


class _StubAdapter(BaseScraperAdapter):
    """Offline deterministic adapter for testing MonitoringRunner end-to-end."""

    adapter_name = "stub_store"
    base_url = "https://example.test"

    def __init__(self, batches: list[list[ProductItem]]) -> None:
        self._batches = list(batches)
        self.calls = 0

    def fetch_catalog(self, max_pages: int = 1) -> list[ProductItem]:
        idx = min(self.calls, len(self._batches) - 1)
        self.calls += 1
        return self._batches[idx]

    def parse_product(self, raw_html: str) -> ProductItem:  # pragma: no cover - unused in stub
        raise NotImplementedError


def test_zero_config_schema_and_initial_insert(
    memory_db: PriceDatabase, sample_products: list[ProductItem]
) -> None:
    first = sample_products[0]
    result = memory_db.record_product(first, drop_threshold_pct=5.0)

    assert result.is_new is True
    assert result.price_direction == "new"
    assert result.alerts == []

    stored = memory_db.get_product(first.sku)
    assert stored is not None
    assert stored["title"] == "A Light in the Attic"
    assert stored["current_price"] == 51.77

    history = memory_db.get_price_history(first.sku)
    assert len(history) == 1
    assert history[0]["price"] == 51.77


def test_price_drop_below_threshold_does_not_alert(
    memory_db: PriceDatabase, sample_products: list[ProductItem]
) -> None:
    base = sample_products[0]  # 51.77
    memory_db.record_product(base, drop_threshold_pct=5.0)

    minor_drop = replace(base, price=50.50, scraped_at="2026-01-02T10:00:00+00:00")  # ~ -2.45%
    result = memory_db.record_product(minor_drop, drop_threshold_pct=5.0)

    assert result.is_new is False
    assert result.price_direction == "down"
    assert result.change_pct == -2.45
    assert result.alerts == []
    assert memory_db.get_recent_alerts() == []
    assert len(memory_db.get_price_history(base.sku)) == 2


def test_price_drop_above_threshold_triggers_and_persists_alert(
    memory_db: PriceDatabase, sample_products: list[ProductItem]
) -> None:
    base = sample_products[0]  # 51.77
    memory_db.record_product(base, drop_threshold_pct=5.0)

    discounted = replace(base, price=41.42, scraped_at="2026-01-02T10:00:00+00:00")  # -19.99%
    result = memory_db.record_product(discounted, drop_threshold_pct=5.0)

    assert result.price_direction == "down"
    assert result.change_pct is not None and result.change_pct <= -19.9
    assert len(result.alerts) == 1

    alert = result.alerts[0]
    assert alert.alert_type == "PRICE_DROP"
    assert alert.old_price == 51.77
    assert alert.new_price == 41.42
    assert alert.id is not None

    persisted_alerts = memory_db.get_recent_alerts()
    assert len(persisted_alerts) == 1
    assert persisted_alerts[0].sku == base.sku
    assert persisted_alerts[0].alert_type == "PRICE_DROP"


def test_price_increase_and_stock_change_detection(
    memory_db: PriceDatabase, sample_products: list[ProductItem]
) -> None:
    base = sample_products[1]  # 53.74, In stock
    memory_db.record_product(base, drop_threshold_pct=5.0)

    updated = replace(
        base,
        price=60.00,
        stock_status="Out of stock",
        scraped_at="2026-01-03T10:00:00+00:00",
    )
    result = memory_db.record_product(updated, drop_threshold_pct=5.0, alert_on_increase=True)

    assert result.price_direction == "up"
    assert result.stock_changed is True
    alert_types = {a.alert_type for a in result.alerts}
    assert alert_types == {"PRICE_INCREASE", "STOCK_CHANGE"}


def test_monitoring_runner_end_to_end_pipeline(
    memory_db: PriceDatabase,
    sample_products: list[ProductItem],
    tmp_path: Path,
) -> None:
    discounted_batch = [
        replace(sample_products[0], price=40.00, scraped_at="2026-01-02T10:00:00+00:00"),
        replace(sample_products[1], stock_status="Out of stock", scraped_at="2026-01-02T10:00:00+00:00"),
    ]
    adapter = _StubAdapter(batches=[sample_products, discounted_batch])

    captured_lines: list[str] = []
    notifier = NotificationManager([ConsoleNotifier(output_fn=captured_lines.append)])
    exporter = ReportExporter(export_dir=tmp_path)

    runner = MonitoringRunner(
        adapter=adapter,
        database=memory_db,
        notifier=notifier,
        exporter=exporter,
        sleep_fn=lambda _: None,
    )

    first_summary = runner.run(pages=1, threshold_pct=5.0, export_format="none")
    assert first_summary.total_scraped == 2
    assert first_summary.new_products == 2
    assert first_summary.alerts == []

    second_summary = runner.run(pages=1, threshold_pct=5.0, export_format="both")
    assert second_summary.price_drops == 1
    assert second_summary.stock_changes == 1
    assert len(second_summary.alerts) == 2
    assert len(second_summary.exported_files) == 2
    assert all(p.exists() for p in second_summary.exported_files)
    assert any("[PRICE DROP]" in line for line in captured_lines)
    assert any("[STOCK CHANGE]" in line for line in captured_lines)
