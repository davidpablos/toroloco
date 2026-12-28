# ToroLoco Operator & Developer Handbook

This handbook explains how ToroLoco works internally, how to operate it safely in isolated containers, how to tune it for Tor's latency profile, and how to extend or analyze its outputs.

---

## 1. System Architecture

ToroLoco is structured as a modular async pipeline under `src/toroloco/`:

```text
src/toroloco/
├── cli.py                   # Typer CLI, Rich TUI live dashboard, signal handling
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
│   ├── database.py          # Crash-resumable SQLite (WAL) frontier, pages, links & host health
│   └── exporters.py         # JSONL, CSV, GraphML (Gephi/NetworkX), Graphviz DOT exporters
└── observability/
    ├── logging.py           # structlog JSON / colored console structured logging
    └── metrics.py           # Isolated Prometheus CollectorRegistry + /metrics HTTP server
```

### Request Lifecycle

Every URL flows through a strict, defense-in-depth sequence:

1. **Pre-Enqueue Validation (`UrlSafetyPolicy`)**: Canonicalizes the URL, strips fragments and tracking parameters (`utm_*`, `fbclid`, `gclid`), validates `.onion` v3 (56 base32 characters) vs clearnet scope, rejects deprecated `.onion` v2 and private/loopback/internal hosts (SSRF protection), and checks the host/SHA-256/keyword blocklist.
2. **Domain-Fair Claiming (`CrawlDatabase.claim_next`)**: Workers pull pending URLs from SQLite while skipping hosts that are currently active or inside a failure circuit-breaker cooldown, breaking ties by least-recently-crawled host so one massive `.onion` site never starves other domains.
3. **Politeness & `robots.txt` (`PolitenessManager`)**: Fetches and caches `/robots.txt` **strictly over Tor** (TTL 1 hour), respects `Disallow` and `Crawl-delay`, enforces `max_per_host_concurrency` (default `1`), and sleeps `per_host_delay_seconds` between requests to the same host.
4. **Tor-Routed Streaming Fetch (`TorHttpFetcher` + `TorPool`)**:
   - Selects the healthiest Tor node with lowest EWMA latency.
   - Connects strictly via `socks5h://` (`rdns=True`) with `DummyCookieJar()` (no tracking cookies stored).
   - Follows HTTP `3xx` redirects **manually** (`allow_redirects=False`), re-validating every hop through `UrlSafetyPolicy` so a malicious page cannot redirect the crawler to `127.0.0.1:9051` or out-of-scope clearnet hosts.
   - Evaluates `Content-Type` headers *before* reading the body and streams in 16 KiB chunks up to `max_response_bytes` (default 2 MiB).
   - Automatically rotates Tor circuits via `SIGNAL NEWNYM` when request thresholds or status codes (`403`, `429`, `503`) trigger, strictly respecting Tor's 10-second `NEWNYM` cooldown.
5. **Parsing, Safety Check & Deduplication (`HtmlParser` + `SimHash`)**:
   - Parses HTML with C-backed `lxml`, extracts `<title>`, `<meta description>`, `<html lang>`, headings, `Server`/`X-Powered-By`, `Onion-Location` (header or `<meta http-equiv>`), and canonical outbound links.
   - Runs a **post-fetch keyword blocklist check** before writing anything to SQLite.
   - Computes SHA-256 and 64-bit SimHash of visible text to flag near-duplicates.
   - In default `metadata_only` mode, discards raw visible text after hashing so body text is never stored on disk.
6. **Persistence & Discovery (`CrawlDatabase`)**: Saves the page and directed `links` edges atomically in WAL-mode SQLite, updates `hosts` latency/health stats, and enqueues eligible outbound links at `depth + 1`.

---

## 2. Host Isolation & OpSec Architecture

ToroLoco enforces isolation at three layers:

### Layer 1: Docker Network Air-Gap
`docker-compose.yml` defines two separate bridge networks:
- `tor_egress`: Standard bridge with internet access. Attached **only** to `tor-1` and `tor-2`.
- `crawler_internal`: Configured with `internal: true`, meaning Docker attaches **no default route / external gateway**. The `crawler` container connects **only** to `crawler_internal`.

Result: Even if a hypothetical bug bypassed `socks5h://`, the crawler container physically cannot reach the public internet or the host's DNS resolver.

### Layer 2: Container Hardening
Every container (`tor-1`, `tor-2`, `crawler`) runs with:
- Dedicated unprivileged UID/GID (`tor` / `toroloco:10001`).
- `read_only: true` root filesystem with `noexec,nosuid` `tmpfs` mounted at `/tmp`.
- `cap_drop: [ALL]` and `security_opt: [no-new-privileges:true]`.
- Tor daemons configure `ORPort 0` and `ExitPolicy reject *:*` (client-only, never relay/exit), `AvoidDiskWrites 1`, `SafeLogging 1`, and `IsolateClientAddr IsolateDestAddr IsolateDestPort`.
- No Tor ports (`9050` / `9051`) are exposed to the host network.

### Layer 3: Application-Level Guards
- `TorNodeConfig.socks_url` hard-codes `socks5h://` and `TorPool` rejects any non-`socks5h://` scheme.
- No browser engine, no JavaScript execution, no automatic image/media/binary downloads.
- Strict SSRF guard rejecting RFC1918, loopback, link-local, `.local`/`.internal`, and single-label container hostnames.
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
| `text_and_metadata` | Also persists cleaned visible text up to `storage.max_text_chars` (default `50000`). |

### Environment Variables
| Variable | Default | Description |
| :--- | :--- | :--- |
| `TOROLOCO_TOR_NODES` | `127.0.0.1:9050:9051` | Comma-separated pool spec (`host:socks_port:control_port`) |
| `TOROLOCO_TOR_CONTROL_PASSWORD` | `None` | Password for Tor ControlPort `AUTHENTICATE` |
| `TOROLOCO_DB_PATH` | `data/toroloco.db` | Path to SQLite WAL database |
| `TOROLOCO_STORAGE_MODE` | `metadata_only` | `metadata_only` or `text_and_metadata` |
| `TOROLOCO_SCOPE` | `onion_only` | `onion_only`, `clearnet_via_tor`, or `both` |
| `TOROLOCO_MAX_CONCURRENCY` | `8` | Number of concurrent worker coroutines |
| `TOROLOCO_MAX_DEPTH` | `2` | Maximum link traversal depth from seeds |
| `TOROLOCO_MAX_PAGES` | `500` | Maximum pages claimed per run |
| `TOROLOCO_PER_HOST_DELAY` | `3.0` | Minimum seconds between requests to the same host |
| `TOROLOCO_BLOCKLIST_PATH` | `None` | Path to blocklist file (hosts, SHA-256 hashes, `keyword:...`) |
| `TOROLOCO_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `TOROLOCO_LOG_FORMAT` | `console` | `console` or `json` |
| `TOROLOCO_METRICS_PORT` | `0` | Prometheus `/metrics` port (`0` disables HTTP server) |

---

## 4. Operating & Resuming Crawls

### Resuming After Interruption
Because frontier state lives in SQLite (`frontier` table):
- Sending `SIGINT` (`Ctrl+C`) or `SIGTERM` drains in-flight requests cleanly and marks the run `stopped`.
- If the process is killed abruptly (`SIGKILL`), the next startup automatically resets any stale `in_progress` rows back to `pending`.
- To resume an interrupted crawl without adding new seeds, simply run `toroloco crawl` pointing to the same `--db` path.

### Scaling the Tor Pool
Tor circuits have high latency (1–15s per `.onion` request). Adding more Tor nodes increases circuit parallelism without overloading a single daemon:
1. Duplicate the `tor-2` service block in `docker-compose.yml` as `tor-3` (3 lines via YAML anchor `<<: *tor-common`).
2. Append `,tor-3:9050:9051` to `TOROLOCO_TOR_NODES`.
3. Verify all nodes with `make docker-tor-check`.

### Blocklist Format (Ahmia-Compatible)
Lines starting with `#` are comments. Three rule formats are supported simultaneously:

```text
# 1. Plain domain (matches domain and all subdomains)
unwanted-site.onion

# 2. SHA-256 hex digest of lowercase hostname (compatible with Ahmia banned lists)
e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855

# 3. Case-insensitive keyword matched against URLs, titles, descriptions, and text
keyword:forbidden-term
```

---

## 5. SQLite Schema & Data Analysis

You can query `data/toroloco.db` directly with `sqlite3` or export via CLI:

- **`crawl_runs`**: Audit log of every crawl execution (run ID, timestamps, scope/storage modes, totals).
- **`frontier`**: Persistent deduplicated URL queue (`canonical_url UNIQUE`, depth, priority, status, retries, error reasons).
- **`pages`**: Crawled page metadata, timings (`elapsed_ms`, `ttfb_ms`), headers (`server_header`, `onion_location`), `content_sha256`, `simhash`, `is_near_duplicate`, and optional `text_content`.
- **`links`**: Directed graph edges (`source_canonical_url -> target_canonical_url`, `source_host -> target_host`, `link_type` = `internal | external_onion | external_clearnet`).
- **`hosts`**: Per-host health metrics (`total_requests`, `success_count`, `error_count`, `avg_latency_ms`, `cooldown_until`).

### Visualizing the Onion Graph
Export to GraphML or DOT:

```bash
# Gephi / NetworkX / Cytoscape
make docker-export
# -> ./data/pages.jsonl
# -> ./data/host_graph.graphml

# Graphviz SVG rendering (if dot is installed)
docker compose run --rm crawler export --format dot --output /data/host_graph.dot --db /data/toroloco.db
dot -Tsvg data/host_graph.dot -o data/host_graph.svg
```

---

## 6. Troubleshooting

| Symptom | Cause & Fix |
| :--- | :--- |
| `No healthy bootstrapped Tor nodes available` | Tor daemons are still establishing initial consensus/circuits (usually 15–45s after `docker compose up`). Re-run `make docker-tor-check` until bootstrap reaches `100%`. |
| High timeout rate on `.onion` URLs | Normal on Tor — many hidden services are offline or slow. Increase `request_timeout_seconds` (e.g. `45.0`) and rely on `host_failure_threshold` + `host_cooldown_seconds` so dead sites are sidelined automatically. |
| `tor_newnym_throttled` in debug logs | Expected behavior. Tor ignores `SIGNAL NEWNYM` issued more frequently than once every 10 seconds; ToroLoco enforces a per-node `10.5s` cooldown automatically. |
| `redirect_blocked:ssrf_private_host_blocked` | A target site attempted to redirect to a private/loopback/internal host; the SSRF guard blocked it safely. |
| `disallowed_content_type:...` | Target returned binary/media content (image, PDF, archive); ToroLoco aborted the stream before downloading the body. |

---

## 7. Developer Workflow & Testing

All local development runs inside an isolated `uv` virtual environment:

```bash
make venv        # Sync Python 3.12 .venv
make lint        # Ruff linter (including Bandit security rules)
make typecheck   # Strict Mypy across src/toroloco
make test        # Full unit + integration test suite (mock Tor ControlPort + local HTTP server)
make check       # Run lint + typecheck + test together
```

The test suite requires **no live Tor daemon and no internet access**: it spins up an in-process async mock Tor ControlPort server and an `aiohttp.web` test server to verify protocol parsing, rotation throttling, redirect SSRF blocking, streaming caps, SimHash deduplication, crash recovery, and end-to-end crawling deterministically.
