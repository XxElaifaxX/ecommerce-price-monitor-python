"""Public demo adapter targeting https://books.toscrape.com."""

from __future__ import annotations

import hashlib
import logging
import random
import re
import time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Callable, Sequence
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from adapters.base_adapter import BaseScraperAdapter, ProductItem, utc_now_iso


DEFAULT_USER_AGENTS: tuple[str, ...] = (
    (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_6) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    (
        "Mozilla/5.0 (X11; Linux x86_64; rv:130.0) "
        "Gecko/20100101 Firefox/130.0"
    ),
    (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:130.0) "
        "Gecko/20100101 Firefox/130.0"
    ),
    (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_6) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.6 Safari/605.1.15"
    ),
)

CURRENCY_MAP: dict[str, str] = {
    "£": "GBP",
    "$": "USD",
    "€": "EUR",
}

RETRYABLE_HTTP_STATUSES: frozenset[int] = frozenset({429, 500, 502, 503, 504})

# Matches standard and European prices with optional thousands separators:
# e.g. $1,299.99 | €1.299,99 | £51.77 | 1,234,567.89 | $1,200
PRICE_PATTERN = re.compile(
    r"([£$€])?\s*(\d{1,3}(?:[.,]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)"
)
SLUG_ID_PATTERN = re.compile(r"_(\d+)/index\.html$", re.IGNORECASE)


def _normalize_numeric_price(numeric_str: str) -> Decimal:
    """Parse a locale-formatted numeric string (`1,299.99` or `1.299,99`) into exact `Decimal`."""
    raw = numeric_str.strip()
    if "," in raw and "." in raw:
        if raw.rfind(".") > raw.rfind(","):
            # US/UK format: 1,299.99
            normalized = raw.replace(",", "")
        else:
            # EU/LATAM format: 1.299,99
            normalized = raw.replace(".", "").replace(",", ".")
    elif "," in raw:
        parts = raw.split(",")
        if len(parts) > 2 or (len(parts) == 2 and len(parts[1]) == 3):
            # Thousands separator: 1,200 or 1,200,000
            normalized = raw.replace(",", "")
        else:
            # Decimal comma: 51,77
            normalized = raw.replace(",", ".")
    elif "." in raw:
        parts = raw.split(".")
        if len(parts) > 2 or (len(parts) == 2 and len(parts[1]) == 3 and len(parts[0]) <= 3):
            # Thousands separator: 1.200 or 1.200.000
            normalized = raw.replace(".", "")
        else:
            normalized = raw
    else:
        normalized = raw

    try:
        return Decimal(normalized).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError(f"Could not convert '{numeric_str}' to Decimal price") from exc


def _safe_http_url(candidate: str, fallback: str) -> str:
    """Allow only HTTP/HTTPS URLs; reject javascript:/file:/data: schemes."""
    parsed = urlparse(candidate)
    if parsed.scheme.lower() in {"http", "https"} and parsed.netloc:
        return candidate
    return fallback


