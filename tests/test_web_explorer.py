"""Tests for the read-only FastAPI REST API, offline Web UI, CSP headers, and Grafana JSON."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from toroloco.config.settings import StorageMode
from toroloco.models import ExtractedLink, FrontierStatus, LinkType, ParsedPage
from toroloco.storage import InMemoryCrawlRepository
from toroloco.web import create_app

ONION_A = "2gzyxa5ihm7nsggfxnu52rck2vv4rvmdlkiu3zzui5du4xyclen53wid.onion"
ONION_B = "duckduckgogg42xjoc72x3sjasowoarfbgcmvfimaftt6twagswzczad.onion"


async def _seed_repo() -> InMemoryCrawlRepository:
    repo = InMemoryCrawlRepository(storage_mode=StorageMode.TEXT_AND_METADATA)
    await repo.initialize()
    await repo.start_run("run-web-1", "onion_only", "text_and_metadata")
    await repo.enqueue_many(
        [
            (f"http://{ONION_A}/", f"http://{ONION_A}/", ONION_A, 0, 10, None),
            (f"http://{ONION_B}/", f"http://{ONION_B}/", ONION_B, 1, 0, f"http://{ONION_A}/"),
        ]
    )

    page_a = ParsedPage(
        url=f"http://{ONION_A}/",
        canonical_url=f"http://{ONION_A}/",
        host=ONION_A,
        status_code=200,
        content_type="text/html",
        content_length=1024,
        elapsed_ms=320.0,
        ttfb_ms=140.0,
        tor_node_name="tor-1",
        title="Tor Project Onion Portal",
        meta_description="Official privacy and anonymity network documentation",
        language="en",
        headings=["Privacy", "Onion Services"],
        text_content="Tor onion services enable private anonymous publishing.",
        content_sha256="sha-mirror-shared",
        simhash=123456789,
        server_header="nginx",
        links=[
            ExtractedLink(
                url=f"http://{ONION_B}/",
                canonical_url=f"http://{ONION_B}/",
                target_host=ONION_B,
                anchor_text="Search Onion",
                rel="noopener",
                link_type=LinkType.EXTERNAL_ONION,
            )
        ],
    )
    page_b = ParsedPage(
        url=f"http://{ONION_B}/",
        canonical_url=f"http://{ONION_B}/",
        host=ONION_B,
        status_code=200,
        content_type="text/html",
        content_length=800,
        elapsed_ms=410.0,
        ttfb_ms=200.0,
        tor_node_name="tor-2",
        title="DuckDuckGo Onion Mirror",
        meta_description="Private search over Tor",
        language="en",
        content_sha256="sha-mirror-shared",
        simhash=987654321,
        server_header="nginx",
    )

    await repo.save_page("run-web-1", page_a)
    await repo.save_page("run-web-1", page_b)
    await repo.mark_frontier_status(1, FrontierStatus.DONE)
    await repo.mark_frontier_status(2, FrontierStatus.DONE)
    await repo.record_host_outcome(ONION_A, True, 320.0, 200, 3, 300.0)
    await repo.record_host_outcome(ONION_B, True, 410.0, 200, 3, 300.0)
    await repo.finish_run("run-web-1", pages_fetched=2, pages_failed=0, status="completed")
    return repo


async def test_web_api_and_ui_endpoints() -> None:
    repo = await _seed_repo()
    app = create_app(repo=repo)

    with TestClient(app) as client:
        # Health & Stats API
        r_health = client.get("/api/v1/health")
        assert r_health.status_code == 200
        assert r_health.json()["pages_total"] == 2
        assert "default-src 'self'" in r_health.headers["Content-Security-Policy"]
        assert "img-src 'none'" in r_health.headers["Content-Security-Policy"]
        assert r_health.headers["Referrer-Policy"] == "no-referrer"

        r_stats = client.get("/api/v1/stats")
        assert r_stats.status_code == 200
        assert r_stats.json()["links_total"] == 1

        # Search API
        r_search = client.get("/api/v1/search", params={"q": "privacy"})
        assert r_search.status_code == 200
        assert r_search.json()["count"] >= 1

        # Paginated pages & page detail API
        r_pages = client.get("/api/v1/pages", params={"host": ONION_A})
        assert r_pages.status_code == 200
        assert r_pages.json()["total"] == 1
        page_id = r_pages.json()["items"][0]["id"]

        r_detail = client.get(f"/api/v1/pages/{page_id}")
        assert r_detail.status_code == 200
        assert len(r_detail.json()["outbound_links"]) == 1
        assert client.get("/api/v1/pages/99999").status_code == 404

        # Hosts list & host dossier (with mirror detection)
        r_hosts = client.get("/api/v1/hosts")
        assert r_hosts.status_code == 200
        assert r_hosts.json()["count"] == 2

        r_host_a = client.get(f"/api/v1/hosts/{ONION_A}")
        assert r_host_a.status_code == 200
        assert ONION_B in r_host_a.json()["mirror_hosts"]
        assert client.get("/api/v1/hosts/nonexistent.onion").status_code == 404

        # Topology graph API
        r_graph = client.get("/api/v1/graph", params={"link_type": "external_onion"})
        assert r_graph.status_code == 200
        graph = r_graph.json()
        assert len(graph["nodes"]) == 2
        assert len(graph["edges"]) == 1

        # Runs & Frontier API
        assert client.get("/api/v1/runs").json()["count"] == 1
        assert client.get("/api/v1/frontier", params={"status": "done"}).json()["count"] == 2

        # Air-gapped HTML UI views & static assets
        for path in (
            "/",
            "/search",
            "/search?q=privacy",
            f"/pages/{page_id}",
            "/hosts",
            f"/hosts/{ONION_A}",
            "/graph",
            "/frontier",
            "/static/styles.css",
            "/static/graph.js",
        ):
            resp = client.get(path)
            assert resp.status_code == 200, f"Failed GET {path}"


def test_grafana_dashboard_json_is_valid() -> None:
    dash_path = (
        Path(__file__).resolve().parent.parent
        / "docker"
        / "grafana"
        / "dashboards"
        / "toroloco-overview.json"
    )
    payload = json.loads(dash_path.read_text(encoding="utf-8"))
    assert payload["uid"] == "toroloco-overview"
    assert len(payload["panels"]) >= 12
