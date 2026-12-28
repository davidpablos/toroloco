# ToroLoco

**Production-grade, isolated, asynchronous Tor (`.onion` & clearnet-via-Tor) web crawler in Python 3.12+.**

ToroLoco is engineered around three principles: **strict host & network isolation**, **resilient asynchronous Tor engineering**, and **content safety by design**.

---

## Architecture Overview

```mermaid
flowchart LR
    subgraph Host["Host OS (Zero Tor / Python Polluted State)"]
        Data["./data/toroloco.db\n(SQLite WAL)"]
    end

    subgraph InternalNet["Docker: crawler_internal (internal: true — NO internet gateway)"]
        Crawler["ToroLoco Crawler\n(non-root, read-only fs,\ncap_drop: ALL)"]
        Tor1["tor-1\nSOCKS5h :9050\nControl :9051"]
        Tor2["tor-2\nSOCKS5h :9050\nControl :9051"]
    end

    subgraph EgressNet["Docker: tor_egress"]
        Tor1
        Tor2
    end

    TorNet(("Tor Network\n.onion v3 / Clearnet"))

    Crawler <-->|WAL SQLite| Data
    Crawler -->|socks5h:// + ControlPort v1| Tor1
    Crawler -->|socks5h:// + ControlPort v1| Tor2
    Tor1 --> TorNet
    Tor2 --> TorNet
```

## Key Features

- **Air-Gapped Host Isolation**:
  - Multi-container Docker Compose topology where the crawler runs exclusively on an `internal: true` Docker network (physically unable to make direct non-Tor egress or DNS queries).
  - Hardened containers: non-root users, `read_only: true` root filesystems, `cap_drop: [ALL]`, `no-new-privileges:true`, ephemeral `tmpfs`.
  - Local development uses an isolated `uv` virtual environment (`.venv`) without touching system Python.
- **Zero-DNS-Leak Transport & Native Async Tor Pool**:
  - Enforces `socks5h://` (`rdns=True`) across all HTTP requests and `/robots.txt` lookups.
  - Pure `asyncio` **Tor Control Protocol v1** client (no blocking legacy `stem` dependency) supporting `AUTHENTICATE` (password/cookie), bootstrap verification, circuit inspection, and rate-limited `SIGNAL NEWNYM` rotation.
  - Multi-Tor node pooling with EWMA latency routing, round-robin tie-breaking, and automatic rotation on request thresholds or `403/429/503` responses.
- **Defense-in-Depth Safety & Ethics**:
  - Strict `.onion` v3 validation (56 base32 chars; automatically rejects deprecated v2 addresses).
  - **Hop-by-hop redirect validation** + SSRF guard blocking private/loopback/internal container hosts.
  - **Text/HTML/XML MIME allowlist** evaluated *before* reading the response stream — never downloads images, videos, archives, or binaries.
  - Hard streaming byte cap (default 2 MiB) to stop zip-bombs and tarpits immediately.
  - Pluggable blocklist supporting plain domains, **Ahmia-compatible SHA-256 host hashes**, and keyword filters (checked both pre-fetch and post-fetch).
  - Defaults to `metadata_only` persistence (stores titles, headers, links, hashes, latency — never raw body text unless explicitly opted in).
- **Resilient Crawling & Graph Analytics**:
  - Crash-resumable **SQLite WAL** frontier with domain-fair scheduling, per-host politeness delays, async `robots.txt` caching, and per-host circuit breakers.
  - Exact (SHA-256) and near-duplicate (**64-bit SimHash**) content detection.
  - Live Rich TUI (`--tui`), structured `structlog` JSON logging, optional Prometheus `/metrics`, and exports to **JSONL, CSV, GraphML (Gephi/NetworkX), and Graphviz DOT**.

---

## Quickstart (Isolated Docker — Recommended)

Zero dependencies installed on the host beyond Docker:

```bash
# 1. Copy environment template and set your own Tor ControlPort password
cp .env.example .env

# 2. Build hardened Tor + ToroLoco images and start the 2-node Tor pool
make docker-build
make docker-up

# 3. Wait ~15-30s for Tor bootstrap, then verify ControlPort & built circuits
make docker-tor-check

# 4. Run an isolated crawl with the live TUI dashboard
make docker-crawl

# 5. Inspect statistics and export JSONL + GraphML link graph to ./data/
make docker-stats
make docker-export

# 6. Shut down Tor daemons
make docker-down
```

## Local Development (Isolated `uv` Virtual Environment)

Everything stays contained inside `.venv/`:

```bash
# Create isolated Python 3.12 virtual environment
make venv

# Run full quality suite (Ruff lint, strict Mypy, Pytest + coverage)
make check

# Run CLI via uv without activating anything globally
uv run toroloco --help
uv run toroloco version
```

---

## CLI Reference

| Command | Description |
| :--- | :--- |
| `toroloco crawl` | Start or resume a crawl (`--seed`, `--seeds-file`, `--config`, `--scope`, `--storage-mode`, `--max-pages`, `--max-depth`, `--tui`, `--metrics-port`) |
| `toroloco tor-check` | Probe every configured Tor node's ControlPort (version, bootstrap %, built circuits) |
| `toroloco stats` | Display aggregate crawl metrics and top crawled hosts from SQLite |
| `toroloco export` | Export crawled pages or directed host topology (`--format jsonl\|csv\|graphml\|dot`) |
| `toroloco init-db` | Initialize or verify the WAL-mode SQLite schema |
| `toroloco version` | Print version and active transport/safety guarantees |

---

## Documentation

- **[Operator & Developer Handbook](docs/HANDBOOK.md)** — Deep-dive into subsystems, configuration, Docker network isolation, OpSec checklist, SQLite schema, and graph visualization.
- **[Architecture Decision Records (ADRs)](docs/adr/README.md)**:
  - [ADR-0001: Async Architecture & Python Stack](docs/adr/ADR-0001-async-architecture-and-python-stack.md)
  - [ADR-0002: Network Isolation & Zero-DNS-Leak Transport](docs/adr/ADR-0002-network-isolation-and-zero-dns-leak.md)
  - [ADR-0003: Native Async Tor Control Protocol Client](docs/adr/ADR-0003-native-async-tor-control-protocol.md)
  - [ADR-0004: Crash-Resumable SQLite Frontier & Politeness](docs/adr/ADR-0004-resumable-sqlite-frontier-and-politeness.md)
  - [ADR-0005: Content Safety & Ethical Crawling Guardrails](docs/adr/ADR-0005-content-safety-and-ethical-crawling.md)

---

## Ethical & Legal Notice

ToroLoco is designed for defensive security research, `.onion` service availability monitoring, academic topology analysis, and privacy-preserving clearnet measurement. Operators are solely responsible for complying with applicable laws, respecting target `robots.txt` policies, maintaining up-to-date safety blocklists, and avoiding abusive request rates against volunteer-run Tor infrastructure and hidden services.

## License

MIT
