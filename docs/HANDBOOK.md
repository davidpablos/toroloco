# ToroLoco Operator & Developer Handbook

This handbook explains how ToroLoco works internally, how to operate it safely in isolated containers with PostgreSQL 17 and multi-Tor pooling, how to scale horizontally, and how to search or export crawl graphs.

---

## 1. System Architecture

ToroLoco is structured as a modular async pipeline under `src/toroloco/`:

```text
src/toroloco/
├── cli.py                   # Typer CLI, Rich TUI live dashboard, FTS search, signal handling
├── models.py                # Typed domain dataclasses (FrontierItem, FetchResult, ParsedPage...)
├── config/
│   └── settings.py          # Pydantic v2 config schema (YAML + TOROLOCO_* env overrides)
├── safety/
│   ├── url_policy.py        # Canonicalization, .onion v3 check, SSRF guard, MIME & scope policy
│   ├── blocklist.py         # Domain, Ahmia-compatible SHA-256 hash, and keyword blocklist
│   └── simhash.py           # 64-bit SimHash + Hamming distance for near-duplicate detection
├── tor/
│   ├── control.py           # Pure-asyncio Tor Control Protocol v1 client (zero stem dependency)
│   └── pool.py              # Multi-Tor SOCKS5h pool, EWMA routing, rate-limited NEWNYM rotation
├── crawler/
│   ├── fetcher.py           # Streaming Tor HTTP client, hop-by-hop redirect validation, byte cap
│   ├── politeness.py        # Per-host semaphores, crawl delays, circuit breakers, async robots.txt
│   ├── parser.py            # BeautifulSoup + lxml metadata, header fingerprint & link extraction
│   └── engine.py            # Concurrent worker pool orchestrating the full crawl lifecycle
├── storage/
│   ├── repository.py        # CrawlRepository async protocol (decouples storage backend)
│   ├── postgres.py          # asyncpg PostgreSQL 17 repository (SKIP LOCKED, UNNEST, JSONB, GIN FTS)
│   ├── memory.py            # In-memory repository for zero-dependency deterministic tests
│   └── exporters.py         # JSONL, CSV, GraphML (Gephi/NetworkX), Graphviz DOT exporters
└── observability/
    ├── logging.py           # structlog JSON / colored console structured logging
    └── metrics.py           # Isolated Prometheus CollectorRegistry + /metrics HTTP server
└── web/
    ├── app.py               # Read-only FastAPI REST API (/api/v1/*) + offline Jinja2 Explorer UI
    ├── templates/           # Zero-CDN HTML templates (overview, search, hosts, graph, frontier)
    └── static/              # Self-contained dark CSS + HTML5 Canvas force-directed graph explorer
```

### Request Lifecycle

Every URL flows through a strict, defense-in-depth sequence:

1. **Pre-Enqueue Validation (`UrlSafetyPolicy`)**: Canonicalizes the URL, strips fragments and tracking parameters (`utm_*`, `fbclid`, `gclid`), validates `.onion` v3 (56 base32 characters) vs clearnet scope, rejects deprecated `.onion` v2 and private/loopback/internal hosts (SSRF protection), and checks the host/SHA-256/keyword blocklist.
2. **Distributed Domain-Fair Claiming (`PostgresCrawlRepository.claim_next`)**: Workers atomically claim one eligible pending URL using **`FOR UPDATE OF f SKIP LOCKED`**, skipping busy or cooled hosts and ordering by `(depth ASC, last_claimed_at ASC, priority DESC, id ASC)` so one huge `.onion` site never starves other domains — even across multiple crawler containers.
3. **Politeness & `robots.txt` (`PolitenessManager`)**: Fetches and caches `/robots.txt` **strictly over Tor** (TTL 1 hour), respects `Disallow` and `Crawl-delay`, enforces `max_per_host_concurrency` (default `1`), and sleeps `per_host_delay_seconds` between requests to the same host.
4. **Tor-Routed Streaming Fetch (`TorHttpFetcher` + `TorPool`)**:
   - Selects the healthiest Tor node with lowest EWMA latency.
   - Connects strictly via `socks5h://` (`rdns=True`) with `DummyCookieJar()` (no tracking cookies stored).
   - Follows HTTP `3xx` redirects **manually** (`allow_redirects=False`), re-validating every hop through `UrlSafetyPolicy` so a malicious page cannot redirect the crawler to `127.0.0.1:9051`, `postgres:5432`, or out-of-scope clearnet hosts.
   - Evaluates `Content-Type` headers *before* reading the body and streams in 16 KiB chunks up to `max_response_bytes` (default 2 MiB).
   - Automatically rotates Tor circuits via `SIGNAL NEWNYM` when request thresholds or status codes (`403`, `429`, `503`) trigger, strictly respecting Tor's 10-second `NEWNYM` cooldown.
