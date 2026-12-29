"""Unit tests for PostgresCrawlRepository SQL queries, pool lifecycle, and optional live PG test."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

from toroloco.config.settings import StorageMode
from toroloco.models import ExtractedLink, FrontierStatus, LinkType, ParsedPage
from toroloco.storage.postgres import POSTGRES_SCHEMA_SQL, PostgresCrawlRepository


class _FakeAsyncpgConnection:
    """Records executed SQL queries and arguments for unit-testing PostgresCrawlRepository."""

    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple[Any, ...]]] = []
        self.fetch_results: list[list[dict[str, Any]]] = []
        self.fetchrow_results: list[dict[str, Any] | None] = []
        self.fetchval_results: list[Any] = []

    async def execute(self, sql: str, *args: Any) -> str:
        self.executed.append((sql, args))
        return "OK"

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.executed.append((sql, args))
        return self.fetch_results.pop(0) if self.fetch_results else []

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        self.executed.append((sql, args))
        return self.fetchrow_results.pop(0) if self.fetchrow_results else None

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.executed.append((sql, args))
        return self.fetchval_results.pop(0) if self.fetchval_results else None

    @asynccontextmanager
    async def transaction(self) -> Any:
        yield


class _FakeAsyncpgPool:
    def __init__(self, conn: _FakeAsyncpgConnection) -> None:
        self.conn = conn
        self.closed = False

    @asynccontextmanager
    async def acquire(self) -> Any:
        yield self.conn

    async def close(self) -> None:
        self.closed = True


def test_postgres_schema_contains_key_production_constructs() -> None:
    assert "CREATE TABLE IF NOT EXISTS frontier" in POSTGRES_SCHEMA_SQL
    assert "WHERE status = 'pending'" in POSTGRES_SCHEMA_SQL
    assert "USING GIN (search_vector)" in POSTGRES_SCHEMA_SQL
    assert "JSONB" in POSTGRES_SCHEMA_SQL
    assert "TIMESTAMPTZ" in POSTGRES_SCHEMA_SQL


async def test_postgres_repository_queries_skip_locked_unnest_and_fts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_conn = _FakeAsyncpgConnection()
    fake_pool = _FakeAsyncpgPool(fake_conn)
    create_pool_mock = AsyncMock(return_value=fake_pool)
    monkeypatch.setattr("asyncpg.create_pool", create_pool_mock)

    repo = PostgresCrawlRepository(
        dsn="postgresql://toroloco:pw@postgres:5432/toroloco",
        storage_mode=StorageMode.METADATA_ONLY,
    )

    # initialize() -> schema DDL + lease recovery + simhash preload
    fake_conn.fetch_results.append([{"simhash": 123456}])
    await repo.initialize()
    create_pool_mock.assert_awaited_once()
    assert repo.is_near_duplicate(123456, threshold=0) is True

    # enqueue_many() uses UNNEST bulk insert
    fake_conn.fetchval_results.append(2)
    added = await repo.enqueue_many(
        [
            ("http://a.onion/", "http://a.onion/", "a.onion", 0, 10, None),
            ("http://b.onion/", "http://b.onion/", "b.onion", 0, 10, None),
        ]
    )
    assert added == 2
    assert "UNNEST(" in fake_conn.executed[-1][0]

    # claim_next() uses FOR UPDATE OF f SKIP LOCKED + updates hosts.last_claimed_at
    fake_conn.fetchrow_results.append(
        {
            "id": 42,
            "url": "http://a.onion/",
            "canonical_url": "http://a.onion/",
            "host": "a.onion",
            "depth": 0,
            "priority": 10,
            "discovered_from": None,
            "retries": 0,
        }
    )
    claimed = await repo.claim_next({"busy.onion"}, max_pages_per_host=15)
    assert claimed is not None
    assert claimed.id == 42
    assert claimed.status == FrontierStatus.IN_PROGRESS
    claim_sql, claim_args = fake_conn.executed[-2]
    assert "FOR UPDATE OF f SKIP LOCKED" in claim_sql
    assert "f.priority DESC" in claim_sql
    assert claim_args[1] == 15
    assert "last_claimed_at" in fake_conn.executed[-1][0]

    # save_page() persists metadata_only (text_content=None) + UNNEST links
    page = ParsedPage(
        url="http://a.onion/",
        canonical_url="http://a.onion/",
        host="a.onion",
        status_code=200,
        content_type="text/html",
        content_length=512,
        elapsed_ms=120.0,
        ttfb_ms=60.0,
        tor_node_name="tor-1",
        title="Onion A",
        text_content="Should be dropped in metadata_only mode",
        simhash=999,
        links=[
            ExtractedLink(
                url="http://b.onion/",
                canonical_url="http://b.onion/",
                target_host="b.onion",
                anchor_text="B",
                rel="",
                link_type=LinkType.EXTERNAL_ONION,
            )
        ],
    )
    await repo.save_page("run-1", page)
    # Second-to-last execute is pages upsert; check text_content arg ($15 -> index 14) is None
    page_sql, page_args = fake_conn.executed[-2]
    assert "INSERT INTO pages" in page_sql
    assert page_args[14] is None
    assert "INSERT INTO links" in fake_conn.executed[-1][0]

    # search_pages() uses websearch_to_tsquery + ts_rank
    fake_conn.fetch_results.append(
        [
            {
                "id": 1,
                "canonical_url": "http://a.onion/",
                "host": "a.onion",
                "title": "Onion A",
                "meta_description": "Desc",
                "language": "en",
                "status_code": 200,
                "elapsed_ms": 120.0,
                "fetched_at": datetime.now(UTC),
                "rank": 0.75,
            }
        ]
    )
    results = await repo.search_pages("onion")
    assert len(results) == 1
    assert results[0]["id"] == 1
    assert "websearch_to_tsquery" in fake_conn.executed[-1][0]

    await repo.close()
    assert fake_pool.closed is True


async def test_postgres_repository_read_only_skips_ddl(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_conn = _FakeAsyncpgConnection()
    fake_conn.fetchval_results.append(1)
    fake_pool = _FakeAsyncpgPool(fake_conn)
    monkeypatch.setattr("asyncpg.create_pool", AsyncMock(return_value=fake_pool))

    repo = PostgresCrawlRepository(
        dsn="postgresql://toroloco_ro:pw@postgres:5432/toroloco",
        read_only=True,
    )
    await repo.initialize()
    assert len(fake_conn.executed) == 1
    assert fake_conn.executed[0][0] == "SELECT 1"
    await repo.close()


@pytest.mark.skipif(
    not os.getenv("TOROLOCO_TEST_DATABASE_URL"),
    reason="Set TOROLOCO_TEST_DATABASE_URL to run live PostgreSQL integration tests.",
)
async def test_live_postgresql_roundtrip() -> None:
    dsn = os.environ["TOROLOCO_TEST_DATABASE_URL"]
    repo = PostgresCrawlRepository(dsn=dsn, storage_mode=StorageMode.TEXT_AND_METADATA)
    await repo.initialize()
    try:
        stats = await repo.get_summary_stats()
        assert "pages_total" in stats
    finally:
        await repo.close()
