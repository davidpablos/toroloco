# ADR-0004: PostgreSQL 17 Frontier (`SKIP LOCKED`), GIN Full-Text Search & Politeness

- **Status:** Accepted
- **Date:** 2026-12-28

## Context

A serious web crawler quickly accumulates hundreds of thousands to millions of discovered URLs, link-graph edges, and page metadata records. Additionally:
- Running multiple worker coroutines — or horizontally scaling multiple crawler containers — requires contention-free concurrent queue claiming without duplicate work.
- Single-writer embedded databases (like SQLite) become a bottleneck under high write volume, lack native `FOR UPDATE SKIP LOCKED` multi-consumer queues, and offer weaker indexing for large graphs and full-text search.
- Naive FIFO queues allow one massive website to monopolize all workers, and dead `.onion` services cause repeated 35-second timeout stalls.

## Decision

We use **PostgreSQL 17** via **`asyncpg`** (connection pooled) behind a clean `CrawlRepository` protocol (`src/toroloco/storage/repository.py`):

1. **Contention-Free Distributed Frontier (`FOR UPDATE OF f SKIP LOCKED`)**:
   - `claim_next()` executes an atomic CTE that skips busy/cooled hosts and root `.onion` domains at their current page cap, orders by `(priority DESC, depth ASC, last_claimed_at ASC, id ASC)` to prioritize external `.onion` discovery while keeping **domain-fair scheduling**, locks one eligible row with `SKIP LOCKED`, transitions it to `in_progress` with a `claimed_at` lease timestamp, and updates `hosts.last_claimed_at`.
   - When `hard_max_pages_per_host > max_pages_per_host` and no eligible hosts remain in the current wave, the engine dynamically doubles the active wave cap (`soft → 2× → ... → hard`) instead of stalling idle.
   - Multiple `crawler` containers can run concurrently against the same PostgreSQL instance with zero duplicate claims.
2. **High-Scale Indexing & Bulk Ingestion**:
   - **Partial indexes** (`WHERE status = 'pending'` and `WHERE status = 'in_progress'`) keep scheduler and lease-recovery indexes tiny even when `frontier` contains millions of completed URLs.
   - Bulk URL and link-edge insertion uses PostgreSQL **`UNNEST`** arrays in a single network round-trip.
   - `JSONB` stores structured headings and redirect chains; `BIGSERIAL` / `BIGINT` accommodates multi-million-row scale and 64-bit SimHash values.
3. **Built-In Full-Text Search (`TSVECTOR` + `GIN`)**:
   - `pages.search_vector` is a `GENERATED ALWAYS AS (...) STORED` `TSVECTOR` column weighting `title` (A), `meta_description` (B), and optional `text_content` (C) using the language-agnostic `'simple'` dictionary, backed by a `GIN` index and exposed via `toroloco search`.
4. **Lease-Based Crash Recovery & Circuit Breakers**:
   - On startup, `in_progress` rows whose `claimed_at` lease exceeds `stale_lease_seconds` are automatically reclaimed back to `pending` without disturbing live sibling containers.
   - Per-host `asyncio.Semaphore`, `per_host_delay_seconds`, Tor-routed `/robots.txt` caching, and SQL-persisted host cooldowns prevent hammering live services or stalling on dead `.onion` hosts.
5. **Network-Isolated Deployment & Testability**:
   - In Docker Compose, `postgres:17-alpine` attaches **exclusively** to `crawler_internal` (`internal: true`) — never exposed to the host or internet.
   - An `InMemoryCrawlRepository` implementing `CrawlRepository` allows deterministic, zero-dependency unit and integration tests inside `.venv`.

## Consequences

- **Positive**: Production-ready throughput, horizontal multi-container scaling out of the box, rich SQL analytics + GIN full-text search, and clean storage abstraction.
- **Negative**: Requires running the containerized PostgreSQL service (`make docker-up`) for persistent crawls instead of a single local file.