5. **Parsing, Safety Check & Deduplication (`HtmlParser` + `SimHash`)**:
   - Parses HTML with C-backed `lxml`, extracts `<title>`, `<meta description>`, `<html lang>`, headings, `Server`/`X-Powered-By`, `Onion-Location` (header or `<meta http-equiv>`), and canonical outbound links.
   - Runs a **post-fetch keyword blocklist check** before writing anything to PostgreSQL.
   - Computes SHA-256 and 64-bit SimHash of visible text to flag near-duplicates.
   - In default `metadata_only` mode, discards raw visible text after hashing so body text is never stored on disk.
6. **Transactional Persistence & Bulk Discovery (`PostgresCrawlRepository`)**: Upserts the page (`JSONB` headings/redirects, automatic `TSVECTOR` update), bulk-inserts directed `links` edges via `UNNEST`, updates `hosts` latency/health atomically in SQL, and bulk-enqueues eligible outbound links at `depth + 1`.

---

## 2. Host Isolation & OpSec Architecture

ToroLoco enforces isolation at three layers:

### Layer 1: Docker Network Air-Gap
`docker-compose.yml` defines two separate bridge networks:
- `tor_egress`: Standard bridge with internet access. Attached **only** to `tor-1` and `tor-2`.
- `crawler_internal`: Configured with `internal: true`, meaning Docker attaches **no default route / external gateway**. Both `crawler` and `postgres` attach **only** to `crawler_internal`.

Result:
- Even if a hypothetical bug bypassed `socks5h://`, the crawler container physically cannot reach the public internet or the host's DNS resolver.
- PostgreSQL (`5432`) and Tor (`9050`, `9051`) are **never** published to the host network.

### Layer 2: Container Hardening
- `tor-1`, `tor-2`, and `crawler` run with dedicated unprivileged UIDs, `read_only: true` root filesystems, `noexec,nosuid` `tmpfs` at `/tmp`, `cap_drop: [ALL]`, and `security_opt: [no-new-privileges:true]`.
- `postgres` (`postgres:17-alpine`) runs isolated on `crawler_internal` with persistent named volume `pg_data` and `no-new-privileges:true`.
- Tor daemons configure `ORPort 0` and `ExitPolicy reject *:*` (client-only, never relay/exit), `AvoidDiskWrites 1`, `SafeLogging 1`, and `IsolateClientAddr IsolateDestAddr IsolateDestPort`.

### Layer 3: Application-Level Guards
- `TorNodeConfig.socks_url` hard-codes `socks5h://` and `TorPool` rejects any non-`socks5h://` scheme.
- No browser engine, no JavaScript execution, no automatic image/media/binary downloads.
- Strict SSRF guard rejecting RFC1918, loopback, link-local, `.local`/`.internal`, and single-label container hostnames (`postgres`, `tor-1`, `tor-2`).
- `TOR_CONTROL_PASSWORD` is salted and hashed dynamically at Tor container startup via `tor --hash-password`.

---

## 3. Configuration Reference

Configuration can be supplied via YAML (`--config examples/toroloco.yaml`), environment variables (`TOROLOCO_*`), and CLI flags (highest precedence).

### Scope Modes (`scope.mode`)
| Mode | Behavior |
| :--- | :--- |
| `onion_only` (default) | Only allows valid Tor v3 `.onion` hosts (56 base32 chars). Rejects clearnet and v2 `.onion`. |
| `clearnet_via_tor` | Only allows public clearnet domains/IPs routed through Tor (useful for censorship/WAF research). |
| `both` | Allows both v3 `.onion` and public clearnet hosts through Tor. |

