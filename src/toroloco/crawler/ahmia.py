"""Tor-routed Ahmia .onion v3 discovery seeder (strictly via TorPool + UrlSafetyPolicy)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, quote_plus, urlsplit

import structlog
from bs4 import BeautifulSoup, Tag

from toroloco.config.settings import AppConfig
from toroloco.crawler.fetcher import Fetcher, TorHttpFetcher
from toroloco.safety.blocklist import Blocklist
from toroloco.safety.url_policy import UrlSafetyPolicy, canonicalize_url
from toroloco.storage.postgres import PostgresCrawlRepository
from toroloco.storage.repository import CrawlRepository
from toroloco.tor.pool import TorPool

logger = structlog.get_logger(__name__)

DEFAULT_AHMIA_ONION_BASE = "http://juhanurmihxlp77nkq76byazcldy2hlmovfu2epvl5ankdibsot4csyd.onion"
_ONION_V3_URL_RE = re.compile(
    r"https?://(?:[a-z0-9-]+\.)*[a-z2-7]{56}\.onion(?:/[^\s\"'<>]*)?", re.I
)
_BARE_ONION_V3_RE = re.compile(r"\b(?:[a-z0-9-]+\.)*[a-z2-7]{56}\.onion\b", re.I)


@dataclass(slots=True)
class DiscoveryResult:
    """Summary of an Ahmia Tor discovery batch."""

    queries: list[str]
    urls_found: int
    urls_accepted: int
    urls_rejected: int
    urls_enqueued: int
    discovered_urls: list[str]


def extract_onion_candidates_from_ahmia_html(html: bytes | str) -> list[str]:
    """Extract candidate v3 .onion URLs from Ahmia HTML search results."""
    raw_text = html.decode("utf-8", errors="replace") if isinstance(html, bytes) else html
    soup = BeautifulSoup(raw_text, "lxml")

    seen: set[str] = set()
    ordered: list[str] = []

    def _add(raw_url: str) -> None:
        canonical = canonicalize_url(raw_url)
        if canonical is None or canonical in seen:
            return
        seen.add(canonical)
        ordered.append(canonical)

    # 1. Inspect anchor hrefs (including Ahmia's /search/redirect?...&redirect_url=http://...onion)
    for anchor in soup.find_all("a", href=True):
        if not isinstance(anchor, Tag):
            continue
        href = anchor.get("href")
        if not isinstance(href, str):
            continue
        parsed = urlsplit(href)
        qs = parse_qs(parsed.query)
        if "redirect_url" in qs:
            for target in qs["redirect_url"]:
                _add(target)
        elif ".onion" in href.lower():
            _add(href)

    # 2. Inspect <cite> tags where Ahmia prints canonical .onion hostnames
    for cite in soup.find_all("cite"):
        text = cite.get_text(" ").strip()
        for match in _ONION_V3_URL_RE.findall(text):
            _add(match)
        for bare in _BARE_ONION_V3_RE.findall(text):
            _add(f"http://{bare}/")

    return ordered


class AhmiaDiscoverer:
    """Queries Ahmia's official .onion over Tor and enqueues validated v3 .onion seeds."""

    def __init__(
        self,
        config: AppConfig,
        repo: CrawlRepository | None = None,
        tor_pool: TorPool | None = None,
        fetcher: Fetcher | None = None,
        blocklist: Blocklist | None = None,
        ahmia_base_url: str = DEFAULT_AHMIA_ONION_BASE,
    ) -> None:
        self.config = config
        self.ahmia_base_url = ahmia_base_url.rstrip("/")
        self.blocklist = blocklist or Blocklist.from_file(config.scope.blocklist_path)
        self.policy = UrlSafetyPolicy(config.scope, config.crawler, self.blocklist)
        self.repo: CrawlRepository = repo or PostgresCrawlRepository(
            dsn=config.storage.database_url,
            storage_mode=config.storage.mode,
            pool_min_size=1,
            pool_max_size=min(8, config.storage.pool_max_size),
            stale_lease_seconds=config.storage.stale_lease_seconds,
        )
        self._owns_repo = repo is None
        self.tor_pool = tor_pool or TorPool(config.tor, config.crawler)
        self._owns_tor_pool = tor_pool is None and fetcher is None
        self.fetcher: Fetcher = fetcher or TorHttpFetcher(
            self.tor_pool, self.policy, config.crawler
        )

    async def discover(
        self,
        queries: list[str],
        max_per_query: int = 50,
        enqueue: bool = True,
    ) -> DiscoveryResult:
        """Run one or more search queries against Ahmia over Tor and enqueue valid v3 seeds."""
        clean_queries = [q.strip() for q in queries if q.strip()]
        if enqueue:
            await self.repo.initialize()
        if self._owns_tor_pool:
            await self.tor_pool.start()

        all_candidates: list[str] = []
        seen_all: set[str] = set()
        ahmia_host = (urlsplit(self.ahmia_base_url).hostname or "").lower()

        try:
            for query in clean_queries:
                search_url = f"{self.ahmia_base_url}/search/?q={quote_plus(query)}"
                logger.info("ahmia_query_started", query=query, url=search_url)
                result = await self.fetcher.fetch(search_url, depth=0)
                if not result.ok or not result.body:
                    logger.warning(
                        "ahmia_query_failed",
                        query=query,
                        error=result.error or result.aborted_reason,
                        status=result.status_code,
                    )
                    continue

                extracted = extract_onion_candidates_from_ahmia_html(result.body)
                added_for_query = 0
                for url in extracted:
                    host = (urlsplit(url).hostname or "").lower()
                    if host == ahmia_host or url in seen_all:
                        continue
                    seen_all.add(url)
                    all_candidates.append(url)
                    added_for_query += 1
                    if added_for_query >= max_per_query:
                        break
                logger.info(
                    "ahmia_query_completed",
                    query=query,
                    candidates=added_for_query,
                    elapsed_ms=round(result.elapsed_ms, 1),
                )

            accepted_items: list[tuple[str, str, str, int, int, str | None]] = []
            accepted_urls: list[str] = []
            rejected = 0

            for url in all_candidates:
                allowed, canonical, reason = self.policy.check_url(url, depth=0)
                if not allowed or canonical is None:
                    rejected += 1
                    logger.debug("ahmia_candidate_rejected", url=url, reason=reason)
                    continue
                host = (urlsplit(canonical).hostname or "").lower()
                accepted_urls.append(canonical)
                accepted_items.append((canonical, canonical, host, 0, 15, self.ahmia_base_url))

            enqueued = 0
            if enqueue and accepted_items:
                enqueued = await self.repo.enqueue_many(accepted_items)

            return DiscoveryResult(
                queries=clean_queries,
                urls_found=len(all_candidates),
                urls_accepted=len(accepted_urls),
                urls_rejected=rejected,
                urls_enqueued=enqueued,
                discovered_urls=accepted_urls,
            )
        finally:
            if self._owns_tor_pool:
                await self.tor_pool.close()
            if enqueue and self._owns_repo:
                await self.repo.close()
