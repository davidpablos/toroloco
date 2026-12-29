"""Repository protocol decoupling the crawler engine from storage backends."""

from __future__ import annotations

from typing import Any, Protocol

from toroloco.models import FrontierItem, FrontierStatus, HostHealth, ParsedPage


class CrawlRepository(Protocol):
    """Async persistence contract for frontier scheduling, pages, graph edges, and host health."""

    async def initialize(self) -> None: ...

    async def close(self) -> None: ...

    async def start_run(self, run_id: str, scope_mode: str, storage_mode: str) -> None: ...

    async def finish_run(
        self, run_id: str, pages_fetched: int, pages_failed: int, status: str = "completed"
    ) -> None: ...

    async def enqueue_url(
        self,
        url: str,
        canonical_url: str,
        host: str,
        depth: int,
        priority: int = 0,
        discovered_from: str | None = None,
    ) -> bool: ...

    async def enqueue_many(
        self, items: list[tuple[str, str, str, int, int, str | None]]
    ) -> int: ...

    async def claim_next(
        self, busy_or_cooled_hosts: set[str], max_pages_per_host: int = 0
    ) -> FrontierItem | None: ...

    async def mark_frontier_status(
        self, item_id: int, status: FrontierStatus, error_reason: str | None = None
    ) -> None: ...

    async def requeue_frontier_item(
        self, item_id: int, retries: int, delay_seconds: float, error_reason: str
    ) -> None: ...

    async def pending_count(self) -> int: ...

    def is_near_duplicate(self, simhash: int | None, threshold: int) -> bool: ...

    async def save_page(self, run_id: str, page: ParsedPage) -> None: ...

    async def record_host_outcome(
        self,
        host: str,
        success: bool,
        elapsed_ms: float,
        status_code: int | None,
        failure_threshold: int,
        cooldown_seconds: float,
    ) -> HostHealth: ...

    async def get_summary_stats(self) -> dict[str, Any]: ...

    async def search_pages(self, query: str, limit: int = 20) -> list[dict[str, Any]]: ...

    async def list_pages(
        self,
        host: str | None = None,
        status_code: int | None = None,
        language: str | None = None,
        near_duplicate: bool | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]: ...

    async def get_page_detail(self, page_id: int) -> dict[str, Any] | None: ...

    async def list_hosts(
        self, limit: int = 50, offset: int = 0, min_requests: int = 0
    ) -> list[dict[str, Any]]: ...

    async def get_host_detail(self, host: str) -> dict[str, Any] | None: ...

    async def get_host_graph(
        self, limit_edges: int = 250, link_type: str | None = None
    ) -> dict[str, Any]: ...

    async def list_runs(self, limit: int = 20) -> list[dict[str, Any]]: ...

    async def list_frontier(
        self, status: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]: ...

    async def fetch_all_pages(self) -> list[dict[str, Any]]: ...

    async def fetch_all_links(self) -> list[dict[str, Any]]: ...

    async def fetch_all_hosts(self) -> list[dict[str, Any]]: ...

    async def get_active_cooldown_hosts(self) -> set[str]: ...