### Storage Modes (`storage.mode`)
| Mode | Behavior |
| :--- | :--- |
| `metadata_only` (default) | Stores URL, status, timing, title, description, language, headers, SimHash/SHA-256, and link graph. `text_content` is `NULL`. |
| `text_and_metadata` | Also persists cleaned visible text up to `storage.max_text_chars` (default `50000`) and indexes it in `search_vector`. |

### Environment Variables
| Variable | Default | Description |
| :--- | :--- | :--- |
| `TOROLOCO_DATABASE_URL` | `postgresql://toroloco:...@postgres:5432/toroloco` | PostgreSQL DSN for `asyncpg` pool |
| `TOROLOCO_DB_POOL_MAX_SIZE` | `16` | Max `asyncpg` pool connections per crawler container |
| `TOROLOCO_TOR_NODES` | `127.0.0.1:9050:9051` | Comma-separated pool spec (`host:socks_port:control_port`) |
| `TOROLOCO_TOR_CONTROL_PASSWORD` | `None` | Password for Tor ControlPort `AUTHENTICATE` |
| `TOROLOCO_STORAGE_MODE` | `metadata_only` | `metadata_only` or `text_and_metadata` |
| `TOROLOCO_SCOPE` | `onion_only` | `onion_only`, `clearnet_via_tor`, or `both` |
| `TOROLOCO_MAX_CONCURRENCY` | `8` | Number of concurrent async worker coroutines |
| `TOROLOCO_MAX_DEPTH` | `2` | Maximum link traversal depth from seeds |
| `TOROLOCO_MAX_PAGES` | `500` | Maximum pages claimed per run |
| `TOROLOCO_MAX_PAGES_PER_HOST` | `0` (`15` in Compose) | Initial/soft cap per root `.onion` domain (`0` = unlimited) |
| `TOROLOCO_HARD_MAX_PAGES_PER_HOST` | `0` (`50` in Compose) | Dynamic wave ceiling (`cap × 2`) when all pending hosts hit soft cap (`0` = static) |
| `TOROLOCO_PRIORITIZE_EXTERNAL` | `true` | Prioritize external `.onion` (10) & `Onion-Location` (15) over internal links (0) |
| `TOROLOCO_PER_HOST_DELAY` | `3.0` | Minimum seconds between requests to the same host |
| `TOROLOCO_BLOCKLIST_PATH` | `None` | Path to blocklist file (hosts, SHA-256 hashes, `keyword:...`) |
| `TOROLOCO_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `TOROLOCO_LOG_FORMAT` | `console` | `console` or `json` |
| `TOROLOCO_METRICS_PORT` | `0` | Prometheus `/metrics` port (`0` disables HTTP server) |

---

## 4. Operating, Resuming & Horizontal Scaling

### Common Crawl & Maintenance Recipes

```bash
# 1. Inspect every available CLI flag and default value
docker compose run --rm crawler crawl --help

# 2. Run a crawl storing clean extracted body text + metadata (enables full-body FTS & UI reader)
docker compose run --rm crawler crawl \
  --seeds-file /app/examples/seeds.txt \
  --storage-mode text_and_metadata \
  --tui
# Shortcut: make docker-crawl-text

# 3. Longer crawl overriding default limits (max_pages=200, max_depth=2)
docker compose run --rm crawler crawl \
  --seeds-file /app/examples/seeds.txt \
  --storage-mode text_and_metadata \
  --max-pages 5000 \
  --max-depth 4 \
  --concurrency 12 \
  --tui

# 4. Crawl a single seed URL directly
docker compose run --rm crawler crawl \
  --seed http://2gzyxa5ihm7nsggfxnu52rck2vv4rvmdlkiu3zzui5du4xyclen53wid.onion/ \
  --max-pages 50 \
  --tui

# 5. Discover fresh v3 .onion seeds via Ahmia over Tor and enqueue into PostgreSQL
make docker-discover Q="privacy linux wiki"

# 6. Resume the existing frontier with dynamic wave cap (5 -> 10 -> 20 -> 40)
docker compose run --rm crawler crawl \
  --max-pages 500 \
  --max-pages-per-host 5 \
  --hard-max-pages-per-host 40 \
  --tui

