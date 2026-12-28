"""End-to-end integration tests for TorHttpFetcher and CrawlerEngine against a local HTTP server."""

from __future__ import annotations

from pathlib import Path

import aiohttp
from aiohttp import web

from toroloco.config.settings import (
    AppConfig,
    CrawlerSettings,
    CrawlScopeMode,
    ScopeSettings,
    StorageMode,
    StorageSettings,
    TorNodeConfig,
    TorSettings,
)
from toroloco.crawler import CrawlerEngine, TorHttpFetcher
from toroloco.safety import Blocklist, UrlSafetyPolicy
from toroloco.storage import CrawlDatabase
from toroloco.tor import TorPool


async def _start_test_site() -> tuple[web.AppRunner, str]:
    """Spin up an in-process HTTP site covering robots, redirects, binary, and huge bodies."""
    app = web.Application()

    async def robots(_: web.Request) -> web.Response:
        return web.Response(text="User-agent: *\nDisallow: /secret\n", content_type="text/plain")

    async def index(_: web.Request) -> web.Response:
        html = """
        <html lang="en"><head><title>Home Page</title></head><body>
          <h1>Root Portal</h1>
          <p>Primary research page documenting onion routing protocols and network topology.</p>
          <a href="/page2">Page 2</a>
          <a href="/secret">Disallowed Secret</a>
          <a href="/binary.png">Binary Image</a>
          <a href="/huge">Huge Stream</a>
          <a href="/blocked-content">Blocked Content</a>
          <a href="/redirect-ok">Safe Redirect</a>
          <a href="/redirect-ssrf">SSRF Redirect</a>
        </body></html>
        """
        return web.Response(text=html, content_type="text/html")

    async def page2(_: web.Request) -> web.Response:
        html = """
        <html lang="en"><head><title>Second Page</title></head><body>
          <h1>Depth 1 Page</h1>
          <p>Distinct architectural analysis of Tor circuits, consensus relays, and guards.</p>
          <a href="/depth2">Depth 2</a>
        </body></html>
        """
        return web.Response(text=html, content_type="text/html")

    async def depth2(_: web.Request) -> web.Response:
        html = """
        <html lang="en"><head><title>Depth Two</title></head><body>
          <p>Leaf document beyond which max_depth should stop traversing.</p>
          <a href="/depth3">Depth 3 (should not crawl)</a>
        </body></html>
        """
        return web.Response(text=html, content_type="text/html")

    async def depth3(_: web.Request) -> web.Response:
        return web.Response(text="<html><body>Depth 3</body></html>", content_type="text/html")

    async def secret(_: web.Request) -> web.Response:
        return web.Response(
            text="<html><body>Should be blocked by robots</body></html>", content_type="text/html"
        )

    async def binary(_: web.Request) -> web.Response:
        return web.Response(body=b"\x89PNG\r\n\x1a\n" + b"0" * 512, content_type="image/png")

    async def huge(_: web.Request) -> web.Response:
        return web.Response(text="A" * 50_000, content_type="text/html")

    async def blocked_content(_: web.Request) -> web.Response:
        body = (
            "<html><head><title>Contains forbidden_payload</title></head><body>nope</body></html>"
        )
        return web.Response(text=body, content_type="text/html")

    async def redirect_ok(_: web.Request) -> web.Response:
        raise web.HTTPFound(location="/page2")

    async def redirect_ssrf(_: web.Request) -> web.Response:
        raise web.HTTPFound(location="http://169.254.169.254/latest/meta-data/")

    app.router.add_get("/robots.txt", robots)
    app.router.add_get("/", index)
    app.router.add_get("/page2", page2)
    app.router.add_get("/depth2", depth2)
    app.router.add_get("/depth3", depth3)
    app.router.add_get("/secret", secret)
    app.router.add_get("/binary.png", binary)
    app.router.add_get("/huge", huge)
    app.router.add_get("/blocked-content", blocked_content)
    app.router.add_get("/redirect-ok", redirect_ok)
    app.router.add_get("/redirect-ssrf", redirect_ssrf)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    sockets = site._server.sockets  # type: ignore[union-attr]
    port = int(sockets[0].getsockname()[1])
    return runner, f"http://127.0.0.1:{port}"


async def test_end_to_end_crawl_with_safety_guardrails(tmp_path: Path) -> None:
    runner, base_url = await _start_test_site()
    session = aiohttp.ClientSession()

    try:
        db_path = tmp_path / "crawl.db"
        cfg = AppConfig(
            storage=StorageSettings(db_path=db_path, mode=StorageMode.METADATA_ONLY),
            scope=ScopeSettings(
                mode=CrawlScopeMode.BOTH,
                max_depth=2,
                max_pages=50,
                allow_private_hosts=True,  # Allowed ONLY for local loopback test server
            ),
            crawler=CrawlerSettings(
                max_concurrency=3,
                max_per_host_concurrency=2,
                per_host_delay_seconds=0.0,
                max_response_bytes=4096,  # Triggers abort on /huge (50 KB)
                max_retries=0,
                respect_robots_txt=True,
            ),
            tor=TorSettings(
                nodes=[TorNodeConfig(name="mock-tor")],
                verify_on_startup=False,
                rotate_every_n_requests=0,
            ),
        )

        # Attach local loopback session directly to TorPool node to test TorHttpFetcher verbatim
        tor_pool = TorPool(cfg.tor, cfg.crawler)
        tor_pool.nodes[0].session = session

        blocklist = Blocklist(keywords={"forbidden_payload"})
        # Use a dedicated policy for TorHttpFetcher that still blocks 169.254.169.254 via blocklist
        blocklist.hosts.add("169.254.169.254")
        policy = UrlSafetyPolicy(cfg.scope, cfg.crawler, blocklist)
        fetcher = TorHttpFetcher(tor_pool, policy, cfg.crawler)

        engine = CrawlerEngine(
            config=cfg,
            tor_pool=tor_pool,
            fetcher=fetcher,
            blocklist=blocklist,
        )
        stats = await engine.run(seeds=[f"{base_url}/"])

        # Inspect database results
        db = CrawlDatabase(db_path)
        await db.initialize()
        pages = await db.fetch_all_pages()
        summary = await db.get_summary_stats()
        await db.close()

        crawled_urls = {p["canonical_url"] for p in pages}
        assert f"{base_url}/" in crawled_urls
        assert f"{base_url}/page2" in crawled_urls
        assert f"{base_url}/depth2" in crawled_urls
        # Depth 3 must not be crawled (max_depth = 2)
        assert f"{base_url}/depth3" not in crawled_urls
        # Robots.txt disallowed
        assert f"{base_url}/secret" not in crawled_urls
        # Binary image aborted before download
        assert f"{base_url}/binary.png" not in crawled_urls
        # Oversized body aborted mid-stream
        assert f"{base_url}/huge" not in crawled_urls
        # Post-fetch keyword blocklist dropped page before persisting
        assert f"{base_url}/blocked-content" not in crawled_urls
        # SSRF redirect blocked before touching target
        assert "http://169.254.169.254/latest/meta-data/" not in crawled_urls
        # Metadata-only mode never stores body text
        assert all(p["text_content"] is None for p in pages)
        assert stats.pages_skipped_policy >= 4
        assert summary["links_total"] >= 5
    finally:
        await session.close()
        await runner.cleanup()
