"""Tests for Ahmia Tor discovery seeder and dynamic soft-to-hard per-host wave cap."""

from __future__ import annotations

import hashlib

from toroloco.config.settings import (
    AppConfig,
    CrawlerSettings,
    CrawlScopeMode,
    ScopeSettings,
    StorageSettings,
    TorSettings,
)
from toroloco.crawler import AhmiaDiscoverer, CrawlerEngine
from toroloco.crawler.ahmia import (
    DEFAULT_AHMIA_ONION_BASE,
    extract_onion_candidates_from_ahmia_html,
)
from toroloco.models import FetchResult
from toroloco.safety import Blocklist
from toroloco.storage import InMemoryCrawlRepository

ONION_OK_1 = "2gzyxa5ihm7nsggfxnu52rck2vv4rvmdlkiu3zzui5du4xyclen53wid.onion"
ONION_OK_2 = "5ekxbftvqg26oir5wle3p27ax3wksbxcecnm6oemju7bjra2pn26s3qd.onion"
ONION_BLOCKED = "qubesosfasa4zl44o4tws22di6kepyzfeqv3tg4e3ztknltfxqrymdad.onion"
ONION_V2_BAD = "expyuzz4wqqyqhjn.onion"

MOCK_AHMIA_HTML = f"""<!doctype html>
<html><body>
  <ol class="searchResults">
    <li>
      <a href="/search/redirect?search_term=privacy&redirect_url=http://{ONION_OK_1}/">Tor</a>
      <cite>{ONION_OK_1}</cite>
    </li>
    <li>
      <a href="/search/redirect?search_term=privacy&redirect_url=http://{ONION_BLOCKED}/">Blocked</a>
      <cite>{ONION_BLOCKED}</cite>
    </li>
    <li>
      <a href="http://{ONION_V2_BAD}/">Old v2</a>
      <cite>{ONION_OK_2}</cite>
    </li>
    <li>
      <a href="{DEFAULT_AHMIA_ONION_BASE}/about/">Ahmia Self Link</a>
    </li>
  </ol>
</body></html>
""".encode()


class _FakeAhmiaFetcher:
    async def fetch(self, url: str, depth: int = 0) -> FetchResult:
        return FetchResult(
            requested_url=url,
            final_url=url,
            status_code=200,
            content_type="text/html; charset=utf-8",
            content_length=len(MOCK_AHMIA_HTML),
            elapsed_ms=250.0,
            ttfb_ms=120.0,
            body=MOCK_AHMIA_HTML,
            tor_node_name="tor-1",
        )

    async def fetch_robots(self, robots_url: str) -> tuple[int | None, str | None]:
        return 404, None


def test_extract_onion_candidates_from_ahmia_html() -> None:
    urls = extract_onion_candidates_from_ahmia_html(MOCK_AHMIA_HTML)
    assert f"http://{ONION_OK_1}/" in urls
    assert f"http://{ONION_OK_2}/" in urls
    assert f"http://{ONION_BLOCKED}/" in urls


async def test_ahmia_discoverer_filters_blocklist_v2_and_enqueues() -> None:
    blocked_md5 = hashlib.md5(ONION_BLOCKED.encode("utf-8"), usedforsecurity=False).hexdigest()
    blocklist = Blocklist(host_md5_hashes={blocked_md5})
    repo = InMemoryCrawlRepository()
    cfg = AppConfig(
        scope=ScopeSettings(mode=CrawlScopeMode.ONION_ONLY),
        tor=TorSettings(verify_on_startup=False),
    )

    discoverer = AhmiaDiscoverer(
        config=cfg,
        repo=repo,
        fetcher=_FakeAhmiaFetcher(),
        blocklist=blocklist,
    )
    result = await discoverer.discover(queries=["privacy"], max_per_query=20, enqueue=True)

    assert result.urls_accepted == 2
    assert result.urls_rejected == 2  # ONION_BLOCKED (MD5) + ONION_V2_BAD (deprecated v2)
    assert result.urls_enqueued == 2
    assert f"http://{ONION_OK_1}/" in result.discovered_urls
    assert f"http://{ONION_OK_2}/" in result.discovered_urls
    assert await repo.pending_count() == 2


class _FakeWaveSiteFetcher:
    """Serves 3 linked pages on one .onion v3 host to verify soft->hard dynamic wave scaling."""

    def __init__(self) -> None:
        self.pages = {
            f"http://{ONION_OK_1}/": (
                f"<html><head><title>Root</title></head><body>"
                f'<a href="http://{ONION_OK_1}/p2">P2</a>'
                f'<a href="http://{ONION_OK_1}/p3">P3</a>'
                f"</body></html>"
            ).encode(),
            f"http://{ONION_OK_1}/p2": (
                b"<html><head><title>Page 2</title></head><body>Two</body></html>"
            ),
            f"http://{ONION_OK_1}/p3": (
                b"<html><head><title>Page 3</title></head><body>Three</body></html>"
            ),
        }

    async def fetch(self, url: str, depth: int = 0) -> FetchResult:
        body = self.pages[url]
        return FetchResult(
            requested_url=url,
            final_url=url,
            status_code=200,
            content_type="text/html",
            content_length=len(body),
            elapsed_ms=20.0,
            ttfb_ms=10.0,
            body=body,
            tor_node_name="tor-1",
        )

    async def fetch_robots(self, robots_url: str) -> tuple[int | None, str | None]:
        return 404, None


async def test_dynamic_wave_cap_expands_from_soft_to_hard_limit() -> None:
    repo = InMemoryCrawlRepository()
    cfg = AppConfig(
        storage=StorageSettings(),
        scope=ScopeSettings(
            mode=CrawlScopeMode.ONION_ONLY,
            max_depth=2,
            max_pages=10,
            max_pages_per_host=1,  # Soft cap starts at 1
            hard_max_pages_per_host=3,  # Dynamically expands 1 -> 2 -> 3
        ),
        crawler=CrawlerSettings(
            max_concurrency=2,
            per_host_delay_seconds=0.0,
            respect_robots_txt=False,
        ),
        tor=TorSettings(verify_on_startup=False),
    )

    engine = CrawlerEngine(config=cfg, repo=repo, fetcher=_FakeWaveSiteFetcher())
    stats = await engine.run(seeds=[f"http://{ONION_OK_1}/"])

    # Without dynamic wave expansion it would have stopped at 1 page; with hard=3 it fetches all 3
    assert stats.pages_fetched == 3
    assert engine._current_host_cap == 3