# 7. Wipe ALL crawled data from PostgreSQL and start fresh (keeps schema, indexes & containers)
make docker-reset-db
# Equivalent raw command:
# docker compose exec -T postgres psql -U toroloco -d toroloco \
#   -c "TRUNCATE TABLE pages, links, hosts, frontier, crawl_runs RESTART IDENTITY CASCADE;"
```

### Discovery Mode: Ahmia Seeding + External Prioritization + Dynamic Wave Scaling

When mapping the `.onion` ecosystem broadly (instead of indexing hundreds of internal pages from a single seed), combine three built-in mechanisms:

1. **Ahmia Tor Discovery (`discover-ahmia`)**: Queries Ahmia's official v3 `.onion` strictly through `TorPool` (zero clearnet DNS leaks), extracts candidate v3 `.onion` targets from search results, filters them against `UrlSafetyPolicy` and your MD5/SHA-256 blocklist, and enqueues them into `frontier` at `priority=15`.
2. **Priority-First Frontier Ordering**: `claim_next()` orders by `(priority DESC, depth ASC, last_claimed_at ASC, id ASC)`:
   - Seeds: `20`
   - Ahmia discoveries & `Onion-Location` headers: `15`
   - Discovered `external_onion` links: `10`
   - Discovered `external_clearnet` links: `5`
   - Internal links: `0`
3. **Root-Domain Soft → Hard Wave Scaling**:
   - `--max-pages-per-host` caps successful pages across the **entire root `<56chars>.onion` domain** (summing all subdomains such as `www.`, `doc.`, `search.`, `iso.`) so one multi-subdomain site cannot consume the budget.
   - When `--hard-max-pages-per-host` is higher than `--max-pages-per-host` and all pending hosts have hit the current wave cap, the engine automatically doubles the wave limit (`5 → 10 → 20 → 40`) up to the hard ceiling instead of stopping idle — while any newly discovered external `.onion` still jumps immediately to the front of the queue (`priority=10`, `0` pages).

```bash
# Step 1: Discover fresh v3 .onion services via Ahmia over Tor (use --dry-run to preview)
make docker-discover Q="privacy linux wiki"

# Step 2: Crawl with dynamic wave scaling (soft=5 -> waves 10, 20 -> hard ceiling 40)
docker compose run --rm crawler crawl \
  --max-pages 500 \
  --max-depth 3 \
  --max-pages-per-host 5 \
  --hard-max-pages-per-host 40 \
  --tui
```

### Resuming After Interruption
- Sending `SIGINT` (`Ctrl+C`) or `SIGTERM` drains in-flight requests cleanly and marks the run `stopped`.
- If a worker container crashes abruptly (`SIGKILL`), any `in_progress` row whose `claimed_at` lease exceeds `storage.stale_lease_seconds` (default `900s`) is automatically reclaimed back to `pending` on the next initialization without disturbing live sibling workers.
- To resume an unfinished frontier without adding new seeds, simply run `docker compose run --rm crawler crawl`.

### Horizontal Scaling (Multiple Crawler Containers + Tor Pool)
Because PostgreSQL handles concurrency via `FOR UPDATE SKIP LOCKED`:
1. Scale Tor gateways by adding `tor-3`, `tor-4` using the `<<: *tor-common` YAML anchor in `docker-compose.yml` and appending them to `TOROLOCO_TOR_NODES`.
2. Launch multiple independent `crawler` containers simultaneously — each claims distinct URLs atomically with zero duplication.
3. For multi-million-row crawls, adjust `shared_buffers`, `work_mem`, and `max_connections` on the `postgres` service in `docker-compose.yml`.

### Blocklist Format (Ahmia-Compatible)
```text
# 1. Plain domain (matches domain and all subdomains)
unwanted-site.onion

# 2. MD5 hex digest (32 hex chars, official Ahmia blacklist format: https://ahmia.fi/blacklist/)
c50b9578b6357a561909ff29331ad7ad

# 3. SHA-256 hex digest (64 hex chars) of lowercase hostname
e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855

