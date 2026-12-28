"""Tests for HTML parsing, SQLite WAL frontier, crash recovery, SimHash dedup, and exporters."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path

from toroloco.config.settings import StorageMode
from toroloco.crawler.parser import HtmlParser
from toroloco.models import FetchResult, FrontierStatus, LinkType
from toroloco.storage import (
    CrawlDatabase,
    export_host_graph_dot,
    export_host_graph_graphml,
    export_pages_csv,
    export_pages_jsonl,
)

ONION_A = "2gzyxa5ihm7nsggfxnu52rck2vv4rvmdlkiu3zzui5du4xyclen53wid.onion"
ONION_B = "duckduckgogg42xjoc72x3sjasowoarfbgcmvfimaftt6twagswzczad.onion"

SAMPLE_HTML = f"""<!doctype html>
<html lang="en">
<head>
  <title>  Tor Research Portal  </title>
  <meta name="description" content="Directory of public onion services">
  <meta http-equiv="onion-location" content="http://{ONION_B}/mirror">
  <style>body {{ color: red; }}</style>
</head>
<body>
  <h1>Welcome to Onion Research</h1>
  <h2>Network Security</h2>
  <script>console.log("should be stripped");</script>
  <p>This portal documents public hidden service uptime and cryptography.</p>
  <a href="/about?utm_source=test#top" rel="noopener">About Us</a>
  <a href="http://{ONION_B}/search">DuckDuckGo Onion</a>
  <a href="https://example.org/docs">Clearnet Reference</a>
  <a href="javascript:void(0)">Ignored JS link</a>
</body>
</html>
""".encode()


def test_html_parser_metadata_only_and_text_modes() -> None:
    fetch = FetchResult(
        requested_url=f"http://{ONION_A}/",
        final_url=f"http://{ONION_A}/",
        status_code=200,
        content_type="text/html; charset=utf-8",
        content_length=len(SAMPLE_HTML),
        elapsed_ms=420.5,
        ttfb_ms=310.2,
        headers={"Server": "nginx", "X-Powered-By": "Python"},
        body=SAMPLE_HTML,
        tor_node_name="tor-1",
    )

    meta_page = HtmlParser(storage_mode=StorageMode.METADATA_ONLY).parse(fetch)
    assert meta_page.title == "Tor Research Portal"
    assert meta_page.meta_description == "Directory of public onion services"
    assert meta_page.language == "en"
    assert meta_page.headings == ["Welcome to Onion Research", "Network Security"]
    assert meta_page.text_content is None  # Strictly omitted in metadata_only mode
    assert meta_page.content_sha256 is not None
    assert meta_page.simhash is not None and meta_page.simhash != 0
    assert meta_page.server_header == "nginx"
    assert meta_page.onion_location == f"http://{ONION_B}/mirror"
    assert len(meta_page.links) == 3

    link_types = {link.target_host: link.link_type for link in meta_page.links}
    assert link_types[ONION_A] == LinkType.INTERNAL
    assert link_types[ONION_B] == LinkType.EXTERNAL_ONION
    assert link_types["example.org"] == LinkType.EXTERNAL_CLEARNET

    full_page = HtmlParser(storage_mode=StorageMode.TEXT_AND_METADATA).parse(fetch)
    assert full_page.text_content is not None
    assert "should be stripped" not in full_page.text_content
    assert "public hidden service uptime" in full_page.text_content


async def test_database_frontier_fairness_crash_recovery_and_exporters(tmp_path: Path) -> None:
    db_path = tmp_path / "toroloco.db"
    db = CrawlDatabase(db_path, storage_mode=StorageMode.METADATA_ONLY)
    await db.initialize()
    await db.start_run("run-1", "onion_only", "metadata_only")

    # Enqueue duplicates + two different hosts
    inserted = await db.enqueue_many(
        [
            (f"http://{ONION_A}/1", f"http://{ONION_A}/1", ONION_A, 0, 0, None),
            (f"http://{ONION_A}/1", f"http://{ONION_A}/1", ONION_A, 0, 0, None),  # duplicate
            (f"http://{ONION_A}/2", f"http://{ONION_A}/2", ONION_A, 0, 0, None),
            (f"http://{ONION_B}/1", f"http://{ONION_B}/1", ONION_B, 0, 0, None),
        ]
    )
    assert inserted == 3

    # Domain-fair claiming: claim ONION_A, then next claim should prefer ONION_B
    first = await db.claim_next(set())
    assert first is not None
    assert first.host == ONION_A

    second = await db.claim_next(set())
    assert second is not None
    assert second.host == ONION_B

    # Simulate abrupt crash while `first` and `second` are IN_PROGRESS
    await db.close()

    # Re-open DB: crash recovery should reset both items to PENDING
    db2 = CrawlDatabase(db_path, storage_mode=StorageMode.METADATA_ONLY)
    await db2.initialize()
    assert await db2.pending_count() == 3

    claimed = await db2.claim_next({ONION_A})  # ONION_A busy/cooled -> must pick ONION_B
    assert claimed is not None
    assert claimed.host == ONION_B

    # Save parsed page and test near-duplicate detection
    fetch = FetchResult(
        requested_url=f"http://{ONION_A}/",
        final_url=f"http://{ONION_A}/",
        status_code=200,
        content_type="text/html",
        content_length=len(SAMPLE_HTML),
        elapsed_ms=250.0,
        ttfb_ms=100.0,
        body=SAMPLE_HTML,
        tor_node_name="tor-1",
    )
    page = HtmlParser(StorageMode.METADATA_ONLY).parse(fetch)
    await db2.save_page("run-1", page)
    await db2.mark_frontier_status(claimed.id, FrontierStatus.DONE)
    await db2.record_host_outcome(
        ONION_A, True, 250.0, 200, failure_threshold=3, cooldown_seconds=60.0
    )

    assert db2.is_near_duplicate(page.simhash, threshold=3) is True

    summary = await db2.get_summary_stats()
    assert summary["pages_total"] == 1
    assert summary["links_total"] == 3

    # Verify all four exporters
    jsonl_out = tmp_path / "pages.jsonl"
    csv_out = tmp_path / "pages.csv"
    graphml_out = tmp_path / "graph.graphml"
    dot_out = tmp_path / "graph.dot"

    assert await export_pages_jsonl(db2, jsonl_out) == 1
    row = json.loads(jsonl_out.read_text(encoding="utf-8").strip())
    assert row["title"] == "Tor Research Portal"

    assert await export_pages_csv(db2, csv_out) == 1
    assert ONION_A in csv_out.read_text(encoding="utf-8")

    nodes, edges = await export_host_graph_graphml(db2, graphml_out)
    assert nodes == 3 and edges == 3
    ET.fromstring(graphml_out.read_text(encoding="utf-8"))  # noqa: S314

    dot_nodes, dot_edges = await export_host_graph_dot(db2, dot_out)
    assert dot_nodes == 3 and dot_edges == 3
    assert "digraph toroloco" in dot_out.read_text(encoding="utf-8")

    await db2.close()
