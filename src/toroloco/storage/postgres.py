"""Production PostgreSQL persistence using asyncpg, FOR UPDATE SKIP LOCKED, JSONB, and GIN FTS."""

from __future__ import annotations

import json
from datetime import timedelta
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

CREATE INDEX IF NOT EXISTS idx_frontier_pending_priority
    ON frontier (priority DESC, depth ASC, id ASC)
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
        read_only: bool = False,
    ) -> None:
        self.dsn = dsn
        self.storage_mode = storage_mode
        self.pool_min_size = pool_min_size
        self.pool_max_size = pool_max_size
        self.stale_lease_seconds = stale_lease_seconds
        self.simhash_cache_limit = simhash_cache_limit
        self.read_only = read_only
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
            if self.read_only:
                await conn.fetchval("SELECT 1")
                return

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

    async def claim_next(
        self, busy_or_cooled_hosts: set[str], max_pages_per_host: int = 0
    ) -> FrontierItem | None:
        """Atomically claim the highest-priority domain-fair URL using FOR UPDATE SKIP LOCKED."""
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
                      AND (
                          $2::integer <= 0
                          OR (
                              SELECT COALESCE(SUM(h2.success_count), 0)
                              FROM hosts h2
                              WHERE h2.host = f.host
                                 OR (
                                     f.host LIKE '%.onion'
                                     AND (
                                         h2.host = regexp_replace(
                                             f.host, '^.*\\.([a-z2-7]{56}\\.onion)$', '\\1'
                                         )
                                         OR h2.host LIKE '%.' || regexp_replace(
                                             f.host, '^.*\\.([a-z2-7]{56}\\.onion)$', '\\1'
                                         )
                                     )
                                 )
                          ) < $2::integer
                      )
                    ORDER BY
                        f.priority DESC,
                        f.depth ASC,
                        COALESCE(h.last_claimed_at, '1970-01-01'::timestamptz) ASC,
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
                max_pages_per_host,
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
        cooldown_target = now + timedelta(seconds=cooldown_seconds)
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO hosts (
                    host, total_requests, success_count, error_count,
                    consecutive_failures, avg_latency_ms, last_status_code,
                    cooldown_until, last_seen_at
                )
                VALUES (
                    $1::text,
                    1,
                    CASE WHEN $2::boolean THEN 1 ELSE 0 END,
                    CASE WHEN $2::boolean THEN 0 ELSE 1 END,
                    CASE WHEN $2::boolean THEN 0 ELSE 1 END,
                    CASE WHEN $2::boolean THEN $3::double precision ELSE 0.0 END,
                    $4::smallint,
                    CASE WHEN NOT $2::boolean AND 1 >= $5::integer
                        THEN $6::timestamptz
                        ELSE NULL END,
                    $7::timestamptz
                )
                ON CONFLICT (host) DO UPDATE SET
                    total_requests = hosts.total_requests + 1,
                    success_count = hosts.success_count + CASE WHEN $2::boolean THEN 1 ELSE 0 END,
                    error_count = hosts.error_count + CASE WHEN $2::boolean THEN 0 ELSE 1 END,
                    consecutive_failures = CASE
                        WHEN $2::boolean THEN 0
                        ELSE hosts.consecutive_failures + 1
                    END,
                    avg_latency_ms = CASE
                        WHEN NOT $2::boolean THEN hosts.avg_latency_ms
                        WHEN hosts.avg_latency_ms <= 0.0 THEN $3::double precision
                        ELSE (0.3 * $3::double precision + 0.7 * hosts.avg_latency_ms)
                    END,
                    last_status_code = $4::smallint,
                    cooldown_until = CASE
                        WHEN $2::boolean THEN NULL
                        WHEN hosts.consecutive_failures + 1 >= $5::integer
                            THEN $6::timestamptz
                        ELSE hosts.cooldown_until
                    END,
                    last_seen_at = $7::timestamptz
                RETURNING *
                """,
                host,
                success,
                elapsed_ms,
                status_code,
                failure_threshold,
                cooldown_target,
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
                    id,
                    canonical_url,
                    host,
                    title,
                    meta_description,
                    language,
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
                    "id": int(r["id"]),
                    "canonical_url": str(r["canonical_url"]),
                    "host": str(r["host"]),
                    "title": r["title"],
                    "meta_description": r["meta_description"],
                    "language": r["language"],
                    "status_code": int(r["status_code"]),
                    "elapsed_ms": float(r["elapsed_ms"]),
                    "fetched_at": r["fetched_at"].isoformat() if r["fetched_at"] else None,
                    "rank": round(float(r["rank"]), 4),
                }
                for r in rows
            ]

    async def list_pages(
        self,
        host: str | None = None,
        status_code: int | None = None,
        language: str | None = None,
        near_duplicate: bool | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Paginated filtered query over crawled pages."""
        clauses: list[str] = []
        args: list[Any] = []

        if host:
            args.append(host.lower().strip())
            clauses.append(f"host = ${len(args)}")
        if status_code is not None:
            args.append(status_code)
            clauses.append(f"status_code = ${len(args)}")
        if language:
            args.append(language.strip())
            clauses.append(f"language = ${len(args)}")
        if near_duplicate is not None:
            args.append(near_duplicate)
            clauses.append(f"is_near_duplicate = ${len(args)}")

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        async with self.pool.acquire() as conn:
            total = int(
                await conn.fetchval(f"SELECT COUNT(*) FROM pages {where_sql}", *args) or 0  # noqa: S608
            )
            page_args = [*args, limit, offset]
            rows = await conn.fetch(
                f"""
                SELECT
                    id, canonical_url, host, status_code, content_type, content_length,
                    elapsed_ms, ttfb_ms, title, meta_description, language, server_header,
                    onion_location, is_near_duplicate, tor_node_name, fetched_at
                FROM pages
                {where_sql}
                ORDER BY fetched_at DESC, id DESC
                LIMIT ${len(args) + 1} OFFSET ${len(args) + 2}
                """,  # noqa: S608
                *page_args,
            )
            items = [
                {
                    "id": int(r["id"]),
                    "canonical_url": str(r["canonical_url"]),
                    "host": str(r["host"]),
                    "status_code": int(r["status_code"]),
                    "content_type": str(r["content_type"]),
                    "content_length": int(r["content_length"]),
                    "elapsed_ms": round(float(r["elapsed_ms"]), 1),
                    "ttfb_ms": round(float(r["ttfb_ms"]), 1),
                    "title": r["title"],
                    "meta_description": r["meta_description"],
                    "language": r["language"],
                    "server_header": r["server_header"],
                    "onion_location": r["onion_location"],
                    "is_near_duplicate": bool(r["is_near_duplicate"]),
                    "tor_node_name": str(r["tor_node_name"]),
                    "fetched_at": r["fetched_at"].isoformat() if r["fetched_at"] else None,
                }
                for r in rows
            ]
            return items, total

    async def get_page_detail(self, page_id: int) -> dict[str, Any] | None:
        """Fetch full page dossier including outbound and inbound graph edges."""
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT
                    id, run_id, url, canonical_url, host, status_code, content_type,
                    content_length, elapsed_ms, ttfb_ms, tor_node_name, title,
                    meta_description, language, headings, text_content, content_sha256,
                    simhash, is_near_duplicate, server_header, powered_by_header,
                    onion_location, redirect_chain, fetched_at
                FROM pages
                WHERE id = $1
                """,
                page_id,
            )
            if row is None:
                return None

            page = dict(row)
            page["headings"] = (
                json.loads(page["headings"])
                if isinstance(page["headings"], str)
                else page["headings"]
            )
            page["redirect_chain"] = (
                json.loads(page["redirect_chain"])
                if isinstance(page["redirect_chain"], str)
                else page["redirect_chain"]
            )
            if page.get("fetched_at") is not None:
                page["fetched_at"] = page["fetched_at"].isoformat()

            canonical = str(page["canonical_url"])
            out_rows = await conn.fetch(
                """
                SELECT target_canonical_url, target_host, anchor_text, rel, link_type
                FROM links
                WHERE source_canonical_url = $1
                ORDER BY link_type, target_host
                LIMIT 200
                """,
                canonical,
            )
            in_rows = await conn.fetch(
                """
                SELECT source_canonical_url, source_host, anchor_text, link_type
                FROM links
                WHERE target_canonical_url = $1
                ORDER BY source_host
                LIMIT 200
                """,
                canonical,
            )
            page["outbound_links"] = [dict(r) for r in out_rows]
            page["inbound_links"] = [dict(r) for r in in_rows]
            return page

    async def list_hosts(
        self, limit: int = 50, offset: int = 0, min_requests: int = 0
    ) -> list[dict[str, Any]]:
        """List hosts enriched with page counts, uptime percentage, and referring host authority."""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                WITH page_counts AS (
                    SELECT host, COUNT(*) AS page_count
                    FROM pages
                    GROUP BY host
                ),
                authority AS (
                    SELECT target_host AS host, COUNT(DISTINCT source_host) AS referring_hosts
                    FROM links
                    WHERE source_host != target_host
                    GROUP BY target_host
                )
                SELECT
                    h.host,
                    h.total_requests,
                    h.success_count,
                    h.error_count,
                    h.consecutive_failures,
                    ROUND(h.avg_latency_ms::numeric, 1) AS avg_latency_ms,
                    h.last_status_code,
                    h.cooldown_until,
                    h.last_seen_at,
                    COALESCE(pc.page_count, 0) AS page_count,
                    COALESCE(a.referring_hosts, 0) AS referring_hosts,
                    CASE
                        WHEN h.total_requests > 0
                        THEN ROUND(100.0 * h.success_count / h.total_requests, 1)
                        ELSE 0.0
                    END AS uptime_pct
                FROM hosts h
                LEFT JOIN page_counts pc ON pc.host = h.host
                LEFT JOIN authority a ON a.host = h.host
                WHERE h.total_requests >= $1
                ORDER BY referring_hosts DESC, page_count DESC, h.total_requests DESC
                LIMIT $2 OFFSET $3
                """,
                min_requests,
                limit,
                offset,
            )
            return [
                {
                    "host": str(r["host"]),
                    "total_requests": int(r["total_requests"]),
                    "success_count": int(r["success_count"]),
                    "error_count": int(r["error_count"]),
                    "consecutive_failures": int(r["consecutive_failures"]),
                    "avg_latency_ms": float(r["avg_latency_ms"]),
                    "last_status_code": r["last_status_code"],
                    "cooldown_until": (
                        r["cooldown_until"].isoformat() if r["cooldown_until"] else None
                    ),
                    "last_seen_at": r["last_seen_at"].isoformat() if r["last_seen_at"] else None,
                    "page_count": int(r["page_count"]),
                    "referring_hosts": int(r["referring_hosts"]),
                    "uptime_pct": float(r["uptime_pct"]),
                }
                for r in rows
            ]

    async def get_host_detail(self, host: str) -> dict[str, Any] | None:
        """Fetch full host dossier: health, pages, referring/target hosts, and content mirrors."""
        clean_host = host.lower().strip()
        async with self.pool.acquire() as conn:
            h_row = await conn.fetchrow("SELECT * FROM hosts WHERE host = $1", clean_host)
            pages, total_pages = await self.list_pages(host=clean_host, limit=50, offset=0)
            if h_row is None and total_pages == 0:
                return None

            in_hosts = await conn.fetch(
                """
                SELECT source_host AS host, COUNT(*) AS link_count
                FROM links
                WHERE target_host = $1 AND source_host != $1
                GROUP BY source_host
                ORDER BY link_count DESC
                LIMIT 50
                """,
                clean_host,
            )
            out_hosts = await conn.fetch(
                """
                SELECT target_host AS host, link_type, COUNT(*) AS link_count
                FROM links
                WHERE source_host = $1 AND target_host != $1
                GROUP BY target_host, link_type
                ORDER BY link_count DESC
                LIMIT 50
                """,
                clean_host,
            )
            mirrors = await conn.fetch(
                """
                SELECT DISTINCT p2.host
                FROM pages p1
                JOIN pages p2
                  ON p1.content_sha256 = p2.content_sha256
                 AND p1.host != p2.host
                WHERE p1.host = $1 AND p1.content_sha256 IS NOT NULL
                LIMIT 25
                """,
                clean_host,
            )

            total_req = int(h_row["total_requests"]) if h_row else 0
            success_cnt = int(h_row["success_count"]) if h_row else 0
            return {
                "host": clean_host,
                "total_requests": total_req,
                "success_count": success_cnt,
                "error_count": int(h_row["error_count"]) if h_row else 0,
                "consecutive_failures": int(h_row["consecutive_failures"]) if h_row else 0,
                "avg_latency_ms": round(float(h_row["avg_latency_ms"]), 1) if h_row else 0.0,
                "uptime_pct": round(100.0 * success_cnt / total_req, 1) if total_req > 0 else 0.0,
                "last_status_code": h_row["last_status_code"] if h_row else None,
                "cooldown_until": (
                    h_row["cooldown_until"].isoformat()
                    if h_row and h_row["cooldown_until"]
                    else None
                ),
                "last_seen_at": (
                    h_row["last_seen_at"].isoformat() if h_row and h_row["last_seen_at"] else None
                ),
                "total_pages": total_pages,
                "pages": pages,
                "inbound_hosts": [
                    {"host": str(r["host"]), "link_count": int(r["link_count"])} for r in in_hosts
                ],
                "outbound_hosts": [
                    {
                        "host": str(r["host"]),
                        "link_type": str(r["link_type"]),
                        "link_count": int(r["link_count"]),
                    }
                    for r in out_hosts
                ],
                "mirror_hosts": [str(r["host"]) for r in mirrors],
            }

    async def get_host_graph(
        self, limit_edges: int = 250, link_type: str | None = None
    ) -> dict[str, Any]:
        """Return aggregated host-to-host directed graph for interactive visualization."""
        where_clause = "WHERE source_host != target_host"
        args: list[Any] = []
        if link_type:
            args.append(link_type)
            where_clause += f" AND link_type = ${len(args)}"
        args.append(limit_edges)

        async with self.pool.acquire() as conn:
            edge_rows = await conn.fetch(
                f"""
                SELECT source_host, target_host, link_type, COUNT(*) AS weight
                FROM links
                {where_clause}
                GROUP BY source_host, target_host, link_type
                ORDER BY weight DESC
                LIMIT ${len(args)}
                """,  # noqa: S608
                *args,
            )
            node_set: set[str] = set()
            edges: list[dict[str, Any]] = []
            for r in edge_rows:
                src, dst = str(r["source_host"]), str(r["target_host"])
                node_set.add(src)
                node_set.add(dst)
                edges.append(
                    {
                        "source": src,
                        "target": dst,
                        "link_type": str(r["link_type"]),
                        "weight": int(r["weight"]),
                    }
                )

            if not node_set:
                return {"nodes": [], "edges": []}

            host_rows = await conn.fetch(
                """
                SELECT
                    h.host,
                    ROUND(h.avg_latency_ms::numeric, 1) AS avg_latency_ms,
                    (SELECT COUNT(*) FROM pages p WHERE p.host = h.host) AS page_count
                FROM hosts h
                WHERE h.host = ANY($1::text[])
                """,
                list(node_set),
            )
            host_info = {str(r["host"]): dict(r) for r in host_rows}
            nodes = [
                {
                    "id": h,
                    "is_onion": h.endswith(".onion"),
                    "avg_latency_ms": float(host_info.get(h, {}).get("avg_latency_ms", 0.0)),
                    "page_count": int(host_info.get(h, {}).get("page_count", 0)),
                }
                for h in sorted(node_set)
            ]
            return {"nodes": nodes, "edges": edges}

    async def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT
                    run_id, started_at, finished_at, scope_mode,
                    storage_mode, pages_fetched, pages_failed, status
                FROM crawl_runs
                ORDER BY started_at DESC
                LIMIT $1
                """,
                limit,
            )
            return [
                {
                    "run_id": str(r["run_id"]),
                    "started_at": r["started_at"].isoformat() if r["started_at"] else None,
                    "finished_at": r["finished_at"].isoformat() if r["finished_at"] else None,
                    "scope_mode": str(r["scope_mode"]),
                    "storage_mode": str(r["storage_mode"]),
                    "pages_fetched": int(r["pages_fetched"]),
                    "pages_failed": int(r["pages_failed"]),
                    "status": str(r["status"]),
                }
                for r in rows
            ]

    async def list_frontier(
        self, status: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        async with self.pool.acquire() as conn:
            if status:
                rows = await conn.fetch(
                    """
                    SELECT id, canonical_url, host, depth, priority, status,
                           retries, error_reason, updated_at
                    FROM frontier
                    WHERE status = $1
                    ORDER BY updated_at DESC, id DESC
                    LIMIT $2
                    """,
                    status,
                    limit,
                )
            else:
                rows = await conn.fetch(
                    """
                    SELECT id, canonical_url, host, depth, priority, status,
                           retries, error_reason, updated_at
                    FROM frontier
                    ORDER BY updated_at DESC, id DESC
                    LIMIT $1
                    """,
                    limit,
                )
            return [
                {
                    "id": int(r["id"]),
                    "canonical_url": str(r["canonical_url"]),
                    "host": str(r["host"]),
                    "depth": int(r["depth"]),
                    "priority": int(r["priority"]),
                    "status": str(r["status"]),
                    "retries": int(r["retries"]),
                    "error_reason": r["error_reason"],
                    "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None,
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
