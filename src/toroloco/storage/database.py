"""Async SQLite (WAL mode) persistence for frontier, pages, link graph, and host health."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite

from toroloco.config.settings import StorageMode
from toroloco.models import FrontierItem, FrontierStatus, HostHealth, ParsedPage, utc_now
from toroloco.safety.simhash import from_signed_int64, hamming_distance, to_signed_int64

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS crawl_runs (
    run_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    scope_mode TEXT NOT NULL,
    storage_mode TEXT NOT NULL,
    pages_fetched INTEGER NOT NULL DEFAULT 0,
    pages_failed INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'running'
);

CREATE TABLE IF NOT EXISTS frontier (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT NOT NULL,
    canonical_url TEXT NOT NULL UNIQUE,
    host TEXT NOT NULL,
    depth INTEGER NOT NULL DEFAULT 0,
    priority INTEGER NOT NULL DEFAULT 0,
    discovered_from TEXT,
    retries INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    error_reason TEXT,
    next_attempt_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_frontier_schedule
    ON frontier (status, next_attempt_at, depth, priority, id);

CREATE INDEX IF NOT EXISTS idx_frontier_host
    ON frontier (host, status);

CREATE TABLE IF NOT EXISTS pages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    url TEXT NOT NULL,
    canonical_url TEXT NOT NULL UNIQUE,
    host TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    content_type TEXT NOT NULL,
    content_length INTEGER NOT NULL,
    elapsed_ms REAL NOT NULL,
    ttfb_ms REAL NOT NULL,
    tor_node_name TEXT NOT NULL,
    title TEXT,
    meta_description TEXT,
    language TEXT,
    headings_json TEXT NOT NULL,
    text_content TEXT,
    content_sha256 TEXT,
    simhash INTEGER,
    is_near_duplicate INTEGER NOT NULL DEFAULT 0,
    server_header TEXT,
    powered_by_header TEXT,
    onion_location TEXT,
    redirect_chain_json TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_pages_host ON pages (host);
CREATE INDEX IF NOT EXISTS idx_pages_status ON pages (status_code);
CREATE INDEX IF NOT EXISTS idx_pages_sha256 ON pages (content_sha256);

CREATE TABLE IF NOT EXISTS links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_canonical_url TEXT NOT NULL,
    source_host TEXT NOT NULL,
    target_canonical_url TEXT NOT NULL,
    target_host TEXT NOT NULL,
    anchor_text TEXT NOT NULL,
    rel TEXT NOT NULL,
    link_type TEXT NOT NULL,
    discovered_at TEXT NOT NULL,
    UNIQUE(source_canonical_url, target_canonical_url)
);

CREATE INDEX IF NOT EXISTS idx_links_source_host ON links (source_host);
CREATE INDEX IF NOT EXISTS idx_links_target_host ON links (target_host);

CREATE TABLE IF NOT EXISTS hosts (
    host TEXT PRIMARY KEY,
    total_requests INTEGER NOT NULL DEFAULT 0,
    success_count INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    avg_latency_ms REAL NOT NULL DEFAULT 0.0,
    last_status_code INTEGER,
    cooldown_until TEXT,
    last_seen_at TEXT
);
"""


def _iso(dt: datetime | None) -> str | None:
    return dt.astimezone(UTC).isoformat() if dt is not None else None


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    return datetime.fromisoformat(raw)


