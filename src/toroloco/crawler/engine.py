"""Asynchronous worker-pool crawler engine orchestrating Tor, frontier, safety, and storage."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from urllib.parse import urlsplit

import structlog

from toroloco.config.settings import AppConfig
from toroloco.crawler.fetcher import Fetcher, TorHttpFetcher
from toroloco.crawler.parser import HtmlParser
from toroloco.crawler.politeness import PolitenessManager
from toroloco.models import CrawlStats, FrontierItem, FrontierStatus, LinkType
from toroloco.observability.metrics import CrawlerMetrics
from toroloco.safety.blocklist import Blocklist
from toroloco.safety.url_policy import UrlSafetyPolicy
from toroloco.storage.postgres import PostgresCrawlRepository
from toroloco.storage.repository import CrawlRepository
from toroloco.tor.pool import TorPool

logger = structlog.get_logger(__name__)

ProgressCallback = Callable[[CrawlStats], None]


class CrawlerEngine:
    """Coordinates concurrent Tor workers over a distributed PostgreSQL frontier."""

    def __init__(
        self,
        config: AppConfig,
        repo: CrawlRepository | None = None,
        tor_pool: TorPool | None = None,
        fetcher: Fetcher | None = None,
        blocklist: Blocklist | None = None,
        metrics: CrawlerMetrics | None = None,
    ) -> None:
        self.config = config
        self.blocklist = blocklist or Blocklist.from_file(config.scope.blocklist_path)
        self.policy = UrlSafetyPolicy(config.scope, config.crawler, self.blocklist)
        self.politeness = PolitenessManager(config.crawler)
        self.parser = HtmlParser(
            storage_mode=config.storage.mode,
            max_text_chars=config.storage.max_text_chars,
        )
        self.repo: CrawlRepository = repo or PostgresCrawlRepository(
            dsn=config.storage.database_url,
            storage_mode=config.storage.mode,
            pool_min_size=config.storage.pool_min_size,
            pool_max_size=config.storage.pool_max_size,
            stale_lease_seconds=config.storage.stale_lease_seconds,
            simhash_cache_limit=config.storage.simhash_cache_limit,
        )
        self._owns_repo = repo is None
        self.tor_pool = tor_pool or TorPool(config.tor, config.crawler)
        self._owns_tor_pool = tor_pool is None and fetcher is None
        self.fetcher: Fetcher = fetcher or TorHttpFetcher(
            self.tor_pool, self.policy, config.crawler
        )
        self.metrics = metrics or CrawlerMetrics()

        self._stop_event = asyncio.Event()
        self._pages_claimed = 0
        self._claim_lock = asyncio.Lock()
        self._wave_lock = asyncio.Lock()
        self._active_workers = 0
        self._current_host_cap = config.scope.max_pages_per_host
        self._wave_generation = 0

    def request_stop(self) -> None:
        """Signal all workers to stop claiming new URLs and drain in-flight tasks cleanly."""
        self._stop_event.set()

    async def seed_urls(self, seeds: list[str]) -> tuple[int, int]:
        """Validate and enqueue seed URLs at depth 0. Returns `(accepted, rejected)`."""
        to_enqueue: list[tuple[str, str, str, int, int, str | None]] = []
        rejected = 0
        for raw in seeds:
            cleaned = raw.strip()
            if not cleaned or cleaned.startswith("#"):
                continue
            allowed, canonical, reason = self.policy.check_url(cleaned, depth=0)
            if not allowed or canonical is None:
                rejected += 1
                logger.warning("seed_rejected", url=cleaned, reason=reason)
                continue
            host = (urlsplit(canonical).hostname or "").lower()
            to_enqueue.append((cleaned, canonical, host, 0, 20, None))

        inserted = await self.repo.enqueue_many(to_enqueue)
        return inserted, rejected

    async def run(
        self,
        seeds: list[str] | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> CrawlStats:
        """Execute a full or resumed crawl run until completion, page cap, or graceful stop."""
        run_id = uuid.uuid4().hex[:12]
        stats = CrawlStats(run_id=run_id)
        self._stop_event.clear()
        self._pages_claimed = 0
        self._active_workers = 0
        self._current_host_cap = self.config.scope.max_pages_per_host
        self._wave_generation = 0

        await self.repo.initialize()
        if self._owns_tor_pool:
            await self.tor_pool.start()

        if self.config.observability.metrics_port > 0:
            self.metrics.start_server(self.config.observability.metrics_port)

        await self.repo.start_run(
            run_id=run_id,
            scope_mode=self.config.scope.mode.value,
            storage_mode=self.config.storage.mode.value,
        )

        try:
            if seeds:
                accepted, rejected = await self.seed_urls(seeds)
                logger.info("seeds_loaded", run_id=run_id, accepted=accepted, rejected=rejected)

            stats.queue_pending = await self.repo.pending_count()
            self.metrics.frontier_pending.set(stats.queue_pending)

            worker_count = self.config.crawler.max_concurrency
            workers = [
                asyncio.create_task(
                    self._worker_loop(worker_id=i, stats=stats, on_progress=on_progress),
                    name=f"toroloco-worker-{i}",
                )
                for i in range(worker_count)
            ]
            await asyncio.gather(*workers)

            final_status = "stopped" if self._stop_event.is_set() else "completed"
            await self.repo.finish_run(
                run_id=run_id,
                pages_fetched=stats.pages_fetched,
                pages_failed=stats.pages_failed,
                status=final_status,
            )
            logger.info(
                "crawl_finished",
                run_id=run_id,
                status=final_status,
                pages_fetched=stats.pages_fetched,
                pages_failed=stats.pages_failed,
                pages_skipped=stats.pages_skipped_policy,
                links_discovered=stats.links_discovered,
            )
            return stats
        finally:
            if self._owns_tor_pool:
                await self.tor_pool.close()
            if self._owns_repo:
                await self.repo.close()

    async def _claim_work(self) -> FrontierItem | None:
        async with self._claim_lock:
            if self._stop_event.is_set():
                return None
            if self._pages_claimed >= self.config.scope.max_pages:
                return None
            unavailable = self.politeness.get_unavailable_hosts()
            db_cooldown = await self.repo.get_active_cooldown_hosts()
            item = await self.repo.claim_next(
                unavailable | db_cooldown,
                max_pages_per_host=self._current_host_cap,
            )
            if item is not None:
                self._pages_claimed += 1
            return item

    async def _try_expand_wave_cap(
        self, expected_generation: int, pending: int, stats: CrawlStats
    ) -> bool:
        """Dynamically double per-host soft cap up to hard_max_pages_per_host when wave stalls."""
        hard_cap = self.config.scope.hard_max_pages_per_host
        async with self._wave_lock:
            if self._wave_generation != expected_generation:
                return True
            if self._current_host_cap <= 0 or hard_cap <= self._current_host_cap:
                return False
            old_cap = self._current_host_cap
            new_cap = min(hard_cap, old_cap * 2)
            self._current_host_cap = new_cap
            self._wave_generation += 1
            stats.last_status = f"WAVE CAP {old_cap} -> {new_cap} ({pending} pending)"
            logger.info(
                "crawl_wave_cap_expanded",
                old_cap=old_cap,
                new_cap=new_cap,
                hard_cap=hard_cap,
                pending=pending,
            )
            return True

    async def _worker_loop(
        self,
        worker_id: int,
        stats: CrawlStats,
        on_progress: ProgressCallback | None,
    ) -> None:
        idle_cycles = 0
        seen_wave = self._wave_generation
        # Wait at least per_host_delay + 1s before concluding all pending hosts are capped/cooled
        max_idle_cycles = max(10, int((self.config.crawler.per_host_delay_seconds + 1.0) / 0.15))
        while not self._stop_event.is_set():
            if self._pages_claimed >= self.config.scope.max_pages:
                break

            item = await self._claim_work()
            if item is None:
                pending = await self.repo.pending_count()
                stats.queue_pending = pending
                self.metrics.frontier_pending.set(pending)
                if pending == 0 and self._active_workers == 0:
                    break
                if self._wave_generation != seen_wave:
                    seen_wave = self._wave_generation
                    idle_cycles = 0
                    continue
                # Wait briefly for other workers to finish or host slots/cooldowns to free up
                idle_cycles += 1
                if self._active_workers == 0 and idle_cycles > max_idle_cycles:
                    if pending > 0 and await self._try_expand_wave_cap(seen_wave, pending, stats):
                        seen_wave = self._wave_generation
                        idle_cycles = 0
                        if on_progress is not None:
                            on_progress(stats)
                        continue
                    if pending > 0 and worker_id == 0:
                        stats.last_status = (
                            f"STOPPED ({pending} pending capped/cooled, "
                            f"host_cap={self._current_host_cap})"
                        )
                        logger.info(
                            "crawl_stopped_remaining_hosts_capped_or_cooled",
                            pending=pending,
                            host_cap=self._current_host_cap,
                        )
                    break
                await asyncio.sleep(0.15)
                continue

            idle_cycles = 0
            self._active_workers += 1
            stats.active_workers = self._active_workers
            self.metrics.active_workers.set(self._active_workers)
            try:
                await self._process_item(worker_id, item, stats)
            except Exception as exc:
                logger.exception(
                    "worker_unhandled_error", worker=worker_id, url=item.url, error=str(exc)
                )
                await self.repo.mark_frontier_status(item.id, FrontierStatus.FAILED, str(exc))
                stats.pages_failed += 1
            finally:
                self._active_workers -= 1
                stats.active_workers = self._active_workers
                self.metrics.active_workers.set(self._active_workers)
                stats.queue_pending = await self.repo.pending_count()
                self.metrics.frontier_pending.set(stats.queue_pending)
                if isinstance(self.fetcher, TorHttpFetcher):
                    delta = self.fetcher.circuits_rotated - stats.circuits_rotated
                    if delta > 0:
                        self.metrics.circuits_rotated.inc(delta)
                    stats.circuits_rotated = self.fetcher.circuits_rotated
                if on_progress is not None:
                    on_progress(stats)

    async def _process_item(
        self,
        worker_id: int,
        item: FrontierItem,
        stats: CrawlStats,
    ) -> None:
        # Re-check policy (handles config changes across resumed runs)
        allowed, _, reason = self.policy.check_url(item.canonical_url, depth=item.depth)
        if not allowed:
            await self.repo.mark_frontier_status(item.id, FrontierStatus.SKIPPED, reason)
            stats.pages_skipped_policy += 1
            self.metrics.pages_skipped.labels(reason=reason or "policy").inc()
            return

        # Respect robots.txt over Tor
        robots_ok = await self.politeness.is_allowed_by_robots(
            item.canonical_url, self.fetcher.fetch_robots
        )
        if not robots_ok:
            await self.repo.mark_frontier_status(
                item.id, FrontierStatus.SKIPPED, "disallowed_by_robots_txt"
            )
            stats.pages_skipped_policy += 1
            self.metrics.pages_skipped.labels(reason="robots_txt").inc()
            logger.info("skipped_by_robots", worker=worker_id, url=item.canonical_url)
            return

        # Acquire per-host concurrency slot & politeness delay
        async with self.politeness.host_slot(item.host):
            fetch = await self.fetcher.fetch(item.canonical_url, depth=item.depth)

        stats.last_url = item.canonical_url
        self.metrics.fetch_duration.observe(max(0.0, fetch.elapsed_ms / 1000.0))

        # Policy abort (disallowed MIME, oversized response, blocked redirect)
        if fetch.aborted_reason is not None:
            await self.repo.mark_frontier_status(
                item.id, FrontierStatus.SKIPPED, fetch.aborted_reason
            )
            stats.pages_skipped_policy += 1
            stats.last_status = f"SKIP ({fetch.aborted_reason})"
            self.metrics.pages_skipped.labels(reason=fetch.aborted_reason.split(":")[0]).inc()
            logger.info(
                "fetch_aborted_policy",
                worker=worker_id,
                url=item.canonical_url,
                reason=fetch.aborted_reason,
            )
            return

        # Network or timeout error
        if fetch.error is not None or fetch.status_code is None:
            self.politeness.record_failure(item.host)
            await self.repo.record_host_outcome(
                host=item.host,
                success=False,
                elapsed_ms=fetch.elapsed_ms,
                status_code=fetch.status_code,
                failure_threshold=self.config.crawler.host_failure_threshold,
                cooldown_seconds=self.config.crawler.host_cooldown_seconds,
            )
            await self.repo.mark_frontier_status(
                item.id, FrontierStatus.FAILED, fetch.error or "unknown_error"
            )
            stats.pages_failed += 1
            stats.last_status = f"ERR ({fetch.error})"
            self.metrics.pages_failed.labels(reason=(fetch.error or "error").split(":")[0]).inc()
            logger.warning(
                "fetch_failed",
                worker=worker_id,
                url=item.canonical_url,
                error=fetch.error,
                tor_node=fetch.tor_node_name,
            )
            return

        # Successful HTTP response
        self.politeness.record_success(item.host)
        await self.repo.record_host_outcome(
            host=item.host,
            success=fetch.status_code < 500,
            elapsed_ms=fetch.elapsed_ms,
            status_code=fetch.status_code,
            failure_threshold=self.config.crawler.host_failure_threshold,
            cooldown_seconds=self.config.crawler.host_cooldown_seconds,
        )

        page = self.parser.parse(fetch)

        # Defense-in-depth: check post-fetch title/text against keyword blocklist before persisting
        blocked_text, block_reason = self.blocklist.is_text_blocked(
            f"{page.title or ''} {page.meta_description or ''} {page.text_content or ''}"
        )
        if blocked_text:
            await self.repo.mark_frontier_status(item.id, FrontierStatus.SKIPPED, block_reason)
            stats.pages_skipped_policy += 1
            stats.last_status = f"BLOCKED ({block_reason})"
            self.metrics.pages_skipped.labels(reason="content_blocklist").inc()
            logger.warning(
                "content_blocked_post_fetch",
                worker=worker_id,
                url=item.canonical_url,
                reason=block_reason,
            )
            return

        # Near-duplicate detection via 64-bit SimHash
        page.is_near_duplicate = self.repo.is_near_duplicate(
            page.simhash, threshold=self.config.crawler.simhash_near_dup_threshold
        )
        if page.is_near_duplicate:
            stats.pages_skipped_duplicate += 1

        await self.repo.save_page(stats.run_id, page)
        await self.repo.mark_frontier_status(item.id, FrontierStatus.DONE)

        stats.pages_fetched += 1
        stats.bytes_downloaded += fetch.content_length
        stats.last_status = f"{fetch.status_code} ({round(fetch.elapsed_ms)}ms)"
        self.metrics.pages_fetched.labels(status_class=f"{fetch.status_code // 100}xx").inc()
        self.metrics.bytes_downloaded.inc(fetch.content_length)

        # Enqueue discovered outbound links (and Onion-Location header if present)
        next_depth = item.depth + 1
        if next_depth <= self.config.scope.max_depth:
            candidates: list[tuple[str, str, str, int, int, str | None]] = []
            for link in page.links:
                ok, canonical_link, _ = self.policy.check_url(link.canonical_url, depth=next_depth)
                if ok and canonical_link is not None:
                    target_host = (urlsplit(canonical_link).hostname or "").lower()
                    priority = 0
                    if self.config.scope.prioritize_external_links:
                        if link.link_type == LinkType.EXTERNAL_ONION:
                            priority = 10
                        elif link.link_type == LinkType.EXTERNAL_CLEARNET:
                            priority = 5
                    candidates.append(
                        (
                            link.canonical_url,
                            canonical_link,
                            target_host,
                            next_depth,
                            priority,
                            page.canonical_url,
                        )
                    )

            if page.onion_location:
                ok, canonical_onion, _ = self.policy.check_url(
                    page.onion_location, depth=next_depth
                )
                if ok and canonical_onion is not None:
                    onion_host = (urlsplit(canonical_onion).hostname or "").lower()
                    candidates.append(
                        (
                            page.onion_location,
                            canonical_onion,
                            onion_host,
                            next_depth,
                            15,  # prioritize discovered Onion-Location mirrors
                            page.canonical_url,
                        )
                    )

            newly_added = await self.repo.enqueue_many(candidates)
            if newly_added > 0:
                stats.links_discovered += newly_added
                self.metrics.links_discovered.inc(newly_added)

        logger.info(
            "page_crawled",
            worker=worker_id,
            url=page.canonical_url,
            status=page.status_code,
            elapsed_ms=page.elapsed_ms,
            links=len(page.links),
            near_dup=page.is_near_duplicate,
            tor_node=page.tor_node_name,
        )