class DemoBooksAdapter(BaseScraperAdapter):
    """Functional e-commerce adapter for https://books.toscrape.com.

    Features:
    - Configurable request timeouts and random polite rate-limiting delays.
    - User-Agent rotation on every outbound HTTP request.
    - Exponential backoff retries strictly on transient transport errors and 429/5xx responses.
    - Exact `Decimal`-based price parsing supporting US and EU thousands separators.
    - Offline-testable `parse_product` and `parse_catalog_page` methods.
    """

    adapter_name = "demo_books"
    base_url = "https://books.toscrape.com"

    def __init__(
        self,
        *,
        min_delay: float = 0.5,
        max_delay: float = 1.5,
        timeout: float = 15.0,
        max_retries: int = 3,
        backoff_factor: float = 1.5,
        user_agents: Sequence[str] = DEFAULT_USER_AGENTS,
        http_client: httpx.Client | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        logger: logging.Logger | None = None,
    ) -> None:
        if min_delay < 0 or max_delay < min_delay:
            raise ValueError("Invalid delay bounds: require 0 <= min_delay <= max_delay")
        if max_retries < 1:
            raise ValueError("max_retries must be >= 1")

        self.min_delay = min_delay
        self.max_delay = max_delay
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff_factor = backoff_factor
        self.user_agents = tuple(user_agents) if user_agents else DEFAULT_USER_AGENTS
        self._external_client = http_client
        self._sleep = sleep_fn
        self.logger = logger or logging.getLogger("price_monitor.adapter.demo_books")
        self._ua_index = 0

    def _next_user_agent(self) -> str:
        """Rotate through the configured User-Agent pool."""
        ua = self.user_agents[self._ua_index % len(self.user_agents)]
        self._ua_index += 1
        return ua

    def _polite_delay(self) -> None:
        """Wait a random interval between `min_delay` and `max_delay` seconds."""
        if self.max_delay <= 0:
            return
        delay = random.uniform(self.min_delay, self.max_delay)
        if delay > 0:
            self.logger.debug("Rate-limit pause: %.2fs", delay)
            self._sleep(delay)

    def _fetch_html(self, client: httpx.Client, url: str) -> str | None:
        """Fetch HTML with User-Agent rotation and backoff retries strictly on transient errors.

        Non-transient 4xx errors (e.g. 400, 401, 403) fail fast on the first attempt without retry.
        Returns `None` on HTTP 404 (end of pagination).
        """
        last_error: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            headers = {
                "User-Agent": self._next_user_agent(),
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            }
            try:
                response = client.get(url, headers=headers, timeout=self.timeout)
                if response.status_code == 404:
                    self.logger.info("Received 404 at %s; reached end of catalog.", url)
                    return None
                if response.status_code in RETRYABLE_HTTP_STATUSES:
                    raise httpx.HTTPStatusError(
                        f"Transient HTTP {response.status_code} for {url}",
                        request=response.request,
                        response=response,
                    )
                # Non-transient 4xx errors fail immediately without retrying
                response.raise_for_status()
                response.encoding = response.encoding or "utf-8"
                return response.text
            except httpx.HTTPStatusError as exc:
                status_code = exc.response.status_code if exc.response is not None else 0
                if status_code not in RETRYABLE_HTTP_STATUSES:
                    self.logger.error(
                        "Non-retryable HTTP %d fetching %s; aborting immediately.",
                        status_code,
                        url,
                    )
                    raise
                last_error = exc
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc

            if attempt >= self.max_retries:
                self.logger.error(
                    "Failed fetching %s after %d attempts (%s).",
                    url,
                    self.max_retries,
                    type(last_error).__name__,
                )
                assert last_error is not None
                raise last_error
            backoff = self.backoff_factor * (2 ** (attempt - 1))
            self.logger.warning(
                "Attempt %d/%d failed for %s (%s). Retrying in %.2fs...",
                attempt,
                self.max_retries,
                url,
                type(last_error).__name__,
                backoff,
            )
            self._sleep(backoff)

        if last_error is not None:
            raise last_error
        return None

    def fetch_catalog(self, max_pages: int = 1) -> list[ProductItem]:
        """Scrape up to `max_pages` pages from books.toscrape.com."""
        if max_pages < 1:
            raise ValueError("max_pages must be >= 1")

        items: list[ProductItem] = []
        owns_client = self._external_client is None
        client = (
            self._external_client
            if self._external_client is not None
            else httpx.Client(follow_redirects=True, timeout=self.timeout)
        )

        try:
            for page in range(1, max_pages + 1):
                page_url = f"{self.base_url}/catalogue/page-{page}.html"
                self.logger.info("Fetching catalog page %d/%d: %s", page, max_pages, page_url)
                html = self._fetch_html(client, page_url)
                if html is None:
                    break

                page_items = self.parse_catalog_page(html, page_url=page_url)
                items.extend(page_items)
                self.logger.info("Parsed %d products from page %d.", len(page_items), page)

                if not self._has_next_page(html):
                    self.logger.info("No next-page link found after page %d.", page)
                    break

                if page < max_pages:
                    self._polite_delay()
        finally:
            if owns_client:
                client.close()

        return items

    def parse_catalog_page(
        self,
        raw_html: str,
        page_url: str = "https://books.toscrape.com/catalogue/page-1.html",
    ) -> list[ProductItem]:
        """Extract all product cards from a catalog listing page."""
        soup = BeautifulSoup(raw_html, "html.parser")
        category = self._extract_page_category(soup)
        products: list[ProductItem] = []

        for article in soup.select("article.product_pod"):
            item = self._parse_product_card(
                article,
                source_url=page_url,
                default_category=category,
            )
            products.append(item)

        return products

    def parse_product(
        self,
        raw_html: str,
        *,
        source_url: str = "https://books.toscrape.com/catalogue/page-1.html",
        default_category: str = "Books",
    ) -> ProductItem:
        """Parse either a catalog `<article class='product_pod'>` card or a full product detail page."""
        soup = BeautifulSoup(raw_html, "html.parser")

        if soup.select_one("div.product_main"):
            return self._parse_detail_page(soup, source_url=source_url, default_category=default_category)

        return self._parse_product_card(soup, source_url=source_url, default_category=default_category)

    def _parse_product_card(
        self,
        soup: BeautifulSoup,
        *,
        source_url: str,
        default_category: str,
    ) -> ProductItem:
        link_el = soup.select_one("h3 a")
        if link_el is None:
            raise ValueError("Unable to locate product title link (`h3 a`) in HTML snippet.")

        raw_title = link_el.get("title")
        title = (str(raw_title) if raw_title else link_el.get_text(strip=True)).strip()
        href = str(link_el.get("href") or "").strip()
        resolved_url = urljoin(source_url, href) if href else source_url
        product_url = _safe_http_url(resolved_url, source_url)

        price_el = soup.select_one("p.price_color")
        if price_el is None:
            raise ValueError(f"Unable to locate price element for product '{title}'.")
        price, currency = self._parse_price_and_currency(price_el.get_text(strip=True))

        stock_el = soup.select_one("p.instock.availability") or soup.select_one("p.availability")
        stock_status = self._normalize_stock(stock_el.get_text(" ", strip=True) if stock_el else "")

        sku = self._derive_sku(product_url, title)

        return ProductItem(
            sku=sku,
            title=title,
            price=price,
            currency=currency,
            stock_status=stock_status,
            category=default_category,
            url=product_url,
            scraped_at=utc_now_iso(),
        )

    def _parse_detail_page(
        self,
        soup: BeautifulSoup,
        *,
        source_url: str,
        default_category: str,
    ) -> ProductItem:
        main_block = soup.select_one("div.product_main")
        if main_block is None:
            raise ValueError("Unable to locate `div.product_main` container on detail page.")

        title_el = main_block.select_one("h1")
        if title_el is None:
            raise ValueError("Unable to locate product `h1` title on detail page.")
        title = title_el.get_text(strip=True)

        price_el = main_block.select_one("p.price_color")
        if price_el is None:
            raise ValueError(f"Unable to locate price on detail page for '{title}'.")
        price, currency = self._parse_price_and_currency(price_el.get_text(strip=True))

        stock_el = main_block.select_one("p.instock.availability") or main_block.select_one("p.availability")
        stock_status = self._normalize_stock(stock_el.get_text(" ", strip=True) if stock_el else "")

        # Extract UPC from product information table when present
        upc: str | None = None
        for row in soup.select("table.table.table-striped tr"):
            header = row.select_one("th")
            cell = row.select_one("td")
            if header and cell and header.get_text(strip=True).upper() == "UPC":
                upc = cell.get_text(strip=True)
                break

        sku = f"UPC-{upc}" if upc else self._derive_sku(source_url, title)
        category = self._extract_breadcrumb_category(soup) or default_category

        return ProductItem(
            sku=sku,
            title=title,
            price=price,
            currency=currency,
            stock_status=stock_status,
            category=category,
            url=source_url,
            scraped_at=utc_now_iso(),
        )

    @staticmethod
    def _parse_price_decimal(raw_price: str) -> tuple[Decimal, str]:
        """Parse currency and exact `Decimal` price supporting US (`$1,299.99`) and EU (`1.299,99`) formats."""
        cleaned = raw_price.replace("Â", "").strip()
        match = PRICE_PATTERN.search(cleaned)
        if not match:
            raise ValueError(f"Could not parse price from '{raw_price}'")
        symbol, numeric_str = match.group(1), match.group(2)
        currency = CURRENCY_MAP.get(symbol or "£", "GBP")
        price = _normalize_numeric_price(numeric_str)
        return price, currency

    @classmethod
    def _parse_price_and_currency(cls, raw_price: str) -> tuple[float, str]:
        """Parse price via exact `Decimal` arithmetic and return `(float, currency_code)`."""
        price_dec, currency = cls._parse_price_decimal(raw_price)
        return float(price_dec), currency

    @staticmethod
    def _normalize_stock(raw_stock: str) -> str:
        lowered = raw_stock.lower()
        if "in stock" in lowered:
            return "In stock"
        if "out of stock" in lowered or "unavailable" in lowered:
            return "Out of stock"
        return raw_stock.strip() or "Unknown"

    @staticmethod
    def _derive_sku(product_url: str, title: str) -> str:
        match = SLUG_ID_PATTERN.search(product_url)
        if match:
            return f"BOOKS-{match.group(1)}"
        digest = hashlib.sha1(f"{product_url}|{title}".encode("utf-8")).hexdigest()[:10].upper()
        return f"BOOKS-{digest}"

    @staticmethod
    def _has_next_page(raw_html: str) -> bool:
        soup = BeautifulSoup(raw_html, "html.parser")
        return soup.select_one("li.next a") is not None

    @staticmethod
    def _extract_page_category(soup: BeautifulSoup) -> str:
        header = soup.select_one("div.page-header h1")
        if header:
            text = header.get_text(strip=True)
            if text and text.lower() != "all products":
                return text
        return "Books"

    @staticmethod
    def _extract_breadcrumb_category(soup: BeautifulSoup) -> str | None:
        crumbs = [li.get_text(strip=True) for li in soup.select("ul.breadcrumb li")]
        # Breadcrumb format: Home > Books > <Category> > <Product Title>
        if len(crumbs) >= 4:
            return crumbs[-2]
        return None
