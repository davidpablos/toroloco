# ToroLoco

**Production-grade, isolated, asynchronous Tor (`.onion` & clearnet-via-Tor) web crawler in Python 3.12+ backed by PostgreSQL 17.**

ToroLoco is engineered around three principles: **strict host & network isolation**, **high-scale PostgreSQL + async Tor engineering**, and **content safety by design**.

---

## Architecture Overview

```mermaid
flowchart LR
    subgraph Host["Host OS (Zero Tor / DB / Python Polluted State)"]
        Exports["./data/\n(JSONL, CSV, GraphML, DOT)"]
    end

    subgraph InternalNet["Docker: crawler_internal (internal: true — NO internet gateway)"]
        PG[("PostgreSQL 17\nSKIP LOCKED Frontier\nJSONB + GIN FTS")]
        Crawler["ToroLoco Crawler(s)\n(non-root, read-only fs,\nPrometheus :9108)"]
        Tor1["tor-1\nSOCKS5h :9050\nControl :9051"]
        Tor2["tor-2\nSOCKS5h :9050\nControl :9051"]
    end

    subgraph LocalUI["Docker: local_ui (127.0.0.1 only — Read-Only Role toroloco_ro)"]
        WebUI["FastAPI Explorer UI\n127.0.0.1:8080\n(Zero external CDNs)"]
        Prom["Prometheus\n127.0.0.1:9090"]
        Graf["Grafana OSS\n127.0.0.1:3000"]
    end

    subgraph EgressNet["Docker: tor_egress"]
        Tor1
        Tor2
    end

    TorNet(("Tor Network\n.onion v3 / Clearnet"))

    Crawler <-->|asyncpg RW| PG
    WebUI -->|asyncpg RO| PG
    Graf -->|SQL RO| PG
    Prom -->|scrape :9108| Crawler
    Graf --> Prom
    Crawler -->|exports| Exports
    Crawler -->|socks5h:// + ControlPort v1| Tor1
    Crawler -->|socks5h:// + ControlPort v1| Tor2
    Tor1 --> TorNet
    Tor2 --> TorNet
```

## Key Features

- **Air-Gapped Host Isolation**:
  - Multi-container Docker Compose topology where both `crawler` and `postgres` run exclusively on an `internal: true` Docker network (physically unable to make direct non-Tor egress or expose DB/Tor ports to the host).
  - Hardened containers: non-root users, `read_only: true` root filesystems, `cap_drop: [ALL]`, `no-new-privileges:true`, ephemeral `tmpfs`.
  - Local development uses an isolated `uv` virtual environment (`.venv`) without touching system Python.
- **High-Scale PostgreSQL 17 Storage (`asyncpg`)**:
  - Atomic, contention-free frontier scheduling via **`FOR UPDATE SKIP LOCKED`** — supports horizontal scaling across multiple concurrent `crawler` containers sharing one frontier.
  - **Partial indexes** (`WHERE status = 'pending'`) keep scheduling fast even with millions of completed URLs; bulk inserts use **`UNNEST`** arrays in a single round-trip.
  - Native **`JSONB`** metadata + generated **`TSVECTOR` + `GIN` Full-Text Search** (`toroloco search`).
  - Lease-based crash recovery automatically reclaims stale `in_progress` URLs from crashed workers.
- **Zero-DNS-Leak Transport & Native Async Tor Pool**:
  - Enforces `socks5h://` (`rdns=True`) across all HTTP requests and `/robots.txt` lookups.
  - Pure `asyncio` **Tor Control Protocol v1** client (zero blocking `stem` dependency) supporting `AUTHENTICATE` (password/cookie), bootstrap checks, circuit inspection, and rate-limited `SIGNAL NEWNYM` rotation.
  - Multi-Tor node pooling with EWMA latency routing, round-robin tie-breaking, and automatic rotation on request thresholds or `403/429/503` responses.
- **Defense-in-Depth Safety & Ethics**:
  - Strict `.onion` v3 validation (56 base32 chars; automatically rejects deprecated v2 addresses).
  - **Hop-by-hop redirect validation** + SSRF guard blocking private/loopback/internal container hosts.
  - **Text/HTML/XML MIME allowlist** evaluated *before* reading the response stream — never downloads images, videos, archives, or binaries.
  - Hard streaming byte cap (default 2 MiB) to stop zip-bombs and tarpits immediately.
  - Pluggable blocklist supporting plain domains, **MD5 (official Ahmia blacklist) & SHA-256 host hashes**, and keyword filters (checked both pre-fetch and post-fetch).
  - Defaults to `metadata_only` persistence + exact (SHA-256) and near-duplicate (**64-bit SimHash**) content detection.
- **Breadth-First Discovery & Dynamic Wave Scaling**:
  - Built-in **`toroloco discover-ahmia`** seeder queries Ahmia's official `.onion` strictly over Tor and enqueues validated v3 `.onion` targets.
  - Priority-first scheduling (`seeds 20 > Onion-Location 15 > external .onion 10 > internal 0`) paired with root `.onion` per-domain caps (`--max-pages-per-host`) and automatic **soft → hard wave expansion** (`--hard-max-pages-per-host`, doubling `5 → 10 → 20 → 40` when breadth exhausts).
