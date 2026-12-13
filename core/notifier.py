"""Decoupled notification channels (Console, Telegram Bot API, and generic Webhook)."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import Callable, Sequence

import httpx

from core.database import PriceAlert


def format_alert_message(alert: PriceAlert) -> str:
    """Build a clear, human-readable alert string."""
    if alert.alert_type == "PRICE_DROP":
        return (
            f"[PRICE DROP] {alert.title} ({alert.sku})\n"
            f"  Price: {alert.currency} {alert.old_price:.2f} -> {alert.currency} {alert.new_price:.2f} "
            f"({alert.change_pct:+.2f}%)\n"
            f"  URL: {alert.url}"
        )
    if alert.alert_type == "PRICE_INCREASE":
        return (
            f"[PRICE INCREASE] {alert.title} ({alert.sku})\n"
            f"  Price: {alert.currency} {alert.old_price:.2f} -> {alert.currency} {alert.new_price:.2f} "
            f"({alert.change_pct:+.2f}%)\n"
            f"  URL: {alert.url}"
        )
    return (
        f"[STOCK CHANGE] {alert.title} ({alert.sku})\n"
        f"  Availability: {alert.old_stock} -> {alert.new_stock}\n"
        f"  Current Price: {alert.currency} {alert.new_price:.2f}\n"
        f"  URL: {alert.url}"
    )


class BaseNotifier(ABC):
    """Abstract interface for alert notification sinks."""

    @abstractmethod
    def send(self, alerts: Sequence[PriceAlert]) -> int:
        """Deliver alerts and return the number of successfully dispatched alerts."""


class ConsoleNotifier(BaseNotifier):
    """Prints formatted price and stock alerts directly to standard output."""

    def __init__(self, output_fn: Callable[[str], None] = print) -> None:
        self._output = output_fn

    def send(self, alerts: Sequence[PriceAlert]) -> int:
        if not alerts:
            return 0

        self._output("\n" + "=" * 72)
        self._output(f"  ALERTS DETECTED ({len(alerts)})")
        self._output("=" * 72)
        for alert in alerts:
            self._output(format_alert_message(alert))
            self._output("-" * 72)
        return len(alerts)


class TelegramNotifier(BaseNotifier):
    """Optional Telegram Bot API notifier.

    Degrades gracefully (no-op, zero exceptions) when `bot_token` or `chat_id`
    is not configured in `.env`.
    """

    def __init__(
        self,
        bot_token: str | None = None,
        chat_id: str | None = None,
        *,
        timeout: float = 10.0,
        http_client: httpx.Client | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.bot_token = (bot_token or "").strip() or None
        self.chat_id = (chat_id or "").strip() or None
        self.timeout = timeout
        self._external_client = http_client
        self.logger = logger or logging.getLogger("price_monitor.notifier.telegram")

    @property
    def is_configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    def send(self, alerts: Sequence[PriceAlert]) -> int:
        if not alerts:
            return 0
        if not self.is_configured:
            self.logger.debug(
                "TelegramNotifier skipped: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not configured."
            )
            return 0

        endpoint = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        delivered = 0
        owns_client = self._external_client is None
        client = self._external_client or httpx.Client(timeout=self.timeout)

        try:
            for alert in alerts:
                payload = {
                    "chat_id": self.chat_id,
                    "text": format_alert_message(alert),
                    "disable_web_page_preview": True,
                }
                try:
                    resp = client.post(endpoint, json=payload, timeout=self.timeout)
                    resp.raise_for_status()
                    delivered += 1
                except httpx.HTTPError as exc:
                    self.logger.warning(
                        "Failed to deliver Telegram alert for SKU %s: %s", alert.sku, exc
                    )
        finally:
            if owns_client:
                client.close()

        return delivered


class WebhookNotifier(BaseNotifier):
    """Optional generic JSON webhook notifier (Slack, Discord, n8n, custom APIs)."""

    def __init__(
        self,
        webhook_url: str | None = None,
        *,
        timeout: float = 10.0,
        http_client: httpx.Client | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.webhook_url = (webhook_url or "").strip() or None
        self.timeout = timeout
        self._external_client = http_client
        self.logger = logger or logging.getLogger("price_monitor.notifier.webhook")

    @property
    def is_configured(self) -> bool:
        return bool(self.webhook_url)

    def send(self, alerts: Sequence[PriceAlert]) -> int:
        if not alerts or not self.is_configured:
            return 0

        assert self.webhook_url is not None
        owns_client = self._external_client is None
        client = self._external_client or httpx.Client(timeout=self.timeout)
        payload = {
            "event": "price_monitor.alerts",
            "count": len(alerts),
            "alerts": [alert.to_dict() for alert in alerts],
        }

        try:
            resp = client.post(self.webhook_url, json=payload, timeout=self.timeout)
            resp.raise_for_status()
            return len(alerts)
        except httpx.HTTPError as exc:
            self.logger.warning("Failed to deliver webhook payload: %s", exc)
            return 0
        finally:
            if owns_client:
                client.close()


class NotificationManager:
    """Composite dispatcher forwarding alerts to all registered notifiers."""

    def __init__(self, notifiers: Sequence[BaseNotifier]) -> None:
        self.notifiers = list(notifiers)

    def notify(self, alerts: Sequence[PriceAlert]) -> dict[str, int]:
        results: dict[str, int] = {}
        if not alerts:
            return results
        for notifier in self.notifiers:
            name = notifier.__class__.__name__
            results[name] = notifier.send(alerts)
        return results
