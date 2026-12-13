"""Offline unit tests for DemoBooksAdapter parsing, HTTP retries, exporters, and notifiers."""

from __future__ import annotations

import csv
from pathlib import Path

import httpx
import openpyxl

from adapters.base_adapter import ProductItem
from adapters.demo_books_adapter import DemoBooksAdapter
from core.database import PriceAlert
from core.exporter import ReportExporter
from core.notifier import TelegramNotifier, WebhookNotifier


def test_parse_single_product_card(product_card_html: str) -> None:
    adapter = DemoBooksAdapter(min_delay=0, max_delay=0)
    item = adapter.parse_product(
        product_card_html,
        source_url="https://books.toscrape.com/catalogue/page-1.html",
    )

    assert item.sku == "BOOKS-998"
    assert item.title == "Soumission"
    assert item.price == 50.10
    assert item.currency == "GBP"
    assert item.stock_status == "In stock"
    assert item.url == "https://books.toscrape.com/catalogue/soumission_998/index.html"


def test_parse_product_detail_page(product_detail_html: str) -> None:
    adapter = DemoBooksAdapter(min_delay=0, max_delay=0)
    item = adapter.parse_product(
        product_detail_html,
        source_url="https://books.toscrape.com/catalogue/a-light-in-the-attic_1000/index.html",
    )

    assert item.sku == "UPC-a897fe39b1053632"
    assert item.title == "A Light in the Attic"
    assert item.price == 51.77
    assert item.currency == "GBP"
    assert item.stock_status == "In stock"
    assert item.category == "Poetry"


def test_parse_catalog_page_handles_encoding_and_stock(catalog_html: str) -> None:
    adapter = DemoBooksAdapter(min_delay=0, max_delay=0)
    items = adapter.parse_catalog_page(
        catalog_html,
        page_url="https://books.toscrape.com/catalogue/page-1.html",
    )

    assert len(items) == 2
    assert items[0].sku == "BOOKS-1000"
    assert items[0].price == 51.77
    assert items[0].stock_status == "In stock"

    assert items[1].sku == "BOOKS-999"
    assert items[1].price == 53.74
    assert items[1].currency == "GBP"
    assert items[1].stock_status == "Out of stock"


def test_fetch_catalog_retries_with_backoff_and_rotates_user_agent(catalog_html: str) -> None:
    seen_user_agents: list[str] = []
    attempts = {"count": 0}
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_user_agents.append(request.headers.get("User-Agent", ""))
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(503, text="Service Unavailable")
        return httpx.Response(200, text=catalog_html)

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as mock_client:
        adapter = DemoBooksAdapter(
            min_delay=0,
            max_delay=0,
            max_retries=3,
            backoff_factor=1.0,
            user_agents=("Agent-One/1.0", "Agent-Two/2.0"),
            http_client=mock_client,
            sleep_fn=sleeps.append,
        )
        items = adapter.fetch_catalog(max_pages=1)

    assert len(items) == 2
    assert attempts["count"] == 2
    assert seen_user_agents == ["Agent-One/1.0", "Agent-Two/2.0"]
    assert sleeps == [1.0]


def test_export_xlsx_creates_styled_workbook_with_alerts(
    tmp_path: Path, sample_products: list[ProductItem]
) -> None:
    exporter = ReportExporter(export_dir=tmp_path)
    alerts = [
        PriceAlert(
            id=1,
            sku="BOOKS-1000",
            title="A Light in the Attic",
            alert_type="PRICE_DROP",
            old_price=51.77,
            new_price=41.42,
            change_pct=-19.99,
            old_stock="In stock",
            new_stock="In stock",
            currency="GBP",
            url="https://books.toscrape.com/catalogue/a-light-in-the-attic_1000/index.html",
            created_at="2026-01-02T10:00:00+00:00",
        )
    ]

    xlsx_path = exporter.export_xlsx(sample_products, alerts=alerts, filename="test_report.xlsx")
    assert xlsx_path.exists()

    wb = openpyxl.load_workbook(xlsx_path)
    assert wb.sheetnames == ["Products", "Alerts"]

    products_ws = wb["Products"]
    assert products_ws.max_row == 3
    assert products_ws["A1"].value == "SKU"
    assert products_ws["C2"].value == 51.77
    assert products_ws["C2"].number_format == "#,##0.00"
    assert products_ws.freeze_panes == "A2"

    alerts_ws = wb["Alerts"]
    assert alerts_ws.max_row == 2
    assert alerts_ws["A2"].value == "PRICE_DROP"
    assert alerts_ws["F2"].value == -19.99
    wb.close()


def test_export_csv_writes_all_products(
    tmp_path: Path, sample_products: list[ProductItem]
) -> None:
    exporter = ReportExporter(export_dir=tmp_path)
    csv_path = exporter.export_csv(sample_products, filename="test_report.csv")
    assert csv_path.exists()

    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.reader(handle))

    assert len(rows) == 3
    assert rows[0][0] == "SKU"
    assert rows[1][0] == "BOOKS-1000"
    assert rows[2][1] == "Tipping the Velvet"


def test_telegram_and_webhook_notifiers_degrade_gracefully_and_send_when_configured() -> None:
    alert = PriceAlert(
        sku="BOOKS-1000",
        title="A Light in the Attic",
        alert_type="PRICE_DROP",
        old_price=51.77,
        new_price=40.00,
        change_pct=-22.74,
        old_stock="In stock",
        new_stock="In stock",
        currency="GBP",
        url="https://books.toscrape.com/catalogue/a-light-in-the-attic_1000/index.html",
        created_at="2026-01-02T10:00:00+00:00",
    )

    # Without credentials: no exceptions, 0 sent
    assert TelegramNotifier().send([alert]) == 0
    assert WebhookNotifier().send([alert]) == 0

    # With credentials + mock transport: delivers cleanly
    captured_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_urls.append(str(request.url))
        return httpx.Response(200, json={"ok": True})

    with httpx.Client(transport=httpx.MockTransport(handler)) as mock_client:
        tg = TelegramNotifier(bot_token="fake-token", chat_id="12345", http_client=mock_client)
        wh = WebhookNotifier(webhook_url="https://hooks.example.test/alerts", http_client=mock_client)

        assert tg.send([alert]) == 1
        assert wh.send([alert]) == 1

    assert captured_urls == [
        "https://api.telegram.org/botfake-token/sendMessage",
        "https://hooks.example.test/alerts",
    ]
