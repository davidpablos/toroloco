# ADR-0004: Crash-Resumable SQLite WAL Frontier & Domain-Fair Politeness

- **Status:** Accepted
- **Date:** 2026-12-28

## Context

Tor crawls run over long durations with frequent timeouts, flaky hidden services, and potential operator interruptions (`Ctrl+C`, container restarts). An in-memory `asyncio.Queue` loses all discovered URLs on crash, while standing up external Redis + PostgreSQL services adds operational complexity for single-node research crawls.

Furthermore, naive FIFO queues allow one large website with thousands of internal links to monopolize all workers, and dead `.onion` services cause repeated 35-second timeout stalls.

## Decision

1. **Single-File SQLite with WAL Mode (`aiosqlite`)**:
   - `PRAGMA journal_mode = WAL`, `synchronous = NORMAL`, `busy_timeout = 10000`.
   - Stores `frontier`, `pages`, `links`, `hosts`, and `crawl_runs` in one portable, inspectable database file (`./data/toroloco.db`).
   - On startup, any stale `in_progress` frontier entries from an abrupt crash are atomically reset to `pending`.
2. **Domain-Fair Scheduling**:
   - `claim_next()` excludes hosts currently at their concurrency limit or in circuit-breaker cooldown, and selects the least-recently-claimed host at the shallowest crawl depth.
3. **Politeness & Circuit Breakers**:
   - Per-host `asyncio.Semaphore(max_per_host_concurrency)` (default `1`) and configurable `per_host_delay_seconds` (default `3.0s`), combined with Tor-routed `/robots.txt` `Crawl-delay`.
   - After `host_failure_threshold` consecutive errors (default `3`), the host enters cooldown (`host_cooldown_seconds`, default `300s`) so workers immediately move on to healthy targets.
4. **Content Deduplication**:
   - Exact content hashing via SHA-256 and near-duplicate detection via 64-bit **SimHash** (3-word shingles, configurable Hamming distance threshold).

## Consequences

- **Positive**: Zero external database infrastructure, crash-resumable crawls, easy SQL inspection, and resilient behavior against dead `.onion` services.
- **Negative**: Single-writer SQLite limits horizontal multi-machine scaling (future multi-machine deployments would swap `CrawlDatabase` for PostgreSQL/Redis behind the same interface).
