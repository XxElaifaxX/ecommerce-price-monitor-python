"""Orchestrator with exponential backoff retries, rate-limiting, and User-Agent rotation."""

from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence

import httpx

from adapters.base_adapter import BaseScraperAdapter, ProductItem
from adapters.demo_books_adapter import DEFAULT_USER_AGENTS
from core.database import PriceAlert, PriceDatabase
from core.exporter import ReportExporter
from core.notifier import ConsoleNotifier, NotificationManager


@dataclass(slots=True)
class RunSummary:
    """Structured telemetry returned after a monitoring run finishes."""

    adapter_name: str
    pages_requested: int
    total_scraped: int
    new_products: int
    price_drops: int
    price_increases: int
    stock_changes: int
    alerts: list[PriceAlert] = field(default_factory=list)
    exported_files: list[Path] = field(default_factory=list)
    duration_seconds: float = 0.0


class ResilientHttpClient:
    """Reusable HTTP client offering User-Agent rotation, polite delays, and backoff retries.

    Custom store adapters can compose this helper instead of re-implementing
    transport resiliency on every site.
    """

    def __init__(
        self,
        *,
        min_delay: float = 0.5,
        max_delay: float = 1.5,
        timeout: float = 15.0,
        max_retries: int = 3,
        backoff_factor: float = 1.5,
        user_agents: Sequence[str] = DEFAULT_USER_AGENTS,
        client: httpx.Client | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        logger: logging.Logger | None = None,
    ) -> None:
        self.min_delay = min_delay
        self.max_delay = max_delay
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff_factor = backoff_factor
        self.user_agents = tuple(user_agents) or DEFAULT_USER_AGENTS
        self._client = client or httpx.Client(follow_redirects=True, timeout=timeout)
        self._owns_client = client is None
        self._sleep = sleep_fn
        self.logger = logger or logging.getLogger("price_monitor.http")
        self._ua_cursor = 0

    def next_user_agent(self) -> str:
        ua = self.user_agents[self._ua_cursor % len(self.user_agents)]
        self._ua_cursor += 1
        return ua

    def wait_rate_limit(self) -> None:
        if self.max_delay <= 0:
            return
        delay = random.uniform(self.min_delay, self.max_delay)
        if delay > 0:
            self._sleep(delay)

    def get_text(self, url: str) -> str:
        """Perform an HTTP GET with rotating User-Agent and exponential backoff."""
        for attempt in range(1, self.max_retries + 1):
            headers = {"User-Agent": self.next_user_agent()}
            try:
                response = self._client.get(url, headers=headers, timeout=self.timeout)
                if response.status_code in {429, 500, 502, 503, 504}:
                    raise httpx.HTTPStatusError(
                        f"Retryable status {response.status_code} for {url}",
                        request=response.request,
                        response=response,
                    )
                response.raise_for_status()
                return response.text
            except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError) as exc:
                if attempt >= self.max_retries:
                    raise
                backoff = self.backoff_factor * (2 ** (attempt - 1))
                self.logger.warning(
                    "HTTP attempt %d/%d failed for %s (%s); sleeping %.2fs",
                    attempt,
                    self.max_retries,
                    url,
                    exc,
                    backoff,
                )
                self._sleep(backoff)
        raise RuntimeError(f"Unreachable retry loop exit for {url}")

    def close(self) -> None:
        if self._owns_client:
            self._client.close()


