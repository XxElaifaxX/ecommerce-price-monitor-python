"""Security (AppSec) and regression tests for Ecommerce Price Monitor (Plan #3)."""

from __future__ import annotations

import csv
from decimal import Decimal
import json
import logging
from pathlib import Path

import httpx
import openpyxl
import pytest

from adapters.base_adapter import ProductItem
from adapters.demo_books_adapter import DemoBooksAdapter
from config import AppConfig
from core.database import PriceAlert, PriceDatabase
from core.exporter import ReportExporter, sanitize_export_url, sanitize_spreadsheet_cell
from core.notifier import (
    NotificationManager,
    TelegramNotifier,
    WebhookNotifier,
    format_alert_message,
    validate_webhook_url,
)
from core.runner import MonitoringRunner


def _sample_alert(**overrides) -> PriceAlert:
    base = dict(
        sku="SKU-SEC-01",
        title="Laptop Pro 16",
        alert_type="PRICE_DROP",
        old_price=1299.99,
        new_price=999.99,
        change_pct=-23.08,
        old_stock="In stock",
        new_stock="In stock",
        currency="USD",
        url="https://store.example.test/laptop-pro",
        created_at="2026-01-02T10:00:00+00:00",
    )
    base.update(overrides)
    return PriceAlert(**base)


# ==============================================================================
# 1. Secret Redaction in AppConfig & Logs (CWE-532)
# ==============================================================================
def test_app_config_repr_hides_secrets() -> None:
    cfg = AppConfig(
        telegram_bot_token="123456:SUPER_SECRET_TG_TOKEN",
        telegram_chat_id="-100999888",
        webhook_url="https://hooks.slack.com/services/T000/B000/SECRET_TOKEN",
    )
    rendered = repr(cfg)
    assert "SUPER_SECRET_TG_TOKEN" not in rendered
    assert "-100999888" not in rendered
    assert "SECRET_TOKEN" not in rendered


def test_telegram_and_webhook_errors_never_leak_tokens_in_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_tg_token = "999888777:AAH_SUPER_SECRET_BOT_TOKEN_XYZ"
    secret_wh_token = "SECRET_WEBHOOK_PATH_TOKEN_987654"
    secret_wh_url = f"https://hooks.example.test/webhook/{secret_wh_token}?key=TOPSECRET"
    alert = _sample_alert()

    def failing_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="Internal Server Error", request=request)

    with caplog.at_level(logging.WARNING):
        with httpx.Client(transport=httpx.MockTransport(failing_handler)) as mock_client:
            tg = TelegramNotifier(bot_token=secret_tg_token, chat_id="12345", http_client=mock_client)
            wh = WebhookNotifier(webhook_url=secret_wh_url, http_client=mock_client)

            assert tg.send([alert]) == 0
            assert wh.send([alert]) == 0

    full_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "HTTPStatusError (HTTP 500)" in full_logs
    assert secret_tg_token not in full_logs
    assert secret_wh_token not in full_logs
    assert "TOPSECRET" not in full_logs


# ==============================================================================
# 2. SSRF Protection & Native Slack/Discord Webhook Payloads (CWE-918)
# ==============================================================================
@pytest.mark.parametrize(
    "forbidden_url",
    [
        "http://hooks.example.test/alerts",
        "https://127.0.0.1/webhook",
        "https://169.254.169.254/latest/meta-data/",
        "https://localhost/hooks",
        "https://10.0.0.5/internal",
        "https://192.168.1.10/hook",
        "https://[::1]/hook",
        "file:///etc/passwd",
        "javascript:alert(1)",
    ],
)
def test_webhook_url_blocks_ssrf_and_non_https(forbidden_url: str) -> None:
    with pytest.raises(ValueError):
        validate_webhook_url(forbidden_url)
    with pytest.raises(ValueError):
        WebhookNotifier(webhook_url=forbidden_url)


