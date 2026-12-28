# ADR-0001: Asynchronous Architecture & Python 3.12 Stack

- **Status:** Accepted
- **Date:** 2026-12-28

## Context

Crawling over Tor is overwhelmingly I/O-bound with high, erratic tail latencies (1–30+ seconds per hidden service request). We needed a Python stack that:
1. Handles dozens of concurrent high-latency sockets efficiently with minimal memory overhead.
2. Provides fine-grained streaming control (header inspection before body read, strict byte caps, manual hop-by-hop redirects).
3. Avoids heavy browser automation (Playwright/Selenium) to minimize attack surface and memory footprint.
4. Supports clean dependency isolation (`uv` virtual environments + slim Docker images) and strict static typing (`mypy --strict`).

## Decision

We chose **Python 3.12+** with native **`asyncio`**, **`aiohttp` + `aiohttp-socks`**, **`asyncpg`** (PostgreSQL), **`BeautifulSoup4` + `lxml`**, **`Pydantic v2`**, **`Typer` + `Rich`**, **`structlog`**, and **`uv`** for environment management.

## Alternatives Considered

- **Scrapy**: Mature framework, but relies on Twisted's reactor model, makes custom hop-by-hop SOCKS5h pooling and native `asyncio` Tor ControlPort integration awkward, and introduces substantial framework magic.
- **Requests / ThreadPoolExecutor**: Simple, but synchronous threads waste OS memory under slow Tor connections and lack clean cooperative cancellation and async streaming control.
- **Headless Browser (Playwright/Tor Browser)**: Necessary only for heavy SPAs, which are rare on `.onion` services, while drastically expanding security exploit surface and resource cost.

## Consequences

- **Positive**: Single-threaded cooperative concurrency keeps RAM usage low, enables deterministic `pytest-asyncio` tests, and gives full control over every HTTP byte and redirect hop.
- **Negative**: JavaScript-rendered SPAs are not executed (acceptable trade-off for Tor hidden services and security posture).