- **Web Explorer & Full Observability Stack**:
  - **FastAPI REST API (`/api/v1/*`, `/docs`) + Air-Gapped Web Explorer UI** (`http://127.0.0.1:8080`): full-text search, host intelligence dossiers, mirror detection, frontier audit, and an interactive HTML5 Canvas onion topology graph with zero external CDNs (`CSP: default-src 'self'; img-src 'none'`).
  - **Grafana + Prometheus + Postgres Exporter** provisioned as code (`http://127.0.0.1:3000` & `:9090`): real-time crawl rate, Tor latency p50/p95 histograms, worker saturation, `NEWNYM` rotations, and deep read-only PostgreSQL analytics via dedicated `toroloco_ro` role.
  - Live Rich TUI (`--tui`), structured `structlog` JSON logging, and exports to **JSONL, CSV, GraphML (Gephi/NetworkX), and Graphviz DOT**.

---

## Quickstart (Isolated Docker — Recommended)

Zero dependencies installed on the host beyond Docker:

```bash
# 1. Copy environment template and set your own PostgreSQL + Tor ControlPort passwords
cp .env.example .env

# 2. Build images and start PostgreSQL 17 + Tor pool + Web Explorer + Grafana/Prometheus
make docker-build
make docker-up-all

# 3. Wait ~15-30s for Tor bootstrap, then verify Tor ControlPort & built circuits
make docker-tor-check

# 4. Run an isolated crawl with the live TUI dashboard
make docker-crawl

# 4b. (Recommended) Discovery & Dynamic Wave Mode: seed from Ahmia over Tor,
#     then crawl across domains with automatic wave scaling (5 -> 10 -> 20 -> 40)
make docker-discover Q="privacy linux wiki"
docker compose run --rm crawler crawl \
  --max-pages 500 \
  --max-depth 3 \
  --max-pages-per-host 5 \
  --hard-max-pages-per-host 40 \
  --tui

# 5. Explore results visually (localhost only, read-only PostgreSQL role):
#    • FastAPI Web Explorer UI & OpenAPI docs: http://127.0.0.1:8080  (/docs)
#    • Grafana Dashboard (Prometheus + PG RO): http://127.0.0.1:3000
#    • Prometheus Targets & Metrics:           http://127.0.0.1:9090
#    Or query from CLI / export JSONL + GraphML to ./data/:
make docker-stats
make docker-search Q="onion privacy"
make docker-export

# 6. Shut down containers (preserves PostgreSQL pg_data volume)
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
| `toroloco crawl` | Start or resume a crawl (`--seed`, `--seeds-file`, `--config`, `--dsn`, `--scope`, `--storage-mode`, `--max-pages`, `--max-depth`, `--max-pages-per-host`, `--hard-max-pages-per-host`, `--tui`, `--metrics-port`) |
| `toroloco discover-ahmia` | Query Ahmia's official `.onion` over Tor and enqueue validated v3 `.onion` seeds into PostgreSQL |
| `toroloco tor-check` | Probe every configured Tor node's ControlPort (version, bootstrap %, built circuits) |
| `toroloco stats` | Display aggregate crawl metrics and top crawled hosts from PostgreSQL |
| `toroloco search` | Execute ranked full-text search across crawled pages using PostgreSQL's GIN `TSVECTOR` index |
| `toroloco serve` | Launch the read-only FastAPI REST API (`/api/v1/*`, `/docs`) and offline Web Explorer UI |
| `toroloco export` | Export crawled pages or directed host topology (`--format jsonl\|csv\|graphml\|dot`) |
| `toroloco init-db` | Initialize PostgreSQL tables, partial indexes, and GIN full-text index |
| `toroloco version` | Print version and active transport, storage, and safety guarantees |

---

## Documentation

- **[Operator & Developer Handbook](docs/HANDBOOK.md)** — Deep-dive into subsystems, PostgreSQL schema & tuning, configuration, Docker network isolation, OpSec checklist, horizontal scaling, and graph visualization.
- **[Architecture Decision Records (ADRs)](docs/adr/README.md)**:
  - [ADR-0001: Async Architecture & Python Stack](docs/adr/ADR-0001-async-architecture-and-python-stack.md)
  - [ADR-0002: Network Isolation & Zero-DNS-Leak Transport](docs/adr/ADR-0002-network-isolation-and-zero-dns-leak.md)
  - [ADR-0003: Native Async Tor Control Protocol Client](docs/adr/ADR-0003-native-async-tor-control-protocol.md)
  - [ADR-0004: PostgreSQL 17 Frontier (`SKIP LOCKED`), GIN FTS & Politeness](docs/adr/ADR-0004-postgresql-frontier-and-politeness.md)
  - [ADR-0005: Content Safety & Ethical Crawling Guardrails](docs/adr/ADR-0005-content-safety-and-ethical-crawling.md)
  - [ADR-0006: Read-Only FastAPI Web Explorer & Grafana/Prometheus Stack](docs/adr/ADR-0006-web-explorer-and-observability-stack.md)

---

## Ethical & Legal Notice

ToroLoco is designed for defensive security research, `.onion` service availability monitoring, academic topology analysis, and privacy-preserving clearnet measurement. Operators are solely responsible for complying with applicable laws, respecting target `robots.txt` policies, maintaining up-to-date safety blocklists, and avoiding abusive request rates against volunteer-run Tor infrastructure and hidden services.

## License

MIT
