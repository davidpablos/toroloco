"""Production PostgreSQL persistence using asyncpg, FOR UPDATE SKIP LOCKED, JSONB, and GIN FTS."""

from __future__ import annotations

import json
from typing import Any

import asyncpg

from toroloco.config.settings import StorageMode
from toroloco.models import FrontierItem, FrontierStatus, HostHealth, ParsedPage, utc_now
from toroloco.safety.simhash import from_signed_int64, hamming_distance, to_signed_int64

POSTGRES_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS crawl_runs (
    run_id TEXT PRIMARY KEY,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    scope_mode TEXT NOT NULL,
    storage_mode TEXT NOT NULL,
    pages_fetched BIGINT NOT NULL DEFAULT 0,
    pages_failed BIGINT NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'running'
);

CREATE TABLE IF NOT EXISTS frontier (
    id BIGSERIAL PRIMARY KEY,
    url TEXT NOT NULL,
    canonical_url TEXT NOT NULL UNIQUE,
    host TEXT NOT NULL,
    depth SMALLINT NOT NULL DEFAULT 0,
    priority SMALLINT NOT NULL DEFAULT 0,
    discovered_from TEXT,
    retries SMALLINT NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    error_reason TEXT,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    claimed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Partial indexes keep scheduling & lease recovery compact even with millions of completed URLs
CREATE INDEX IF NOT EXISTS idx_frontier_pending_schedule
    ON frontier (depth ASC, priority DESC, id ASC)
    WHERE status = 'pending';

CREATE INDEX IF NOT EXISTS idx_frontier_pending_host
    ON frontier (host)
    WHERE status = 'pending';

CREATE INDEX IF NOT EXISTS idx_frontier_in_progress_lease
    ON frontier (claimed_at)
    WHERE status = 'in_progress';

CREATE TABLE IF NOT EXISTS pages (
    id BIGSERIAL PRIMARY KEY,
    run_id TEXT NOT NULL,
    url TEXT NOT NULL,
    canonical_url TEXT NOT NULL UNIQUE,
    host TEXT NOT NULL,
    status_code SMALLINT NOT NULL,
    content_type TEXT NOT NULL,
    content_length INTEGER NOT NULL,
    elapsed_ms DOUBLE PRECISION NOT NULL,
    ttfb_ms DOUBLE PRECISION NOT NULL,
    tor_node_name TEXT NOT NULL,
    title TEXT,
    meta_description TEXT,
    language TEXT,
    headings JSONB NOT NULL DEFAULT '[]'::jsonb,
    text_content TEXT,
    content_sha256 TEXT,
    simhash BIGINT,
    is_near_duplicate BOOLEAN NOT NULL DEFAULT FALSE,
    server_header TEXT,
    powered_by_header TEXT,
    onion_location TEXT,
    redirect_chain JSONB NOT NULL DEFAULT '[]'::jsonb,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    search_vector TSVECTOR GENERATED ALWAYS AS (
        setweight(to_tsvector('simple', COALESCE(title, '')), 'A') ||
        setweight(to_tsvector('simple', COALESCE(meta_description, '')), 'B') ||
        setweight(to_tsvector('simple', COALESCE(text_content, '')), 'C')
    ) STORED
);

CREATE INDEX IF NOT EXISTS idx_pages_host ON pages (host);
CREATE INDEX IF NOT EXISTS idx_pages_status ON pages (status_code);
CREATE INDEX IF NOT EXISTS idx_pages_sha256 ON pages (content_sha256);
CREATE INDEX IF NOT EXISTS idx_pages_search_gin ON pages USING GIN (search_vector);

CREATE TABLE IF NOT EXISTS links (
    id BIGSERIAL PRIMARY KEY,
    source_canonical_url TEXT NOT NULL,
    source_host TEXT NOT NULL,
    target_canonical_url TEXT NOT NULL,
    target_host TEXT NOT NULL,
    anchor_text TEXT NOT NULL,
    rel TEXT NOT NULL,
    link_type TEXT NOT NULL,
    discovered_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (source_canonical_url, target_canonical_url)
);

CREATE INDEX IF NOT EXISTS idx_links_source_host ON links (source_host);
CREATE INDEX IF NOT EXISTS idx_links_target_host ON links (target_host);
CREATE INDEX IF NOT EXISTS idx_links_type ON links (link_type);

CREATE TABLE IF NOT EXISTS hosts (
    host TEXT PRIMARY KEY,
    total_requests BIGINT NOT NULL DEFAULT 0,
    success_count BIGINT NOT NULL DEFAULT 0,
    error_count BIGINT NOT NULL DEFAULT 0,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    avg_latency_ms DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    last_status_code SMALLINT,
    cooldown_until TIMESTAMPTZ,
    last_claimed_at TIMESTAMPTZ,
    last_seen_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_hosts_cooldown
    ON hosts (cooldown_until)
    WHERE cooldown_until IS NOT NULL;
"""


class PostgresCrawlRepository:
    """High-throughput PostgreSQL repository with SKIP LOCKED frontier and GIN full-text search."""

    def __init__(
        self,
        dsn: str,
        storage_mode: StorageMode = StorageMode.METADATA_ONLY,
        pool_min_size: int = 2,
        pool_max_size: int = 16,
        stale_lease_seconds: int = 900,
        simhash_cache_limit: int = 100_000,
    ) -> None:
        self.dsn = dsn
        self.storage_mode = storage_mode
        self.pool_min_size = pool_min_size
        self.pool_max_size = pool_max_size
        self.stale_lease_seconds = stale_lease_seconds
        self.simhash_cache_limit = simhash_cache_limit
        self._pool: asyncpg.Pool | None = None
        self._seen_simhashes: list[int] = []

    @property
    def pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("PostgresCrawlRepository has not been initialized.")
        return self._pool

    async def initialize(self) -> None:
        """Create asyncpg connection pool, bootstrap schema, and reclaim expired worker leases."""
        if self._pool is None:
            self._pool = await asyncpg.create_pool(
                dsn=self.dsn,
                min_size=self.pool_min_size,
                max_size=self.pool_max_size,
                command_timeout=30.0,
            )

        async with self.pool.acquire() as conn:
            await conn.execute(POSTGRES_SCHEMA_SQL)

            # Lease-based crash recovery: reclaim abandoned in_progress rows from crashed workers
            await conn.execute(
                """
                UPDATE frontier
                SET status = $1, claimed_at = NULL, updated_at = NOW()
                WHERE status = $2
                  AND (
                      claimed_at IS NULL
                      OR claimed_at < NOW() - make_interval(secs => $3::double precision)
                  )
                """,
                FrontierStatus.PENDING.value,
                FrontierStatus.IN_PROGRESS.value,
                float(self.stale_lease_seconds),
            )

            rows = await conn.fetch(
                """
                SELECT simhash
                FROM pages
                WHERE simhash IS NOT NULL AND simhash != 0
                ORDER BY id DESC
                LIMIT $1
                """,
                self.simhash_cache_limit,
            )
            self._seen_simhashes = [from_signed_int64(int(r["simhash"])) for r in rows]

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def start_run(self, run_id: str, scope_mode: str, storage_mode: str) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO crawl_runs (run_id, started_at, scope_mode, storage_mode, status)
                VALUES ($1, NOW(), $2, $3, 'running')
                """,
                run_id,
                scope_mode,
                storage_mode,
            )

    async def finish_run(
        self, run_id: str, pages_fetched: int, pages_failed: int, status: str = "completed"
    ) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE crawl_runs
                SET finished_at = NOW(), pages_fetched = $2, pages_failed = $3, status = $4
                WHERE run_id = $1
                """,
                run_id,
                pages_fetched,
                pages_failed,
                status,
            )

    async def enqueue_url(
        self,
        url: str,
        canonical_url: str,
        host: str,
        depth: int,
        priority: int = 0,
        discovered_from: str | None = None,
    ) -> bool:
        """Insert a single URL into the frontier if unseen. Returns True if inserted."""
        async with self.pool.acquire() as conn:
            inserted_id = await conn.fetchval(
                """
                INSERT INTO frontier (
                    url, canonical_url, host, depth, priority, discovered_from, status
                )
                VALUES ($1, $2, $3, $4, $5, $6, 'pending')
                ON CONFLICT (canonical_url) DO NOTHING
                RETURNING id
                """,
                url,
                canonical_url,
                host,
                depth,
                priority,
                discovered_from,
            )
            return inserted_id is not None

    async def enqueue_many(self, items: list[tuple[str, str, str, int, int, str | None]]) -> int:
        """Bulk-insert URLs in a single PostgreSQL round-trip via UNNEST."""
        if not items:
            return 0

        urls = [i[0] for i in items]
        canonicals = [i[1] for i in items]
        hosts = [i[2] for i in items]
        depths = [i[3] for i in items]
        priorities = [i[4] for i in items]
        sources = [i[5] for i in items]

        async with self.pool.acquire() as conn:
            count = await conn.fetchval(
                """
                WITH inserted AS (
                    INSERT INTO frontier (
                        url, canonical_url, host, depth, priority, discovered_from, status
                    )
                    SELECT u, c, h, d, p, s, 'pending'
                    FROM UNNEST(
                        $1::text[],
                        $2::text[],
                        $3::text[],
                        $4::smallint[],
                        $5::smallint[],
                        $6::text[]
                    ) AS t(u, c, h, d, p, s)
                    ON CONFLICT (canonical_url) DO NOTHING
                    RETURNING 1
                )
                SELECT COUNT(*) FROM inserted
                """,
                urls,
                canonicals,
                hosts,
                depths,
                priorities,
                sources,
            )
            return int(count or 0)

    async def claim_next(self, busy_or_cooled_hosts: set[str]) -> FrontierItem | None:
        """Atomically claim the next domain-fair URL using FOR UPDATE SKIP LOCKED."""
        excluded = list(busy_or_cooled_hosts)
        async with self.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                """
                WITH candidate AS (
                    SELECT f.id
                    FROM frontier f
                    LEFT JOIN hosts h ON h.host = f.host
                    WHERE f.status = 'pending'
                      AND f.next_attempt_at <= NOW()
                      AND NOT (f.host = ANY($1::text[]))
                      AND (h.cooldown_until IS NULL OR h.cooldown_until <= NOW())
                    ORDER BY
                        f.depth ASC,
                        COALESCE(h.last_claimed_at, '1970-01-01'::timestamptz) ASC,
                        f.priority DESC,
                        f.id ASC
                    FOR UPDATE OF f SKIP LOCKED
                    LIMIT 1
                )
                UPDATE frontier f
                SET status = 'in_progress', claimed_at = NOW(), updated_at = NOW()
                FROM candidate
                WHERE f.id = candidate.id
                RETURNING
                    f.id, f.url, f.canonical_url, f.host,
                    f.depth, f.priority, f.discovered_from, f.retries
                """,
                excluded,
            )
            if row is None:
                return None

            await conn.execute(
                """
                INSERT INTO hosts (host, last_claimed_at)
                VALUES ($1, NOW())
                ON CONFLICT (host) DO UPDATE SET last_claimed_at = NOW()
                """,
                str(row["host"]),
            )

            return FrontierItem(
                id=int(row["id"]),
                url=str(row["url"]),
                canonical_url=str(row["canonical_url"]),
                host=str(row["host"]),
                depth=int(row["depth"]),
                priority=int(row["priority"]),
                discovered_from=row["discovered_from"],
                retries=int(row["retries"]),
                status=FrontierStatus.IN_PROGRESS,
            )

    async def mark_frontier_status(
        self, item_id: int, status: FrontierStatus, error_reason: str | None = None
    ) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE frontier
                SET status = $2, error_reason = $3, claimed_at = NULL, updated_at = NOW()
                WHERE id = $1
                """,
                item_id,
                status.value,
                error_reason,
            )

    async def requeue_frontier_item(
        self, item_id: int, retries: int, delay_seconds: float, error_reason: str
    ) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE frontier
                SET
                    status = 'pending',
                    retries = $2,
                    error_reason = $3,
                    claimed_at = NULL,
                    next_attempt_at = NOW() + make_interval(secs => $4::double precision),
                    updated_at = NOW()
                WHERE id = $1
                """,
                item_id,
                retries,
                error_reason,
                float(delay_seconds),
            )

    async def pending_count(self) -> int:
        async with self.pool.acquire() as conn:
            cnt = await conn.fetchval(
                "SELECT COUNT(*) FROM frontier WHERE status IN ('pending', 'in_progress')"
            )
            return int(cnt or 0)

    def is_near_duplicate(self, simhash: int | None, threshold: int) -> bool:
        """Check whether `simhash` falls within Hamming distance `threshold` of seen pages."""
        if simhash is None or simhash == 0:
            return False
        return any(
            hamming_distance(simhash, existing) <= threshold for existing in self._seen_simhashes
        )

    async def save_page(self, run_id: str, page: ParsedPage) -> None:
        """Persist parsed page metadata, JSONB structures, FTS vector, and bulk graph edges."""
        stored_text = (
            page.text_content if self.storage_mode == StorageMode.TEXT_AND_METADATA else None
        )
        simhash_db = to_signed_int64(page.simhash) if page.simhash is not None else None
        headings_json = json.dumps(page.headings, ensure_ascii=False)
        redirects_json = json.dumps(page.redirect_chain, ensure_ascii=False)

        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute(
                """
                INSERT INTO pages (
                    run_id, url, canonical_url, host, status_code, content_type,
                    content_length, elapsed_ms, ttfb_ms, tor_node_name,
                    title, meta_description, language, headings, text_content,
                    content_sha256, simhash, is_near_duplicate, server_header,
                    powered_by_header, onion_location, redirect_chain, fetched_at
                )
                VALUES (
                    $1, $2, $3, $4, $5, $6,
                    $7, $8, $9, $10,
                    $11, $12, $13, $14::jsonb, $15,
                    $16, $17, $18, $19,
                    $20, $21, $22::jsonb, $23
                )
                ON CONFLICT (canonical_url) DO UPDATE SET
                    run_id = EXCLUDED.run_id,
                    status_code = EXCLUDED.status_code,
                    content_type = EXCLUDED.content_type,
                    content_length = EXCLUDED.content_length,
                    elapsed_ms = EXCLUDED.elapsed_ms,
                    ttfb_ms = EXCLUDED.ttfb_ms,
                    tor_node_name = EXCLUDED.tor_node_name,
                    title = EXCLUDED.title,
                    meta_description = EXCLUDED.meta_description,
                    language = EXCLUDED.language,
                    headings = EXCLUDED.headings,
                    text_content = EXCLUDED.text_content,
                    content_sha256 = EXCLUDED.content_sha256,
                    simhash = EXCLUDED.simhash,
                    is_near_duplicate = EXCLUDED.is_near_duplicate,
                    server_header = EXCLUDED.server_header,
                    powered_by_header = EXCLUDED.powered_by_header,
                    onion_location = EXCLUDED.onion_location,
                    redirect_chain = EXCLUDED.redirect_chain,
                    fetched_at = EXCLUDED.fetched_at
                """,
                run_id,
                page.url,
                page.canonical_url,
                page.host,
                page.status_code,
                page.content_type,
                page.content_length,
                page.elapsed_ms,
                page.ttfb_ms,
                page.tor_node_name,
                page.title,
                page.meta_description,
                page.language,
                headings_json,
                stored_text,
                page.content_sha256,
                simhash_db,
                page.is_near_duplicate,
                page.server_header,
                page.powered_by_header,
                page.onion_location,
                redirects_json,
                page.fetched_at,
            )

            if page.links:
                await conn.execute(
                    """
                    INSERT INTO links (
                        source_canonical_url, source_host, target_canonical_url,
                        target_host, anchor_text, rel, link_type, discovered_at
                    )
                    SELECT
                        $1::text, $2::text, t.target_url, t.target_host,
                        t.anchor, t.rel, t.ltype, $8::timestamptz
                    FROM UNNEST(
                        $3::text[],
                        $4::text[],
                        $5::text[],
                        $6::text[],
                        $7::text[]
                    ) AS t(target_url, target_host, anchor, rel, ltype)
                    ON CONFLICT (source_canonical_url, target_canonical_url) DO NOTHING
                    """,
                    page.canonical_url,
                    page.host,
                    [link.canonical_url for link in page.links],
                    [link.target_host for link in page.links],
                    [link.anchor_text[:200] for link in page.links],
                    [link.rel[:100] for link in page.links],
                    [link.link_type.value for link in page.links],
                    page.fetched_at,
                )

        if page.simhash is not None and page.simhash != 0:
            self._seen_simhashes.append(page.simhash)
            if len(self._seen_simhashes) > self.simhash_cache_limit:
                self._seen_simhashes = self._seen_simhashes[-self.simhash_cache_limit :]

    async def record_host_outcome(
        self,
        host: str,
        success: bool,
        elapsed_ms: float,
        status_code: int | None,
        failure_threshold: int,
        cooldown_seconds: float,
    ) -> HostHealth:
        """Atomically update per-host reachability stats and circuit-breaker cooldown in SQL."""
        now = utc_now()
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO hosts (
                    host, total_requests, success_count, error_count,
                    consecutive_failures, avg_latency_ms, last_status_code,
                    cooldown_until, last_seen_at
                )
                VALUES (
                    $1,
                    1,
                    CASE WHEN $2 THEN 1 ELSE 0 END,
                    CASE WHEN $2 THEN 0 ELSE 1 END,
                    CASE WHEN $2 THEN 0 ELSE 1 END,
                    CASE WHEN $2 THEN $3 ELSE 0.0 END,
                    $4,
                    CASE WHEN NOT $2 AND 1 >= $5
                        THEN $7 + make_interval(secs => $6::double precision)
                        ELSE NULL END,
                    $7
                )
                ON CONFLICT (host) DO UPDATE SET
                    total_requests = hosts.total_requests + 1,
                    success_count = hosts.success_count + CASE WHEN $2 THEN 1 ELSE 0 END,
                    error_count = hosts.error_count + CASE WHEN $2 THEN 0 ELSE 1 END,
                    consecutive_failures = CASE
                        WHEN $2 THEN 0
                        ELSE hosts.consecutive_failures + 1
                    END,
                    avg_latency_ms = CASE
                        WHEN NOT $2 THEN hosts.avg_latency_ms
                        WHEN hosts.avg_latency_ms <= 0.0 THEN $3
                        ELSE (0.3 * $3 + 0.7 * hosts.avg_latency_ms)
                    END,
                    last_status_code = $4,
                    cooldown_until = CASE
                        WHEN $2 THEN NULL
                        WHEN hosts.consecutive_failures + 1 >= $5
                            THEN $7 + make_interval(secs => $6::double precision)
                        ELSE hosts.cooldown_until
                    END,
                    last_seen_at = $7
                RETURNING *
                """,
                host,
                success,
                elapsed_ms,
                status_code,
                failure_threshold,
                float(cooldown_seconds),
                now,
            )
            assert row is not None
            return HostHealth(
                host=str(row["host"]),
                total_requests=int(row["total_requests"]),
                success_count=int(row["success_count"]),
                error_count=int(row["error_count"]),
                consecutive_failures=int(row["consecutive_failures"]),
                avg_latency_ms=float(row["avg_latency_ms"]),
                last_status_code=row["last_status_code"],
                cooldown_until=row["cooldown_until"],
                last_seen_at=row["last_seen_at"],
            )

    async def get_summary_stats(self) -> dict[str, Any]:
        """Return aggregate PostgreSQL crawl statistics and top hosts."""
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT
                    (SELECT COUNT(*) FROM pages) AS pages_total,
                    (SELECT COUNT(*) FROM pages WHERE is_near_duplicate) AS pages_near_duplicate,
                    (SELECT COUNT(*) FROM links) AS links_total,
                    (SELECT COUNT(*) FROM hosts) AS hosts_total,
                    (SELECT COUNT(*) FROM frontier WHERE status = 'pending') AS frontier_pending,
                    (SELECT COUNT(*) FROM frontier WHERE status = 'done') AS frontier_done,
                    (SELECT COUNT(*) FROM frontier WHERE status = 'failed') AS frontier_failed,
                    (SELECT COUNT(*) FROM frontier WHERE status = 'skipped') AS frontier_skipped,
                    (SELECT COUNT(*) FROM crawl_runs) AS runs_total,
                    (SELECT COALESCE(ROUND(AVG(elapsed_ms)::numeric, 1), 0.0) FROM pages)
                        AS avg_elapsed_ms
                """
            )
            top_rows = await conn.fetch(
                """
                SELECT
                    host,
                    COUNT(*) AS page_count,
                    ROUND(AVG(elapsed_ms)::numeric, 1) AS avg_ms
                FROM pages
                GROUP BY host
                ORDER BY page_count DESC
                LIMIT 10
                """
            )
            assert row is not None
            stats: dict[str, Any] = {
                "pages_total": int(row["pages_total"]),
                "pages_near_duplicate": int(row["pages_near_duplicate"]),
                "links_total": int(row["links_total"]),
                "hosts_total": int(row["hosts_total"]),
                "frontier_pending": int(row["frontier_pending"]),
                "frontier_done": int(row["frontier_done"]),
                "frontier_failed": int(row["frontier_failed"]),
                "frontier_skipped": int(row["frontier_skipped"]),
                "runs_total": int(row["runs_total"]),
                "avg_elapsed_ms": float(row["avg_elapsed_ms"]),
                "top_hosts": [
                    {
                        "host": str(r["host"]),
                        "page_count": int(r["page_count"]),
                        "avg_ms": float(r["avg_ms"]),
                    }
                    for r in top_rows
                ],
            }
            return stats

    async def search_pages(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        """Execute ranked full-text search using PostgreSQL GIN index + websearch_to_tsquery."""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT
                    canonical_url,
                    host,
                    title,
                    meta_description,
                    status_code,
                    elapsed_ms,
                    fetched_at,
                    ts_rank(search_vector, websearch_to_tsquery('simple', $1)) AS rank
                FROM pages
                WHERE search_vector @@ websearch_to_tsquery('simple', $1)
                ORDER BY rank DESC, fetched_at DESC
                LIMIT $2
                """,
                query,
                limit,
            )
            return [
                {
                    "canonical_url": str(r["canonical_url"]),
                    "host": str(r["host"]),
                    "title": r["title"],
                    "meta_description": r["meta_description"],
                    "status_code": int(r["status_code"]),
                    "elapsed_ms": float(r["elapsed_ms"]),
                    "fetched_at": r["fetched_at"].isoformat() if r["fetched_at"] else None,
                    "rank": round(float(r["rank"]), 4),
                }
                for r in rows
            ]

    async def fetch_all_pages(self) -> list[dict[str, Any]]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT
                    id, run_id, url, canonical_url, host, status_code, content_type,
                    content_length, elapsed_ms, ttfb_ms, tor_node_name, title,
                    meta_description, language, headings, text_content, content_sha256,
                    simhash, is_near_duplicate, server_header, powered_by_header,
                    onion_location, redirect_chain, fetched_at
                FROM pages
                ORDER BY id ASC
                """
            )
            result: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["headings"] = (
                    json.loads(d["headings"]) if isinstance(d["headings"], str) else d["headings"]
                )
                d["redirect_chain"] = (
                    json.loads(d["redirect_chain"])
                    if isinstance(d["redirect_chain"], str)
                    else d["redirect_chain"]
                )
                if d.get("fetched_at") is not None:
                    d["fetched_at"] = d["fetched_at"].isoformat()
                result.append(d)
            return result

    async def fetch_all_links(self) -> list[dict[str, Any]]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT
                    id, source_canonical_url, source_host, target_canonical_url,
                    target_host, anchor_text, rel, link_type, discovered_at
                FROM links
                ORDER BY id ASC
                """
            )
            result: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                if d.get("discovered_at") is not None:
                    d["discovered_at"] = d["discovered_at"].isoformat()
                result.append(d)
            return result

    async def fetch_all_hosts(self) -> list[dict[str, Any]]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("SELECT * FROM hosts ORDER BY total_requests DESC")
            result: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                for ts_col in ("cooldown_until", "last_claimed_at", "last_seen_at"):
                    if d.get(ts_col) is not None:
                        d[ts_col] = d[ts_col].isoformat()
                result.append(d)
            return result

    async def get_active_cooldown_hosts(self) -> set[str]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT host FROM hosts WHERE cooldown_until IS NOT NULL AND cooldown_until > NOW()"
            )
            return {str(r["host"]) for r in rows}
