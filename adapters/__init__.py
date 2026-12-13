"""Scraper adapters package implementing the Adapter / Strategy Pattern."""

from adapters.base_adapter import BaseScraperAdapter, ProductItem
from adapters.demo_books_adapter import DemoBooksAdapter

__all__ = ["BaseScraperAdapter", "DemoBooksAdapter", "ProductItem"]
