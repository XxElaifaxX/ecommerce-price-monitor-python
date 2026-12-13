"""Command-Line Interface for the Modular E-Commerce Price Monitoring Engine."""

from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from pathlib import Path

from adapters.demo_books_adapter import DemoBooksAdapter
from config import load_config
from core.database import PriceDatabase
from core.exporter import ReportExporter
from core.notifier import (
    ConsoleNotifier,
    NotificationManager,
    TelegramNotifier,
    WebhookNotifier,
)
from core.runner import MonitoringRunner, RunSummary
from utils.logger import setup_logger


def build_parser(default_pages: int, default_threshold: float) -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="ecommerce-price-monitor",
        description=(
            "Modular E-Commerce Price Monitoring & Extraction Engine. "
            "Scrapes product catalogs, tracks SQLite price history, triggers drop alerts, "
            "and exports formatted Excel/CSV reports."
        ),
    )
    parser.add_argument(
        "--pages",
        type=int,
        default=default_pages,
        help=f"Maximum number of catalog pages to scrape (default: {default_pages}).",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=default_threshold,
        help=f"Minimum price drop percentage to trigger an alert (default: {default_threshold}%%).",
    )
    parser.add_argument(
        "--export",
        choices=["none", "csv", "xlsx", "both"],
        default="none",
        help="Optional report export format saved to exports/ (default: none).",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help=(
            "Run an end-to-end showcase against books.toscrape.com, then simulate a "
            "15%% price drop on the first item so you can see alert detection in action."
        ),
    )
    parser.add_argument(
        "--db",
        type=str,
        default=None,
        help="Override SQLite database path (e.g., data/custom.db or :memory:).",
    )
    parser.add_argument(
        "--output-dir",
        type=str,
        default=None,
        help="Override export output directory (default: exports/).",
    )
    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default=None,
        help="Override logging verbosity.",
    )
    return parser


def print_summary(summary: RunSummary) -> None:
    """Print a clean execution summary block to stdout."""
    print("\n" + "=" * 60)
    print("  E-COMMERCE PRICE MONITOR - RUN SUMMARY")
    print("=" * 60)
    print(f"  Adapter         : {summary.adapter_name}")
    print(f"  Pages Requested : {summary.pages_requested}")
    print(f"  Products Scraped: {summary.total_scraped}")
    print(f"  New Products    : {summary.new_products}")
    print(f"  Price Drops     : {summary.price_drops}")
    print(f"  Price Increases : {summary.price_increases}")
    print(f"  Stock Changes   : {summary.stock_changes}")
    print(f"  Alerts Triggered: {len(summary.alerts)}")
    print(f"  Duration        : {summary.duration_seconds:.2f}s")
    if summary.exported_files:
        for exported in summary.exported_files:
            print(f"  Exported File   : {exported}")
    print("=" * 60 + "\n")


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint returning process exit status."""
    cfg = load_config()
    parser = build_parser(
        default_pages=cfg.default_pages,
        default_threshold=cfg.price_drop_threshold,
    )
    args = parser.parse_args(argv)

    if args.pages < 1:
        parser.error("--pages must be >= 1")
    if args.threshold < 0:
        parser.error("--threshold must be >= 0")

    log_level = args.log_level or cfg.log_level
    logger = setup_logger(
        name="price_monitor",
        log_dir=cfg.log_dir,
        level=log_level,
    )

    db_path = args.db if args.db is not None else cfg.db_path
    export_dir = Path(args.output_dir) if args.output_dir else cfg.export_dir

    adapter = DemoBooksAdapter(
        min_delay=cfg.min_delay,
        max_delay=cfg.max_delay,
        timeout=cfg.request_timeout,
        max_retries=cfg.max_retries,
        backoff_factor=cfg.backoff_factor,
        logger=logger,
    )
    exporter = ReportExporter(export_dir=export_dir)
    notifier = NotificationManager(
        [
            ConsoleNotifier(),
            TelegramNotifier(
                bot_token=cfg.telegram_bot_token,
                chat_id=cfg.telegram_chat_id,
                logger=logger,
            ),
            WebhookNotifier(
                webhook_url=cfg.webhook_url,
                logger=logger,
            ),
        ]
    )

    try:
        with PriceDatabase(db_path=db_path) as db:
            runner = MonitoringRunner(
                adapter=adapter,
                database=db,
                notifier=notifier,
                exporter=exporter,
                max_retries=cfg.max_retries,
                backoff_factor=cfg.backoff_factor,
                logger=logger,
            )

            export_fmt = args.export
            if args.demo and export_fmt == "none":
                export_fmt = "xlsx"

            if args.demo:
                logger.info("Demo mode enabled: scraping baseline catalog...")
                baseline_items = adapter.fetch_catalog(max_pages=args.pages)
                runner.run(
                    pages=args.pages,
                    threshold_pct=args.threshold,
                    export_format="none",
                    items_override=baseline_items,
                )
                if baseline_items:
                    discounted_first = replace(
                        baseline_items[0],
                        price=round(baseline_items[0].price * 0.85, 2),
                    )
                    simulated_batch = [discounted_first, *baseline_items[1:]]
                    logger.info(
                        "Demo mode: simulating 15%% price drop on '%s' (%s)...",
                        discounted_first.title,
                        discounted_first.sku,
                    )
                    summary = runner.run(
                        pages=args.pages,
                        threshold_pct=args.threshold,
                        export_format=export_fmt,
                        items_override=simulated_batch,
                    )
                else:
                    summary = runner.run(
                        pages=args.pages,
                        threshold_pct=args.threshold,
                        export_format=export_fmt,
                        items_override=[],
                    )
            else:
                summary = runner.run(
                    pages=args.pages,
                    threshold_pct=args.threshold,
                    export_format=export_fmt,
                )

        print_summary(summary)
        return 0
    except KeyboardInterrupt:
        logger.warning("Execution interrupted by user.")
        return 130
    except Exception as exc:
        logger.exception("Unhandled error during monitoring execution: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
