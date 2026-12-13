"""Abstract Base Class and typed domain model for e-commerce scraper adapters."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any


def utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@dataclass(slots=True)
class ProductItem:
    """Normalized product representation returned by every scraper adapter."""

    sku: str
    title: str
    price: float
    currency: str
    stock_status: str
    category: str
    url: str
    scraped_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the dataclass into a plain dictionary."""
        return asdict(self)


class BaseScraperAdapter(ABC):
    """Contract that all store-specific scraper adapters must implement.

    To add a new e-commerce target (e.g., Shopify, WooCommerce, MercadoLibre),
    subclass `BaseScraperAdapter` and implement `fetch_catalog` and `parse_product`.
    """

    adapter_name: str = "base"
    base_url: str = ""

    @abstractmethod
    def fetch_catalog(self, max_pages: int = 1) -> list[ProductItem]:
        """Fetch and parse up to `max_pages` catalog pages into `ProductItem` records."""

    @abstractmethod
    def parse_product(self, raw_html: str) -> ProductItem:
        """Parse raw product HTML (card or detail page) into a typed `ProductItem`."""
