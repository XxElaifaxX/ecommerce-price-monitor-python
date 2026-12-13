"""Centralized application configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_optional_str(name: str) -> str | None:
    raw = os.getenv(name)
    if raw is None:
        return None
    cleaned = raw.strip()
    return cleaned if cleaned else None


@dataclass(frozen=True)
class AppConfig:
    """Immutable configuration snapshot for the monitoring engine."""

    base_dir: Path = BASE_DIR
    db_path: str = "data/price_monitor.db"
    export_dir: Path = Path("exports")
    log_dir: Path = Path("logs")
    log_level: str = "INFO"

    default_pages: int = 2
    price_drop_threshold: float = 5.0

    min_delay: float = 0.5
    max_delay: float = 1.5
    request_timeout: float = 15.0
    max_retries: int = 3
    backoff_factor: float = 1.5

    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    webhook_url: str | None = None

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_chat_id)

    @property
    def webhook_enabled(self) -> bool:
        return bool(self.webhook_url)


def load_config(env_file: Path | str | None = None) -> AppConfig:
    """Load configuration from `.env` (if present) and OS environment variables."""
    if env_file is not None:
        load_dotenv(dotenv_path=env_file, override=False)
    else:
        load_dotenv(override=False)

    return AppConfig(
        base_dir=BASE_DIR,
        db_path=os.getenv("DB_PATH", "data/price_monitor.db").strip() or "data/price_monitor.db",
        export_dir=Path(os.getenv("EXPORT_DIR", "exports").strip() or "exports"),
        log_dir=Path(os.getenv("LOG_DIR", "logs").strip() or "logs"),
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
        default_pages=_env_int("DEFAULT_PAGES", 2),
        price_drop_threshold=_env_float("PRICE_DROP_THRESHOLD", 5.0),
        min_delay=_env_float("SCRAPER_MIN_DELAY", 0.5),
        max_delay=_env_float("SCRAPER_MAX_DELAY", 1.5),
        request_timeout=_env_float("SCRAPER_TIMEOUT", 15.0),
        max_retries=_env_int("SCRAPER_MAX_RETRIES", 3),
        backoff_factor=_env_float("SCRAPER_BACKOFF_FACTOR", 1.5),
        telegram_bot_token=_env_optional_str("TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=_env_optional_str("TELEGRAM_CHAT_ID"),
        webhook_url=_env_optional_str("WEBHOOK_URL"),
    )
