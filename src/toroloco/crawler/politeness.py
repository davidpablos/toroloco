"""Per-host politeness, crawl-delay scheduling, circuit breakers, and async robots.txt cache."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import structlog

from toroloco.config.settings import CrawlerSettings

logger = structlog.get_logger(__name__)

RobotsFetcher = Callable[[str], Awaitable[tuple[int | None, str | None]]]


@dataclass(slots=True)
class _RobotsCacheEntry:
    parser: RobotFileParser
    crawl_delay: float | None
    fetched_at: float


class PolitenessManager:
    """Enforces per-host concurrency caps, crawl delays, robots.txt, and circuit breakers."""

    def __init__(self, settings: CrawlerSettings) -> None:
        self.settings = settings
        self._host_semaphores: dict[str, asyncio.Semaphore] = {}
        self._host_next_allowed: dict[str, float] = {}
        self._host_cooldown_until: dict[str, float] = {}
        self._host_consecutive_failures: dict[str, int] = {}
        self._active_hosts: dict[str, int] = {}
        self._robots_cache: dict[str, _RobotsCacheEntry] = {}
        self._robots_locks: dict[str, asyncio.Lock] = {}

    def _get_semaphore(self, host: str) -> asyncio.Semaphore:
        sem = self._host_semaphores.get(host)
        if sem is None:
            sem = asyncio.Semaphore(self.settings.max_per_host_concurrency)
            self._host_semaphores[host] = sem
        return sem

    def is_host_in_cooldown(self, host: str) -> bool:
        until = self._host_cooldown_until.get(host)
        if until is None:
            return False
        if time.monotonic() >= until:
            self._host_cooldown_until.pop(host, None)
            self._host_consecutive_failures[host] = 0
            return False
        return True

    def get_unavailable_hosts(self) -> set[str]:
        """Return hosts currently at per-host concurrency cap or inside failure cooldown."""
        now = time.monotonic()
        unavailable: set[str] = set()
        for host, active in self._active_hosts.items():
            if active >= self.settings.max_per_host_concurrency:
                unavailable.add(host)
        expired: list[str] = []
        for host, until in self._host_cooldown_until.items():
            if now < until:
                unavailable.add(host)
            else:
                expired.append(host)
        for host in expired:
            self._host_cooldown_until.pop(host, None)
            self._host_consecutive_failures[host] = 0
        return unavailable

    def record_success(self, host: str) -> None:
        self._host_consecutive_failures[host] = 0
        self._host_cooldown_until.pop(host, None)

    def record_failure(self, host: str) -> bool:
        """Increment consecutive failure count; returns True if circuit breaker tripped."""
        count = self._host_consecutive_failures.get(host, 0) + 1
        self._host_consecutive_failures[host] = count
        if count >= self.settings.host_failure_threshold:
            self._host_cooldown_until[host] = time.monotonic() + self.settings.host_cooldown_seconds
            logger.warning(
                "host_circuit_breaker_tripped",
                host=host,
                consecutive_failures=count,
                cooldown_seconds=self.settings.host_cooldown_seconds,
            )
            return True
        return False

    @asynccontextmanager
    async def host_slot(self, host: str) -> AsyncIterator[None]:
        """Acquire a per-host concurrency slot and wait out any remaining politeness delay."""
        sem = self._get_semaphore(host)
        await sem.acquire()
        self._active_hosts[host] = self._active_hosts.get(host, 0) + 1
        try:
            now = time.monotonic()
            next_allowed = self._host_next_allowed.get(host, 0.0)
            if next_allowed > now:
                await asyncio.sleep(next_allowed - now)
            yield
        finally:
            delay = self._effective_delay(host)
            self._host_next_allowed[host] = time.monotonic() + delay
            self._active_hosts[host] = max(0, self._active_hosts.get(host, 1) - 1)
            sem.release()

    def _effective_delay(self, host: str) -> float:
        base = self.settings.per_host_delay_seconds
        entry = self._robots_cache.get(host)
        if entry is not None and entry.crawl_delay is not None:
            return max(base, min(entry.crawl_delay, 60.0))
        return base

    async def is_allowed_by_robots(self, url: str, fetch_robots: RobotsFetcher) -> bool:
        """Check robots.txt rules (fetching `/robots.txt` over Tor if not cached)."""
        if not self.settings.respect_robots_txt:
            return True

        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if not host:
            return False

        entry = self._robots_cache.get(host)
        now = time.monotonic()
        if entry is not None and (now - entry.fetched_at) < self.settings.robots_cache_ttl_seconds:
            return entry.parser.can_fetch(self.settings.user_agent, url)

        lock = self._robots_locks.setdefault(host, asyncio.Lock())
        async with lock:
            # Double-check cache after acquiring lock
            entry = self._robots_cache.get(host)
            now = time.monotonic()
            if (
                entry is not None
                and (now - entry.fetched_at) < self.settings.robots_cache_ttl_seconds
            ):
                return entry.parser.can_fetch(self.settings.user_agent, url)

            robots_url = f"{parts.scheme}://{parts.netloc}/robots.txt"
            status_code, body_text = await fetch_robots(robots_url)

            parser = RobotFileParser()
            parser.set_url(robots_url)
            crawl_delay: float | None = None

            if status_code == 200 and body_text is not None:
                parser.parse(body_text.splitlines())
                raw_delay = parser.crawl_delay(self.settings.user_agent)
                if raw_delay is not None:
                    try:
                        crawl_delay = float(raw_delay)
                    except (TypeError, ValueError):
                        crawl_delay = None
            elif status_code in {401, 403}:
                # Per RFC 9309, 401/403 on robots.txt implies full disallow
                parser.parse(["User-agent: *", "Disallow: /"])
            else:
                # 404 / 5xx / unreachable robots.txt -> allow crawling by default
                parser.parse([])

            self._robots_cache[host] = _RobotsCacheEntry(
                parser=parser,
                crawl_delay=crawl_delay,
                fetched_at=time.monotonic(),
            )
            return parser.can_fetch(self.settings.user_agent, url)