class CrawlDatabase:
    """Crash-resumable SQLite store for frontier scheduling, pages, graph edges, and host stats."""

    def __init__(
        self, db_path: Path, storage_mode: StorageMode = StorageMode.METADATA_ONLY
    ) -> None:
        self.db_path = db_path
        self.storage_mode = storage_mode
        self._conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()
        self._seen_simhashes: list[int] = []
        self._host_last_claimed: dict[str, float] = {}

    async def initialize(self) -> None:
        """Open SQLite connection with WAL pragmas, ensure schema, and recover stale jobs."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self.db_path)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode = WAL;")
        await conn.execute("PRAGMA synchronous = NORMAL;")
        await conn.execute("PRAGMA foreign_keys = ON;")
        await conn.execute("PRAGMA busy_timeout = 10000;")
        await conn.executescript(SCHEMA_SQL)

        # Crash recovery: return any previously interrupted 'in_progress' items to 'pending'
        now = _iso(utc_now())
        await conn.execute(
            "UPDATE frontier SET status = ?, updated_at = ? WHERE status = ?",
            (FrontierStatus.PENDING.value, now, FrontierStatus.IN_PROGRESS.value),
        )
        await conn.commit()

        # Pre-load existing SimHashes for fast in-memory near-duplicate detection
        cursor = await conn.execute(
            "SELECT simhash FROM pages WHERE simhash IS NOT NULL AND simhash != 0"
        )
        rows = await cursor.fetchall()
        self._seen_simhashes = [from_signed_int64(int(row["simhash"])) for row in rows]
        self._conn = conn

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("CrawlDatabase has not been initialized.")
        return self._conn

    async def start_run(self, run_id: str, scope_mode: str, storage_mode: str) -> None:
        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO crawl_runs (run_id, started_at, scope_mode, storage_mode, status)
                VALUES (?, ?, ?, ?, 'running')
                """,
                (run_id, _iso(utc_now()), scope_mode, storage_mode),
            )
            await self.conn.commit()

    async def finish_run(
        self, run_id: str, pages_fetched: int, pages_failed: int, status: str = "completed"
    ) -> None:
        async with self._write_lock:
            await self.conn.execute(
                """
                UPDATE crawl_runs
                SET finished_at = ?, pages_fetched = ?, pages_failed = ?, status = ?
                WHERE run_id = ?
                """,
                (_iso(utc_now()), pages_fetched, pages_failed, status, run_id),
            )
            await self.conn.commit()

    async def enqueue_url(
        self,
        url: str,
        canonical_url: str,
        host: str,
        depth: int,
        priority: int = 0,
        discovered_from: str | None = None,
    ) -> bool:
        """Insert a URL into the persistent frontier if unseen. Returns True if inserted."""
        now = _iso(utc_now())
        async with self._write_lock:
            cursor = await self.conn.execute(
                """
                INSERT OR IGNORE INTO frontier
                (url, canonical_url, host, depth, priority, discovered_from,
                 retries, status, next_attempt_at, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
                """,
                (
                    url,
                    canonical_url,
                    host,
                    depth,
                    priority,
                    discovered_from,
                    FrontierStatus.PENDING.value,
                    now,
                    now,
                    now,
                ),
            )
            await self.conn.commit()
            return cursor.rowcount > 0

    async def enqueue_many(self, items: list[tuple[str, str, str, int, int, str | None]]) -> int:
        """Batch-insert candidate URLs; returns number of newly enqueued items."""
        if not items:
            return 0
        now = _iso(utc_now())
        rows = [
            (
                url,
                canonical_url,
                host,
                depth,
                priority,
                discovered_from,
                FrontierStatus.PENDING.value,
                now,
                now,
                now,
            )
            for (url, canonical_url, host, depth, priority, discovered_from) in items
        ]
        async with self._write_lock:
            before = self.conn.total_changes
            await self.conn.executemany(
                """
                INSERT OR IGNORE INTO frontier
                (url, canonical_url, host, depth, priority, discovered_from,
                 retries, status, next_attempt_at, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
                """,
                rows,
            )
            await self.conn.commit()
            return self.conn.total_changes - before

    async def claim_next(self, busy_or_cooled_hosts: set[str]) -> FrontierItem | None:
        """Atomically claim the next ready frontier URL using domain-fair scheduling."""
        now = utc_now()
        now_iso = _iso(now)

        async with self._write_lock:
            # Fetch a small candidate window ordered by depth ASC, priority DESC, id ASC
            cursor = await self.conn.execute(
                """
                SELECT id, url, canonical_url, host, depth, priority, discovered_from, retries
                FROM frontier
                WHERE status = ? AND next_attempt_at <= ?
                ORDER BY depth ASC, priority DESC, id ASC
                LIMIT 64
                """,
                (FrontierStatus.PENDING.value, now_iso),
            )
            candidates = await cursor.fetchall()
            if not candidates:
                return None

            # Domain-fair selection: prefer hosts not currently active/cooled,
            # breaking ties by least-recently-claimed host timestamp.
            eligible = [row for row in candidates if row["host"] not in busy_or_cooled_hosts]
            if not eligible:
                return None

            chosen = min(
                eligible,
                key=lambda row: (
                    int(row["depth"]),
                    self._host_last_claimed.get(str(row["host"]), 0.0),
                    -int(row["priority"]),
                    int(row["id"]),
                ),
            )

            await self.conn.execute(
                "UPDATE frontier SET status = ?, updated_at = ? WHERE id = ?",
                (FrontierStatus.IN_PROGRESS.value, now_iso, int(chosen["id"])),
            )
            await self.conn.commit()
            self._host_last_claimed[str(chosen["host"])] = now.timestamp()

            return FrontierItem(
                id=int(chosen["id"]),
                url=str(chosen["url"]),
                canonical_url=str(chosen["canonical_url"]),
                host=str(chosen["host"]),
                depth=int(chosen["depth"]),
                priority=int(chosen["priority"]),
                discovered_from=chosen["discovered_from"],
                retries=int(chosen["retries"]),
                status=FrontierStatus.IN_PROGRESS,
            )

    async def mark_frontier_status(
        self, item_id: int, status: FrontierStatus, error_reason: str | None = None
    ) -> None:
        async with self._write_lock:
            await self.conn.execute(
                "UPDATE frontier SET status = ?, error_reason = ?, updated_at = ? WHERE id = ?",
                (status.value, error_reason, _iso(utc_now()), item_id),
            )
            await self.conn.commit()

    async def requeue_frontier_item(
        self, item_id: int, retries: int, delay_seconds: float, error_reason: str
    ) -> None:
        now = utc_now()
        next_attempt = now + timedelta(seconds=delay_seconds)
        async with self._write_lock:
            await self.conn.execute(
                """
                UPDATE frontier
                SET status = ?, retries = ?, error_reason = ?, next_attempt_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    FrontierStatus.PENDING.value,
                    retries,
                    error_reason,
                    _iso(next_attempt),
                    _iso(now),
                    item_id,
                ),
            )
            await self.conn.commit()

    async def pending_count(self) -> int:
        cursor = await self.conn.execute(
            "SELECT COUNT(*) AS cnt FROM frontier WHERE status IN (?, ?)",
            (FrontierStatus.PENDING.value, FrontierStatus.IN_PROGRESS.value),
        )
        row = await cursor.fetchone()
        return int(row["cnt"]) if row else 0

    def is_near_duplicate(self, simhash: int | None, threshold: int) -> bool:
        """Check whether `simhash` falls within Hamming distance `threshold` of any stored page."""
        if simhash is None or simhash == 0:
            return False
        return any(
            hamming_distance(simhash, existing) <= threshold for existing in self._seen_simhashes
        )

    async def save_page(self, run_id: str, page: ParsedPage) -> None:
        """Persist parsed page metadata, optional text content, and outbound graph edges."""
        stored_text = (
            page.text_content if self.storage_mode == StorageMode.TEXT_AND_METADATA else None
        )
        simhash_db = to_signed_int64(page.simhash) if page.simhash is not None else None
        fetched_iso = _iso(page.fetched_at)

        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO pages (
                    run_id, url, canonical_url, host, status_code, content_type,
                    content_length, elapsed_ms, ttfb_ms, tor_node_name,
                    title, meta_description, language, headings_json, text_content,
                    content_sha256, simhash, is_near_duplicate, server_header,
                    powered_by_header, onion_location, redirect_chain_json, fetched_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(canonical_url) DO UPDATE SET
                    run_id = excluded.run_id,
                    status_code = excluded.status_code,
                    content_type = excluded.content_type,
                    content_length = excluded.content_length,
                    elapsed_ms = excluded.elapsed_ms,
                    ttfb_ms = excluded.ttfb_ms,
                    tor_node_name = excluded.tor_node_name,
                    title = excluded.title,
                    meta_description = excluded.meta_description,
                    language = excluded.language,
                    headings_json = excluded.headings_json,
                    text_content = excluded.text_content,
                    content_sha256 = excluded.content_sha256,
                    simhash = excluded.simhash,
                    is_near_duplicate = excluded.is_near_duplicate,
                    server_header = excluded.server_header,
                    powered_by_header = excluded.powered_by_header,
                    onion_location = excluded.onion_location,
                    redirect_chain_json = excluded.redirect_chain_json,
                    fetched_at = excluded.fetched_at
                """,
                (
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
                    json.dumps(page.headings, ensure_ascii=False),
                    stored_text,
                    page.content_sha256,
                    simhash_db,
                    1 if page.is_near_duplicate else 0,
                    page.server_header,
                    page.powered_by_header,
                    page.onion_location,
                    json.dumps(page.redirect_chain, ensure_ascii=False),
                    fetched_iso,
                ),
            )

            if page.links:
                link_rows = [
                    (
                        page.canonical_url,
                        page.host,
                        link.canonical_url,
                        link.target_host,
                        link.anchor_text[:200],
                        link.rel[:100],
                        link.link_type.value,
                        fetched_iso,
                    )
                    for link in page.links
                ]
                await self.conn.executemany(
                    """
                    INSERT OR IGNORE INTO links (
                        source_canonical_url, source_host, target_canonical_url,
                        target_host, anchor_text, rel, link_type, discovered_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    link_rows,
                )

            await self.conn.commit()
            if page.simhash is not None and page.simhash != 0:
                self._seen_simhashes.append(page.simhash)

    async def record_host_outcome(
        self,
        host: str,
        success: bool,
        elapsed_ms: float,
        status_code: int | None,
        failure_threshold: int,
        cooldown_seconds: float,
    ) -> HostHealth:
        """Update per-host reachability stats and circuit breaker cooldown."""
        now = utc_now()
        async with self._write_lock:
            cursor = await self.conn.execute("SELECT * FROM hosts WHERE host = ?", (host,))
            row = await cursor.fetchone()
            if row is None:
                total_req = 1
                success_cnt = 1 if success else 0
                err_cnt = 0 if success else 1
                consec_fail = 0 if success else 1
                avg_lat = elapsed_ms if success else 0.0
            else:
                total_req = int(row["total_requests"]) + 1
                success_cnt = int(row["success_count"]) + (1 if success else 0)
                err_cnt = int(row["error_count"]) + (0 if success else 1)
                consec_fail = 0 if success else int(row["consecutive_failures"]) + 1
                prev_avg = float(row["avg_latency_ms"])
                if success:
                    avg_lat = elapsed_ms if prev_avg <= 0.0 else (0.3 * elapsed_ms + 0.7 * prev_avg)
                else:
                    avg_lat = prev_avg

            cooldown_until: datetime | None = None
            if consec_fail >= failure_threshold:
                cooldown_until = now + timedelta(seconds=cooldown_seconds)

            await self.conn.execute(
                """
                INSERT INTO hosts (
                    host, total_requests, success_count, error_count,
                    consecutive_failures, avg_latency_ms, last_status_code,
                    cooldown_until, last_seen_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(host) DO UPDATE SET
                    total_requests = excluded.total_requests,
                    success_count = excluded.success_count,
                    error_count = excluded.error_count,
                    consecutive_failures = excluded.consecutive_failures,
                    avg_latency_ms = excluded.avg_latency_ms,
                    last_status_code = excluded.last_status_code,
                    cooldown_until = excluded.cooldown_until,
                    last_seen_at = excluded.last_seen_at
                """,
                (
                    host,
                    total_req,
                    success_cnt,
                    err_cnt,
                    consec_fail,
                    avg_lat,
                    status_code,
                    _iso(cooldown_until),
                    _iso(now),
                ),
            )
            await self.conn.commit()
            return HostHealth(
                host=host,
                total_requests=total_req,
                success_count=success_cnt,
                error_count=err_cnt,
                consecutive_failures=consec_fail,
                avg_latency_ms=avg_lat,
                last_status_code=status_code,
                cooldown_until=cooldown_until,
                last_seen_at=now,
            )

    async def get_summary_stats(self) -> dict[str, Any]:
        """Return aggregate database statistics for CLI reporting."""
        stats: dict[str, Any] = {}
        queries = {
            "pages_total": "SELECT COUNT(*) FROM pages",
            "pages_near_duplicate": "SELECT COUNT(*) FROM pages WHERE is_near_duplicate = 1",
            "links_total": "SELECT COUNT(*) FROM links",
            "hosts_total": "SELECT COUNT(*) FROM hosts",
            "frontier_pending": "SELECT COUNT(*) FROM frontier WHERE status = 'pending'",
            "frontier_done": "SELECT COUNT(*) FROM frontier WHERE status = 'done'",
            "frontier_failed": "SELECT COUNT(*) FROM frontier WHERE status = 'failed'",
            "frontier_skipped": "SELECT COUNT(*) FROM frontier WHERE status = 'skipped'",
            "runs_total": "SELECT COUNT(*) FROM crawl_runs",
        }
        for key, sql in queries.items():
            cur = await self.conn.execute(sql)
            row = await cur.fetchone()
            stats[key] = int(row[0]) if row else 0

        cur_lat = await self.conn.execute("SELECT AVG(elapsed_ms) FROM pages")
        lat_row = await cur_lat.fetchone()
        stats["avg_elapsed_ms"] = round(float(lat_row[0]), 1) if lat_row and lat_row[0] else 0.0

        cur_top = await self.conn.execute(
            """
            SELECT host, COUNT(*) AS page_count, ROUND(AVG(elapsed_ms), 1) AS avg_ms
            FROM pages
            GROUP BY host
            ORDER BY page_count DESC
            LIMIT 10
            """
        )
        stats["top_hosts"] = [dict(r) for r in await cur_top.fetchall()]
        return stats

    async def fetch_all_pages(self) -> list[dict[str, Any]]:
        cur = await self.conn.execute("SELECT * FROM pages ORDER BY id ASC")
        return [dict(row) for row in await cur.fetchall()]

    async def fetch_all_links(self) -> list[dict[str, Any]]:
        cur = await self.conn.execute("SELECT * FROM links ORDER BY id ASC")
        return [dict(row) for row in await cur.fetchall()]

    async def fetch_all_hosts(self) -> list[dict[str, Any]]:
        cur = await self.conn.execute("SELECT * FROM hosts ORDER BY total_requests DESC")
        return [dict(row) for row in await cur.fetchall()]

    async def get_active_cooldown_hosts(self) -> set[str]:
        now_iso = _iso(utc_now())
        cur = await self.conn.execute(
            "SELECT host FROM hosts WHERE cooldown_until IS NOT NULL AND cooldown_until > ?",
            (now_iso,),
        )
        rows = await cur.fetchall()
        return {str(r["host"]) for r in rows}
