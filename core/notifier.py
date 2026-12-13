"""Decoupled notification channels (Console, Telegram Bot API, and SSRF-safe Webhook)."""

from __future__ import annotations

import ipaddress
import logging
import socket
from abc import ABC, abstractmethod
from typing import Any, Callable, Sequence
from urllib.parse import urlparse

import httpx

from core.database import PriceAlert

_BLOCKED_HOSTNAMES: frozenset[str] = frozenset(
    {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"}
)


def _is_forbidden_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if IP address targets private, loopback, link-local, or reserved space."""
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validate_webhook_url(url: str, *, resolve_dns: bool = False) -> str:
    """Validate an outbound webhook URL against SSRF and insecure schemes.

    Requires `https://` and blocks localhost, private/RFC1918 networks, loopback,
    and cloud metadata link-local addresses (e.g., `169.254.169.254`).

    Raises:
        ValueError: If the URL is malformed, non-HTTPS, or targets an internal/private host.
    """
    cleaned = (url or "").strip()
    if not cleaned:
        raise ValueError("Webhook URL cannot be empty.")

    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https":
        raise ValueError("Webhook URL must use the 'https://' scheme.")

    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("Webhook URL must include a valid hostname.")

    if host in _BLOCKED_HOSTNAMES or host.endswith((".localhost", ".local", ".internal")):
        raise ValueError(f"Blocked internal/local webhook hostname: '{host}'.")

    # Direct IP literal check
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if _is_forbidden_ip(ip_obj):
            raise ValueError(f"Blocked private, loopback, or link-local webhook IP: '{host}'.")
        return cleaned

    # Optional DNS resolution check for live network connections
    if resolve_dns:
        try:
            addr_infos = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise ValueError(f"Unable to resolve webhook hostname '{host}'.") from exc
        for info in addr_infos:
            resolved_ip = ipaddress.ip_address(info[4][0])
            if _is_forbidden_ip(resolved_ip):
                raise ValueError(
                    f"Webhook hostname '{host}' resolved to forbidden internal IP."
                )

    return cleaned


def _safe_http_error_summary(exc: httpx.HTTPError) -> str:
    """Return a sanitized error summary without leaking URLs, bot tokens, or query secrets."""
    exc_type = type(exc).__name__
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        return f"{exc_type} (HTTP {exc.response.status_code})"
    return exc_type


def _fmt_price(currency: str, value: float | None) -> str:
    if value is None:
        return f"{currency} N/A"
    return f"{currency} {value:.2f}"


def _fmt_change_pct(value: float | None) -> str:
    if value is None:
        return ""
    return f" ({value:+.2f}%)"


def format_alert_message(alert: PriceAlert) -> str:
    """Build a clear, human-readable alert string resilient to nullable fields."""
    if alert.alert_type in {"PRICE_DROP", "PRICE_INCREASE"}:
        tag = "PRICE DROP" if alert.alert_type == "PRICE_DROP" else "PRICE INCREASE"
        return (
            f"[{tag}] {alert.title} ({alert.sku})\n"
            f"  Price: {_fmt_price(alert.currency, alert.old_price)} -> "
            f"{_fmt_price(alert.currency, alert.new_price)}{_fmt_change_pct(alert.change_pct)}\n"
            f"  URL: {alert.url}"
        )
    old_stock = alert.old_stock or "Unknown"
    new_stock = alert.new_stock or "Unknown"
    return (
        f"[STOCK CHANGE] {alert.title} ({alert.sku})\n"
        f"  Availability: {old_stock} -> {new_stock}\n"
        f"  Current Price: {_fmt_price(alert.currency, alert.new_price)}\n"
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
    """Optional Telegram Bot API notifier with secret-safe logging.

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
        client = self._external_client or httpx.Client(timeout=self.timeout, follow_redirects=False)

        try:
            for alert in alerts:
                payload = {
                    "chat_id": self.chat_id,
                    "text": format_alert_message(alert)[:4096],
                    "disable_web_page_preview": True,
                }
                try:
                    resp = client.post(endpoint, json=payload, timeout=self.timeout)
                    resp.raise_for_status()
                    delivered += 1
                except httpx.HTTPError as exc:
                    # Never log `exc` verbatim: httpx includes full request URL containing bot_token.
                    self.logger.warning(
                        "Failed to deliver Telegram alert for SKU %s: %s",
                        alert.sku,
                        _safe_http_error_summary(exc),
                    )
        finally:
            if owns_client:
                client.close()

        return delivered


class WebhookNotifier(BaseNotifier):
    """SSRF-hardened webhook notifier supporting Slack, Discord, and generic JSON APIs."""

    def __init__(
        self,
        webhook_url: str | None = None,
        *,
        payload_format: str = "auto",
        timeout: float = 10.0,
        http_client: httpx.Client | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        raw_url = (webhook_url or "").strip() or None
        self.webhook_url: str | None = validate_webhook_url(raw_url) if raw_url is not None else None
        self.payload_format = payload_format.strip().lower()
        self.timeout = timeout
        self._external_client = http_client
        self.logger = logger or logging.getLogger("price_monitor.notifier.webhook")

    @property
    def is_configured(self) -> bool:
        return bool(self.webhook_url)

    def _detect_format(self) -> str:
        if self.payload_format in {"slack", "discord", "generic"}:
            return self.payload_format
        if not self.webhook_url:
            return "generic"
        parsed = urlparse(self.webhook_url)
        host = (parsed.hostname or "").lower()
        if host == "hooks.slack.com" or host.endswith(".slack.com"):
            return "slack"
        if host in {"discord.com", "discordapp.com"} or host.endswith((".discord.com", ".discordapp.com")):
            return "discord"
        return "generic"

    def build_payload(self, alerts: Sequence[PriceAlert]) -> dict[str, Any]:
        """Build native Slack, Discord, or generic JSON payload."""
        fmt = self._detect_format()
        if fmt in {"slack", "discord"}:
            summary_lines = [f"Price Monitor Alerts ({len(alerts)}):"]
            summary_lines.extend(format_alert_message(a) for a in alerts)
            text_body = "\n\n".join(summary_lines)
            if fmt == "slack":
                return {"text": text_body[:4000]}
            return {"content": text_body[:2000]}

        return {
            "event": "price_monitor.alerts",
            "count": len(alerts),
            "alerts": [alert.to_dict() for alert in alerts],
        }

    def send(self, alerts: Sequence[PriceAlert]) -> int:
        if not alerts or not self.is_configured or self.webhook_url is None:
            return 0

        owns_client = self._external_client is None
        try:
            # Re-validate including DNS resolution when using live network client
            validated_url = validate_webhook_url(self.webhook_url, resolve_dns=owns_client)
        except ValueError as exc:
            self.logger.warning("Blocked outbound webhook delivery: %s", exc)
            return 0

        client = self._external_client or httpx.Client(timeout=self.timeout, follow_redirects=False)
        payload = self.build_payload(alerts)

        try:
            resp = client.post(validated_url, json=payload, timeout=self.timeout)
            if 300 <= resp.status_code < 400:
                self.logger.warning(
                    "Blocked webhook redirect response (HTTP %d) to prevent SSRF.",
                    resp.status_code,
                )
                return 0
            resp.raise_for_status()
            return len(alerts)
        except httpx.HTTPError as exc:
            # Never log `exc` verbatim: may include secret webhook path/token.
            self.logger.warning(
                "Failed to deliver webhook payload: %s",
                _safe_http_error_summary(exc),
            )
            return 0
        finally:
            if owns_client:
                client.close()


class NotificationManager:
    """Composite dispatcher forwarding alerts to all registered notifiers with fault isolation."""

    def __init__(
        self,
        notifiers: Sequence[BaseNotifier],
        logger: logging.Logger | None = None,
    ) -> None:
        self.notifiers = list(notifiers)
        self.logger = logger or logging.getLogger("price_monitor.notifier")

    def notify(self, alerts: Sequence[PriceAlert]) -> dict[str, int]:
        results: dict[str, int] = {}
        if not alerts:
            return results
        for notifier in self.notifiers:
            name = notifier.__class__.__name__
            try:
                results[name] = notifier.send(alerts)
            except Exception as exc:
                self.logger.warning(
                    "Notifier %s raised unexpected error (%s); continuing with remaining channels.",
                    name,
                    type(exc).__name__,
                )
                results[name] = 0
        return results