def test_webhook_blocks_redirects_and_supports_native_slack_and_discord_payloads() -> None:
    alert = _sample_alert()
    captured: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "redirect" in str(request.url):
            return httpx.Response(
                302,
                headers={"Location": "http://169.254.169.254/latest/meta-data/"},
                request=request,
            )
        captured.append((str(request.url), json.loads(request.content.decode("utf-8"))))
        return httpx.Response(200, json={"ok": True}, request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as mock_client:
        slack = WebhookNotifier(
            webhook_url="https://hooks.slack.com/services/T0/B0/XXXX",
            http_client=mock_client,
        )
        discord = WebhookNotifier(
            webhook_url="https://discord.com/api/webhooks/123456/token",
            http_client=mock_client,
        )
        redirect_wh = WebhookNotifier(
            webhook_url="https://hooks.example.test/redirect",
            http_client=mock_client,
        )

        assert slack.send([alert]) == 1
        assert discord.send([alert]) == 1
        assert redirect_wh.send([alert]) == 0

    assert "text" in captured[0][1]
    assert "PRICE DROP" in captured[0][1]["text"]
    assert "content" in captured[1][1]
    assert "PRICE DROP" in captured[1][1]["content"]


def test_format_alert_message_handles_none_values_and_manager_isolates_failures() -> None:
    null_alert = _sample_alert(old_price=None, new_price=None, change_pct=None)
    msg = format_alert_message(null_alert)
    assert "USD N/A" in msg

    class _CrashingNotifier:
        def send(self, alerts):
            raise RuntimeError("boom")

    class _GoodNotifier:
        def send(self, alerts):
            return len(alerts)

    mgr = NotificationManager([_CrashingNotifier(), _GoodNotifier()])  # type: ignore[list-item]
    res = mgr.notify([null_alert])
    assert res["_CrashingNotifier"] == 0
    assert res["_GoodNotifier"] == 1


# ==============================================================================
# 3. CSV / Excel Formula Injection & Dangerous URL Neutralization (CWE-1236)
# ==============================================================================
def test_exporter_neutralizes_excel_and_csv_formula_injection_and_dangerous_urls(
    tmp_path: Path,
) -> None:
    malicious_products = [
        ProductItem(
            sku="=HYPERLINK(\"http://evil.test\",\"click\")",
            title="=CMD|' /C calc'!A0",
            price=19.99,
            currency="USD",
            stock_status="+In stock",
            category="@Malicious",
            url="javascript:alert(1)",
        ),
        ProductItem(
            sku="SKU-SAFE",
            title=" -SUM(1,2)",
            price=25.00,
            currency="USD",
            stock_status="\tIn stock",
            category="Books",
            url="file:///C:/Windows/System32/cmd.exe",
        ),
    ]

    exporter = ReportExporter(export_dir=tmp_path)
    xlsx_path = exporter.export_xlsx(malicious_products, filename="sec_report.xlsx")
    csv_path = exporter.export_csv(malicious_products, filename="sec_report.csv")

    wb = openpyxl.load_workbook(xlsx_path)
    ws = wb["Products"]
    assert ws["A2"].value == "'=HYPERLINK(\"http://evil.test\",\"click\")"
    assert ws["B2"].value == "'=CMD|' /C calc'!A0"
    assert ws["E2"].value == "'+In stock"
    assert ws["F2"].value == "'@Malicious"
    assert ws["G2"].value in ("", None)
    assert ws["B3"].value == "' -SUM(1,2)"
    assert ws["G3"].value in ("", None)
    wb.close()

    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.reader(handle))
    assert rows[1][1] == "'=CMD|' /C calc'!A0"
    assert rows[1][6] == ""
    assert rows[2][6] == ""

    assert sanitize_spreadsheet_cell("Normal Title") == "Normal Title"
    assert sanitize_export_url("data:text/html,<script>alert(1)</script>") == ""
    assert sanitize_export_url("https://books.toscrape.com/item") == "https://books.toscrape.com/item"


# ==============================================================================
# 4. Exact Decimal Price Parsing With Thousands Separators
# ==============================================================================
@pytest.mark.parametrize(
    ("raw_price", "expected_decimal", "expected_currency"),
    [
        ("$1,299.99", Decimal("1299.99"), "USD"),
        ("€1.299,99", Decimal("1299.99"), "EUR"),
        ("1.299,99", Decimal("1299.99"), "GBP"),
        ("$1,234,567.89", Decimal("1234567.89"), "USD"),
        ("€1.234.567,89", Decimal("1234567.89"), "EUR"),
        ("$1,200", Decimal("1200.00"), "USD"),
        ("£51.77", Decimal("51.77"), "GBP"),
        ("€51,77", Decimal("51.77"), "EUR"),
    ],
)
def test_price_parser_handles_thousands_separators_with_decimal(
    raw_price: str,
    expected_decimal: Decimal,
    expected_currency: str,
) -> None:
    price_dec, currency = DemoBooksAdapter._parse_price_decimal(raw_price)
    assert price_dec == expected_decimal
    assert currency == expected_currency

    price_float, _ = DemoBooksAdapter._parse_price_and_currency(raw_price)
    assert price_float == float(expected_decimal)


# ==============================================================================
# 5. No 4xx Retries, No Nested 3x3 Retries, and SQLite WAL + Atomic Batch
# ==============================================================================
def test_non_transient_4xx_fails_fast_without_retrying_or_nested_runner_retries() -> None:
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        return httpx.Response(403, text="Forbidden", request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as mock_client:
        adapter = DemoBooksAdapter(
            min_delay=0,
            max_delay=0,
            max_retries=3,
            http_client=mock_client,
            sleep_fn=lambda _: None,
        )
        db = PriceDatabase(":memory:")
        runner = MonitoringRunner(adapter=adapter, database=db, max_retries=3, sleep_fn=lambda _: None)

        with pytest.raises(httpx.HTTPStatusError):
            runner.run(pages=1)
        db.close()

    # Strictly 1 attempt: no 4xx retry and no 3x3 nested runner retry
    assert attempts["count"] == 1


def test_sqlite_enables_wal_busy_timeout_and_atomic_batch(tmp_path: Path) -> None:
    db_file = tmp_path / "monitor_wal.db"
    with PriceDatabase(db_file) as db:
        journal = db._conn.execute("PRAGMA journal_mode;").fetchone()[0]
        busy_timeout = db._conn.execute("PRAGMA busy_timeout;").fetchone()[0]
        assert str(journal).lower() == "wal"
        assert int(busy_timeout) >= 5000

        batch = [
            ProductItem(
                sku="SKU-B1",
                title="Item 1",
                price=1299.99,
                currency="USD",
                stock_status="In stock",
                category="Tech",
                url="https://example.test/1",
            ),
            ProductItem(
                sku="SKU-B2",
                title="Item 2",
                price=49.50,
                currency="USD",
                stock_status="In stock",
                category="Tech",
                url="https://example.test/2",
            ),
        ]
        results = db.record_batch(batch)
        assert len(results) == 2
        assert db.get_product("SKU-B1")["current_price"] == 1299.99
        assert db.get_product("SKU-B2")["current_price"] == 49.50