# 4. Case-insensitive keyword matched against URLs, titles, descriptions, and text
keyword:forbidden-term
```

---

## 5. PostgreSQL Schema, Search & Graph Visualization

Inspect the database directly inside the isolated container via `make docker-psql`:

- **`crawl_runs`**: Audit log of crawl runs (`run_id`, timestamps, scope/storage modes, totals).
- **`frontier`**: Deduplicated URL queue (`canonical_url UNIQUE`, `BIGSERIAL`, `TIMESTAMPTZ`, partial indexes on `status = 'pending'` and `status = 'in_progress'`).
- **`pages`**: Page metadata, timings (`elapsed_ms`, `ttfb_ms`), `JSONB` (`headings`, `redirect_chain`), headers (`server_header`, `onion_location`), `content_sha256`, `BIGINT simhash`, `is_near_duplicate`, optional `text_content`, and `search_vector` (`TSVECTOR` with `GIN` index).
- **`links`**: Directed graph edges (`source_canonical_url -> target_canonical_url`, `source_host -> target_host`, `link_type` = `internal | external_onion | external_clearnet`).
- **`hosts`**: Per-host health metrics (`total_requests`, `success_count`, `error_count`, `avg_latency_ms`, `cooldown_until`, `last_claimed_at`).

### Full-Text Search
```bash
# Ranked PostgreSQL websearch query (supports quotes, OR, -exclusion)
make docker-search Q='"onion service" privacy -spam'
```

### Visualizing the Onion Graph & Live Dashboards

You have three complementary ways to explore and monitor crawls:

1. **FastAPI Web Explorer (`make docker-up-ui` -> `http://127.0.0.1:8080`)**:
   - Interactive GIN full-text search (`/search`), page dossiers (`/pages/{id}`), host authority & mirror detection (`/hosts`, `/hosts/{host}`), frontier audit (`/frontier`), interactive HTML5 Canvas topology graph (`/graph`), and REST API (`/api/v1/*`, OpenAPI docs at `/docs`).
   - Runs as PostgreSQL read-only role `toroloco_ro` with strict CSP (`default-src 'self'; img-src 'none'`) and zero external CDNs.
2. **Grafana + Prometheus (`make docker-up-monitoring` -> `http://127.0.0.1:3000` & `:9090`)**:
   - Pre-provisioned `ToroLoco — Tor Crawler & PostgreSQL Overview` dashboard combining live Prometheus telemetry (`crawler:9108` + `postgres-exporter:9187`) with read-only PostgreSQL SQL analytics (`toroloco_ro`).
3. **Offline Graph Exports (`make docker-export`)**:
```bash
# Export JSONL + GraphML (Gephi / NetworkX / Cytoscape) into ./data/
make docker-export

# Export Graphviz DOT
docker compose run --rm crawler export --format dot --output /data/host_graph.dot
dot -Tsvg data/host_graph.dot -o data/host_graph.svg
```

---

## 6. Troubleshooting

| Symptom | Cause & Fix |
| :--- | :--- |
| `No healthy bootstrapped Tor nodes available` | Tor daemons are still establishing initial consensus/circuits (usually 15–45s after `make docker-up`). Re-run `make docker-tor-check` until bootstrap reaches `100%`. |
| `Connection refused` to `postgres:5432` | Ensure PostgreSQL is running (`make docker-up`) and check `docker compose logs postgres`. |
| High timeout rate on `.onion` URLs | Normal on Tor — many hidden services are offline or slow. Increase `request_timeout_seconds` (e.g. `45.0`) and rely on `host_failure_threshold` + `host_cooldown_seconds` so dead sites are sidelined automatically. |
| `tor_newnym_throttled` in debug logs | Expected behavior. Tor ignores `SIGNAL NEWNYM` issued more frequently than once every 10 seconds; ToroLoco enforces a per-node `10.5s` cooldown automatically. |
| `redirect_blocked:ssrf_private_host_blocked` | A target site attempted to redirect to a private/loopback/internal host; the SSRF guard blocked it safely. |

---

## 7. Developer Workflow & Testing

All local development runs inside an isolated `uv` virtual environment:

```bash
make venv        # Sync Python 3.12 .venv
make lint        # Ruff linter (including Bandit security rules)
make typecheck   # Strict Mypy across src/toroloco
make test        # Full unit + integration test suite (mock Tor ControlPort + local HTTP + Postgres mock)
make check       # Run lint + typecheck + test together
```

To run optional live PostgreSQL integration tests against a dedicated test database:
```bash
TOROLOCO_TEST_DATABASE_URL="postgresql://user:pass@localhost:5432/toroloco_test" uv run pytest
```
