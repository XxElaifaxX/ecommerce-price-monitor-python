# E-Commerce Price Monitor & Modular Scraping Engine (Python)

![Python](https://img.shields.io/badge/Python-3.11%2B-blue?logo=python&logoColor=white)
![Architecture](https://img.shields.io/badge/Architecture-Adapter%20%2F%20Strategy-1F4E78)
![Database](https://img.shields.io/badge/Storage-SQLite%20Zero--Config-003B57?logo=sqlite&logoColor=white)
![CI](https://github.com/XxElaifaxX/ecommerce-price-monitor-python/actions/workflows/ci.yml/badge.svg)

Motor modular en Python para **monitoreo de precios, seguimiento de disponibilidad (stock) y extracción estructurada de catálogos e-commerce**.

Construido con arquitectura limpia basada en el **Adapter / Strategy Pattern**, persistencia **Zero-Config en SQLite**, alertas desacopladas (Consola, Telegram y Webhook) y exportación profesional a **Excel (`.xlsx` estilizado)** y **CSV**. Incluye un adaptador público de demostración contra [`books.toscrape.com`](https://books.toscrape.com) para que puedas clonarlo y ejecutarlo al instante sin credenciales ni configuración previa.

---

## Arquitectura del Sistema

```mermaid
flowchart LR
    CLI["CLI (main.py / argparse)"] --> Runner["MonitoringRunner (core/runner.py)\nReintentos, Backoff, Rate-Limit, UA Rotation"]
    Runner --> Adapter["BaseScraperAdapter (ABC)\nDemoBooksAdapter / Custom Store Adapter"]
    Adapter --> |"list[ProductItem]"| Runner
    Runner --> DB["SQLite Price Tracker (core/database.py)\nproducts | price_history | price_alerts"]
    DB --> |"PriceAlert[]"| Notifier["NotificationManager (core/notifier.py)\nConsole | Telegram Bot API | Webhook"]
    Runner --> Exporter["ReportExporter (core/exporter.py)\nStyled Excel (.xlsx) | UTF-8 CSV"]
```

### Principios de Diseño
- **Desacoplamiento total (Adapter Pattern):** Añadir una nueva tienda consiste en crear una subclase de `BaseScraperAdapter` sin tocar la base de datos, el notificador ni el exportador.
- **Resiliencia HTTP:** Rotación de `User-Agent`, pausas aleatorias configurables (`min_delay` / `max_delay`), timeouts estrictos y reintentos con **backoff exponencial** ante errores transitorios (`429`, `5xx`, timeouts).
- **Persistencia Zero-Config:** El esquema SQLite (`products`, `price_history`, `price_alerts`) se crea automáticamente en el primer arranque y soporta `:memory:` para pruebas rápidas.
- **Degradación elegante:** Las notificaciones de Telegram y Webhook se activan solo si existen sus variables en `.env`; si faltan, el motor opera normalmente sin errores.

---

## Estructura del Proyecto

```text
ecommerce-price-monitor-python/
├── adapters/
│   ├── __init__.py
│   ├── base_adapter.py          # Clase abstracta (ABC) + dataclass tipada ProductItem
│   └── demo_books_adapter.py    # Adaptador funcional contra https://books.toscrape.com
├── core/
│   ├── __init__.py
│   ├── database.py              # Persistencia SQLite (productos, historial de precios, alertas)
│   ├── exporter.py              # Exportación a Excel (.xlsx estilizado) y CSV
│   ├── notifier.py              # Notificador desacoplado (Consola + Telegram + Webhook)
│   └── runner.py                # Orquestador con backoff exponencial, rate-limit y UA rotation
├── utils/
│   ├── __init__.py
│   └── logger.py                # Logging estructurado con RotatingFileHandler en logs/
├── tests/
│   ├── __init__.py
│   ├── conftest.py              # Fixtures HTML offline y SQLite :memory:
│   ├── test_database_and_alerts.py
│   └── test_adapter_and_exporter.py
├── .github/workflows/
│   └── ci.yml                   # Pipeline pytest automatizado (Python 3.11 / 3.12 / 3.13)
├── .env.example
├── .gitignore
├── config.py
├── main.py                      # CLI profesional con argparse
├── requirements.txt
└── README.md
```

---

## Instalación y Uso Rápido

### 1. Clonar e instalar dependencias

```bash
git clone https://github.com/XxElaifaxX/ecommerce-price-monitor-python.git
cd ecommerce-price-monitor-python

python -m venv .venv
# Windows (PowerShell)
.venv\Scripts\Activate.ps1
# Linux / macOS
# source .venv/bin/activate

pip install -r requirements.txt
```

### 2. Ejecutar el monitor desde la terminal

```bash
# Extraer 2 páginas del catálogo demo, alertar si hay bajadas >= 5% y exportar a Excel (.xlsx)
python main.py --pages 2 --threshold 5 --export xlsx

# Exportar simultáneamente a Excel (.xlsx) y CSV
python main.py --pages 1 --threshold 10 --export both

# Modo demostración (extrae catálogo real + simula una bajada de precio del 15% para ver alertas y Excel)
python main.py --demo --pages 1 --threshold 5 --export xlsx
```

### Opciones de la CLI (`main.py`)

| Flag | Descripción | Valor por defecto |
| :--- | :--- | :--- |
| `--pages` | Número máximo de páginas de catálogo a extraer | `2` |
| `--threshold` | Porcentaje mínimo de descuento para disparar alerta `PRICE_DROP` | `5.0` |
| `--export` | Formato de exportación en `exports/` (`none`, `csv`, `xlsx`, `both`) | `none` |
| `--demo` | Ejecuta un recorrido demostrativo con caída de precio simulada del 15% | `False` |
| `--db` | Ruta personalizada de la base SQLite (soporta `:memory:`) | `data/price_monitor.db` |
| `--output-dir` | Carpeta destino para los reportes exportados | `exports/` |
| `--log-level` | Nivel de logging (`DEBUG`, `INFO`, `WARNING`, `ERROR`) | `INFO` |

### 3. Configuración opcional de alertas (`.env`)

Copia `.env.example` a `.env` si deseas activar notificaciones remotas:

```bash
cp .env.example .env
```

```env
TELEGRAM_BOT_TOKEN=123456:ABC-DEF...
TELEGRAM_CHAT_ID=987654321
WEBHOOK_URL=https://hooks.example.com/price-alerts
```

---

## Cómo Crear un Nuevo Adaptador para Cualquier Tienda

Gracias al **Adapter Pattern**, integrar un e-commerce personalizado requiere implementar únicamente dos métodos heredando de `BaseScraperAdapter`:

```python
from bs4 import BeautifulSoup
from adapters.base_adapter import BaseScraperAdapter, ProductItem
from core.runner import ResilientHttpClient


class MyStoreAdapter(BaseScraperAdapter):
    adapter_name = "my_store"
    base_url = "https://mitienda.example.com"

    def __init__(self) -> None:
        self.http = ResilientHttpClient(min_delay=0.8, max_delay=2.0, max_retries=3)

    def fetch_catalog(self, max_pages: int = 1) -> list[ProductItem]:
        products: list[ProductItem] = []
        try:
            for page in range(1, max_pages + 1):
                html = self.http.get_text(f"{self.base_url}/catalog?page={page}")
                soup = BeautifulSoup(html, "html.parser")
                for card in soup.select(".product-card"):
                    products.append(self.parse_product(str(card)))
                if page < max_pages:
                    self.http.wait_rate_limit()
        finally:
            self.http.close()
        return products

    def parse_product(self, raw_html: str) -> ProductItem:
        soup = BeautifulSoup(raw_html, "html.parser")
        return ProductItem(
            sku=soup.select_one("[data-sku]")["data-sku"],
            title=soup.select_one(".product-title").get_text(strip=True),
            price=float(soup.select_one(".product-price").get_text(strip=True).replace("$", "")),
            currency="USD",
            stock_status="In stock",
            category="General",
            url=soup.select_one("a")["href"],
        )
```

Luego inyectas tu adaptador en `MonitoringRunner(adapter=MyStoreAdapter(), database=db, notifier=notifier, exporter=exporter)` y heredas automáticamente el historial SQLite, detección de descuentos, alertas por Telegram/Webhook y exportación a Excel/CSV.

---

## Pruebas Automatizadas (Offline)

La suite de pruebas usa **fixtures HTML estáticas** y **SQLite `:memory:`**, sin realizar peticiones reales a internet, garantizando rapidez y determinismo en CI:

```bash
pytest -v
```

---

## Servicios y Personalización (Open-Core)

Este repositorio constituye la **base Open-Core** de nuestra arquitectura de monitoreo de precios y extracción e-commerce. El motor está diseñado modularmente para extenderse en proyectos comerciales a medida con:

- **Navegación headless avanzada:** Integración con **Patchright / Playwright** para sitios SPA dinámicos (React, Next.js, Vue) y flujos con renderizado JavaScript.
- **Infraestructura anti-bloqueo:** Rotación de **proxies residenciales / ISP**, gestión de sesiones persistentes y estrategias técnicas de mitigación frente a protecciones anti-bot en sitios de alta exigencia.
- **Integraciones empresariales directas:** Sincronización automática de precios y stock con **WooCommerce, Shopify, PrestaShop, Supabase, PostgreSQL, Google Sheets** o APIs ERP/CRM propias.
- **Despliegue automatizado 24/7:** Ejecución programada en VPS/Docker con paneles de control, alertas instantáneas multi-canal (Telegram, WhatsApp, Discord, Slack, Email) y reportes ejecutivos periódicos.

¿Necesitas un adaptador a medida para monitorear competencia, automatizar catálogos o sincronizar precios en tu tienda online? Contáctame a través de mi perfil de GitHub: [@XxElaifaxX](https://github.com/XxElaifaxX).
