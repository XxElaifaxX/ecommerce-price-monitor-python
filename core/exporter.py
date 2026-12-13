"""Clean export utilities for styled Excel (.xlsx) and CSV reports with formula-injection protection."""

from __future__ import annotations

import csv
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import urlparse

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from adapters.base_adapter import ProductItem
from core.database import PriceAlert

FORMULA_PREFIXES: tuple[str, ...] = ("=", "+", "-", "@", "\t", "\r")
DANGEROUS_URL_SCHEMES: frozenset[str] = frozenset({"javascript", "file", "data", "vbscript"})


def sanitize_spreadsheet_cell(value: Any) -> Any:
    """Neutralize CSV/Excel Formula Injection (CWE-1236) on untrusted string values.

    If a string starts with `=`, `+`, `-`, `@`, `\\t`, or `\\r` (even after leading spaces),
    prefixes a single quote (`'`) so spreadsheet engines treat it strictly as literal text.
    """
    if not isinstance(value, str) or not value:
        return value
    stripped = value.lstrip(" ")
    if value[0] in FORMULA_PREFIXES or (stripped and stripped[0] in FORMULA_PREFIXES):
        return f"'{value}"
    return value


def sanitize_export_url(value: Any) -> str:
    """Validate exported URLs, rejecting dangerous schemes (`javascript:`, `file:`, `data:`)."""
    if value is None:
        return ""
    raw = str(value).strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    if scheme in DANGEROUS_URL_SCHEMES or (scheme and scheme not in {"http", "https"}):
        return ""
    return str(sanitize_spreadsheet_cell(raw))


PRODUCT_COLUMNS: list[tuple[str, str]] = [
    ("sku", "SKU"),
    ("title", "Title"),
    ("price", "Price"),
    ("currency", "Currency"),
    ("stock_status", "Stock Status"),
    ("category", "Category"),
    ("url", "Product URL"),
    ("scraped_at", "Scraped At (UTC)"),
]

ALERT_COLUMNS: list[tuple[str, str]] = [
    ("alert_type", "Alert Type"),
    ("sku", "SKU"),
    ("title", "Title"),
    ("old_price", "Previous Price"),
    ("new_price", "New Price"),
    ("change_pct", "Change (%)"),
    ("old_stock", "Previous Stock"),
    ("new_stock", "New Stock"),
    ("currency", "Currency"),
    ("url", "Product URL"),
    ("created_at", "Triggered At (UTC)"),
]


