"""Shared offline pytest fixtures (HTML samples, in-memory SQLite DB, and sample items)."""

from __future__ import annotations

import pytest

from adapters.base_adapter import ProductItem
from core.database import PriceDatabase


SAMPLE_CATALOG_HTML = """
<!DOCTYPE html>
<html lang="en">
<body>
  <div class="page-header"><h1>All products</h1></div>
  <ol class="row">
    <li class="col-xs-6 col-sm-4 col-md-3 col-lg-3">
      <article class="product_pod">
        <h3>
          <a href="a-light-in-the-attic_1000/index.html" title="A Light in the Attic">
            A Light in the ...
          </a>
        </h3>
        <div class="product_price">
          <p class="price_color">£51.77</p>
          <p class="instock availability">
            <i class="icon-ok"></i>
            In stock
          </p>
        </div>
      </article>
    </li>
    <li class="col-xs-6 col-sm-4 col-md-3 col-lg-3">
      <article class="product_pod">
        <h3>
          <a href="tipping-the-velvet_999/index.html" title="Tipping the Velvet">
            Tipping the Velvet
          </a>
        </h3>
        <div class="product_price">
          <p class="price_color">Â£53.74</p>
          <p class="instock availability">
            Out of stock
          </p>
        </div>
      </article>
    </li>
  </ol>
  <ul class="pager">
    <li class="current">Page 1 of 2</li>
    <li class="next"><a href="page-2.html">next</a></li>
  </ul>
</body>
</html>
"""

SAMPLE_PRODUCT_CARD_HTML = """
<article class="product_pod">
  <h3>
    <a href="soumission_998/index.html" title="Soumission">Soumission</a>
  </h3>
  <div class="product_price">
    <p class="price_color">£50.10</p>
    <p class="instock availability">In stock</p>
  </div>
</article>
"""

SAMPLE_PRODUCT_DETAIL_HTML = """
<!DOCTYPE html>
<html lang="en">
<body>
  <ul class="breadcrumb">
    <li><a href="/">Home</a></li>
    <li><a href="/catalogue/category/books_1/index.html">Books</a></li>
    <li><a href="/catalogue/category/books/poetry_23/index.html">Poetry</a></li>
    <li class="active">A Light in the Attic</li>
  </ul>
  <div class="col-sm-6 product_main">
    <h1>A Light in the Attic</h1>
    <p class="price_color">£51.77</p>
    <p class="instock availability">In stock (22 available)</p>
  </div>
  <table class="table table-striped">
    <tr><th>UPC</th><td>a897fe39b1053632</td></tr>
    <tr><th>Product Type</th><td>Books</td></tr>
  </table>
</body>
</html>
"""


@pytest.fixture
def catalog_html() -> str:
    return SAMPLE_CATALOG_HTML


@pytest.fixture
def product_card_html() -> str:
    return SAMPLE_PRODUCT_CARD_HTML


@pytest.fixture
def product_detail_html() -> str:
    return SAMPLE_PRODUCT_DETAIL_HTML


@pytest.fixture
def memory_db() -> PriceDatabase:
    db = PriceDatabase(":memory:")
    yield db
    db.close()


@pytest.fixture
def sample_products() -> list[ProductItem]:
    return [
        ProductItem(
            sku="BOOKS-1000",
            title="A Light in the Attic",
            price=51.77,
            currency="GBP",
            stock_status="In stock",
            category="Poetry",
            url="https://books.toscrape.com/catalogue/a-light-in-the-attic_1000/index.html",
            scraped_at="2026-01-01T10:00:00+00:00",
        ),
        ProductItem(
            sku="BOOKS-999",
            title="Tipping the Velvet",
            price=53.74,
            currency="GBP",
            stock_status="In stock",
            category="Historical Fiction",
            url="https://books.toscrape.com/catalogue/tipping-the-velvet_999/index.html",
            scraped_at="2026-01-01T10:00:00+00:00",
        ),
    ]