class MonitoringRunner:
    """End-to-end orchestrator connecting Adapter -> Database -> Notifier -> Exporter."""

    def __init__(
        self,
        adapter: BaseScraperAdapter,
        database: PriceDatabase,
        *,
        notifier: NotificationManager | None = None,
        exporter: ReportExporter | None = None,
        max_retries: int = 3,
        backoff_factor: float = 1.5,
        sleep_fn: Callable[[float], None] = time.sleep,
        logger: logging.Logger | None = None,
    ) -> None:
        self.adapter = adapter
        self.database = database
        self.notifier = notifier or NotificationManager([ConsoleNotifier()])
        self.exporter = exporter or ReportExporter()
        self.max_retries = max_retries
        self.backoff_factor = backoff_factor
        self._sleep = sleep_fn
        self.logger = logger or logging.getLogger("price_monitor.runner")

    def _fetch_with_retry(self, pages: int) -> list[ProductItem]:
        """Guard catalog extraction with runner-level exponential backoff."""
        for attempt in range(1, self.max_retries + 1):
            try:
                return self.adapter.fetch_catalog(max_pages=pages)
            except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError) as exc:
                if attempt >= self.max_retries:
                    self.logger.error(
                        "Adapter '%s' exhausted retries (%d): %s",
                        self.adapter.adapter_name,
                        self.max_retries,
                        exc,
                    )
                    raise
                backoff = self.backoff_factor * (2 ** (attempt - 1))
                self.logger.warning(
                    "Catalog fetch attempt %d/%d failed (%s). Retrying in %.2fs...",
                    attempt,
                    self.max_retries,
                    exc,
                    backoff,
                )
                self._sleep(backoff)
        return []

    def run(
        self,
        *,
        pages: int = 1,
        threshold_pct: float = 5.0,
        export_format: str = "none",
        alert_on_increase: bool = False,
        items_override: Sequence[ProductItem] | None = None,
    ) -> RunSummary:
        """Execute a full scrape -> persist -> alert -> export cycle."""
        started = time.perf_counter()
        self.logger.info(
            "Starting monitoring run | adapter=%s pages=%d threshold=%.2f%% export=%s",
            self.adapter.adapter_name,
            pages,
            threshold_pct,
            export_format,
        )

        items = (
            list(items_override)
            if items_override is not None
            else self._fetch_with_retry(pages=pages)
        )

        new_products = 0
        price_drops = 0
        price_increases = 0
        stock_changes = 0
        all_alerts: list[PriceAlert] = []

        for item in items:
            result = self.database.record_product(
                item,
                drop_threshold_pct=threshold_pct,
                alert_on_increase=alert_on_increase,
            )
            if result.is_new:
                new_products += 1
            elif result.price_direction == "down":
                price_drops += 1
            elif result.price_direction == "up":
                price_increases += 1

            if result.stock_changed:
                stock_changes += 1
            if result.alerts:
                all_alerts.extend(result.alerts)

        if all_alerts:
            self.logger.info("Dispatching %d alert(s)...", len(all_alerts))
            self.notifier.notify(all_alerts)
        else:
            self.logger.info("No threshold alerts triggered on this run.")

        exported_files: list[Path] = []
        fmt = export_format.lower().strip()
        if fmt in {"xlsx", "both"}:
            xlsx_path = self.exporter.export_xlsx(items, alerts=all_alerts)
            exported_files.append(xlsx_path)
            self.logger.info("Exported Excel report: %s", xlsx_path)
        if fmt in {"csv", "both"}:
            csv_path = self.exporter.export_csv(items)
            exported_files.append(csv_path)
            self.logger.info("Exported CSV report: %s", csv_path)

        elapsed = round(time.perf_counter() - started, 2)
        summary = RunSummary(
            adapter_name=self.adapter.adapter_name,
            pages_requested=pages,
            total_scraped=len(items),
            new_products=new_products,
            price_drops=price_drops,
            price_increases=price_increases,
            stock_changes=stock_changes,
            alerts=all_alerts,
            exported_files=exported_files,
            duration_seconds=elapsed,
        )
        self.logger.info(
            "Run complete in %.2fs | scraped=%d new=%d drops=%d increases=%d stock_changes=%d alerts=%d",
            summary.duration_seconds,
            summary.total_scraped,
            summary.new_products,
            summary.price_drops,
            summary.price_increases,
            summary.stock_changes,
            len(summary.alerts),
        )
        return summary