class ReportExporter:
    """Exports scraped catalogs and price alerts to formatted `.xlsx` and `.csv` files."""

    def __init__(self, export_dir: Path | str = "exports") -> None:
        self.export_dir = Path(export_dir)

    def _ensure_dir(self) -> None:
        self.export_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _timestamp_slug() -> str:
        return datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")

    @staticmethod
    def _safe_filename(filename: str | None, default_stem: str, extension: str) -> str:
        raw_name = Path(filename).name if filename else f"{default_stem}{extension}"
        if not raw_name.lower().endswith(extension):
            raw_name += extension
        return raw_name

    @staticmethod
    def _normalize_row(record: ProductItem | PriceAlert | dict[str, Any]) -> dict[str, Any]:
        if isinstance(record, dict):
            return record
        return record.to_dict()

    @staticmethod
    def _sanitize_value(key: str, value: Any) -> Any:
        if key == "url":
            return sanitize_export_url(value)
        return sanitize_spreadsheet_cell(value)

    def export_csv(
        self,
        products: Sequence[ProductItem | dict[str, Any]],
        *,
        filename: str | None = None,
    ) -> Path:
        """Write scraped products to a UTF-8 CSV file (Excel-compatible BOM) with formula protection."""
        self._ensure_dir()
        target_name = self._safe_filename(filename, f"price_report_{self._timestamp_slug()}", ".csv")
        output_path = self.export_dir / target_name

        field_keys = [key for key, _ in PRODUCT_COLUMNS]
        header_labels = [label for _, label in PRODUCT_COLUMNS]

        with output_path.open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.writer(handle)
            writer.writerow(header_labels)
            for item in products:
                row = self._normalize_row(item)
                writer.writerow([self._sanitize_value(key, row.get(key, "")) for key in field_keys])

        return output_path

    def export_xlsx(
        self,
        products: Sequence[ProductItem | dict[str, Any]],
        *,
        alerts: Sequence[PriceAlert | dict[str, Any]] | None = None,
        filename: str | None = None,
    ) -> Path:
        """Write scraped products (and optional alerts) to a styled `.xlsx` workbook."""
        self._ensure_dir()
        target_name = self._safe_filename(filename, f"price_report_{self._timestamp_slug()}", ".xlsx")
        output_path = self.export_dir / target_name

        wb = Workbook()
        products_ws = wb.active
        if products_ws is None:  # pragma: no cover - defensive openpyxl guard
            products_ws = wb.create_sheet(title="Products")
        products_ws.title = "Products"
        self._populate_sheet(
            ws=products_ws,
            columns=PRODUCT_COLUMNS,
            records=products,
            numeric_keys={"price": "#,##0.00"},
            right_align_keys={"price"},
            center_align_keys={"sku", "currency", "stock_status"},
        )

        if alerts is not None:
            alerts_ws = wb.create_sheet(title="Alerts")
            self._populate_sheet(
                ws=alerts_ws,
                columns=ALERT_COLUMNS,
                records=alerts,
                numeric_keys={
                    "old_price": "#,##0.00",
                    "new_price": "#,##0.00",
                    "change_pct": '+0.00"%";-0.00"%";0.00"%"',
                },
                right_align_keys={"old_price", "new_price", "change_pct"},
                center_align_keys={"alert_type", "sku", "currency"},
            )

        wb.save(output_path)
        return output_path

    def _populate_sheet(
        self,
        *,
        ws: Any,
        columns: list[tuple[str, str]],
        records: Sequence[ProductItem | PriceAlert | dict[str, Any]],
        numeric_keys: dict[str, str],
        right_align_keys: set[str],
        center_align_keys: set[str],
    ) -> None:
        header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
        zebra_fill = PatternFill(start_color="F2F6FA", end_color="F2F6FA", fill_type="solid")
        header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
        body_font = Font(name="Calibri", size=10, color="1F2937")
        thin_side = Side(border_style="thin", color="D1D5DB")
        cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

        # Write headers
        ws.append([label for _, label in columns])
        ws.row_dimensions[1].height = 24
        for col_idx in range(1, len(columns) + 1):
            cell = ws.cell(row=1, column=col_idx)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = cell_border

        # Write sanitized rows
        for row_offset, record in enumerate(records, start=2):
            row_dict = self._normalize_row(record)
            ws.append([self._sanitize_value(key, row_dict.get(key)) for key, _ in columns])
            is_zebra = row_offset % 2 == 1
            for col_idx, (key, _) in enumerate(columns, start=1):
                cell = ws.cell(row=row_offset, column=col_idx)
                cell.font = body_font
                cell.border = cell_border
                if is_zebra:
                    cell.fill = zebra_fill

                if key in numeric_keys and cell.value is not None:
                    cell.number_format = numeric_keys[key]

                if key in right_align_keys:
                    cell.alignment = Alignment(horizontal="right", vertical="center")
                elif key in center_align_keys:
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                else:
                    cell.alignment = Alignment(horizontal="left", vertical="center")

        # Freeze header row and enable autofilter
        ws.freeze_panes = "A2"
        last_col_letter = get_column_letter(len(columns))
        last_row = max(len(records) + 1, 1)
        ws.auto_filter.ref = f"A1:{last_col_letter}{last_row}"

        # Auto-fit column widths with reasonable caps
        for col_idx, (key, label) in enumerate(columns, start=1):
            col_letter = get_column_letter(col_idx)
            max_len = len(label)
            for row_idx in range(2, len(records) + 2):
                val = ws.cell(row=row_idx, column=col_idx).value
                if val is not None:
                    max_len = max(max_len, len(str(val)))
            cap = 55 if key in {"title", "url"} else 28
            ws.column_dimensions[col_letter].width = min(max(max_len + 4, 12), cap)
