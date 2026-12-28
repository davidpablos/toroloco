"""FastAPI read-only REST API and air-gapped Web Explorer UI for ToroLoco."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from toroloco import __version__
from toroloco.config.settings import AppConfig
from toroloco.storage.postgres import PostgresCrawlRepository
from toroloco.storage.repository import CrawlRepository

_WEB_DIR = Path(__file__).resolve().parent
_TEMPLATES_DIR = _WEB_DIR / "templates"
_STATIC_DIR = _WEB_DIR / "static"

_CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'none'; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'"
)


def create_app(
    config: AppConfig | None = None,
    repo: CrawlRepository | None = None,
) -> FastAPI:
    """Create the ToroLoco FastAPI explorer app backed by a read-only repository."""
    cfg = config or AppConfig.from_env()
    owns_repo = repo is None

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        active_repo: CrawlRepository
        if repo is not None:
            active_repo = repo
            await active_repo.initialize()
        else:
            dsn = cfg.storage.readonly_database_url or cfg.storage.database_url
            active_repo = PostgresCrawlRepository(
                dsn=dsn,
                storage_mode=cfg.storage.mode,
                pool_min_size=1,
                pool_max_size=min(8, cfg.storage.pool_max_size),
                read_only=True,
            )
            await active_repo.initialize()

        application.state.repo = active_repo
        try:
            yield
        finally:
            if owns_repo:
                await active_repo.close()

    app = FastAPI(
        title="ToroLoco Explorer API",
        description="Read-only search, host intelligence, and onion topology explorer.",
        version=__version__,
        lifespan=lifespan,
    )

    templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

    @app.middleware("http")
    async def security_headers_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        response = await call_next(request)
        # Skip strict CSP on Swagger UI (/docs, /redoc) which loads inline assets
        if not request.url.path.startswith(("/docs", "/redoc", "/openapi.json")):
            response.headers["Content-Security-Policy"] = _CSP_HEADER
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    def _get_repo(request: Request) -> CrawlRepository:
        active: CrawlRepository = request.app.state.repo
        return active

    # ── REST API (/api/v1) ─────────────────────────────────────────────────────

    @app.get("/api/v1/health", tags=["system"])
    async def api_health(request: Request) -> dict[str, Any]:
        stats = await _get_repo(request).get_summary_stats()
        return {"status": "ok", "version": __version__, "pages_total": stats["pages_total"]}

    @app.get("/api/v1/stats", tags=["analytics"])
    async def api_stats(request: Request) -> dict[str, Any]:
        return await _get_repo(request).get_summary_stats()

    @app.get("/api/v1/search", tags=["search"])
    async def api_search(
        request: Request,
        q: str = Query(..., min_length=1, max_length=256, description="PostgreSQL websearch query"),
        limit: int = Query(default=25, ge=1, le=200),
    ) -> dict[str, Any]:
        results = await _get_repo(request).search_pages(query=q, limit=limit)
        return {"query": q, "count": len(results), "results": results}

    @app.get("/api/v1/pages", tags=["pages"])
    async def api_list_pages(
        request: Request,
        host: str | None = None,
        status_code: int | None = None,
        language: str | None = None,
        near_duplicate: bool | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        items, total = await _get_repo(request).list_pages(
            host=host,
            status_code=status_code,
            language=language,
            near_duplicate=near_duplicate,
            limit=limit,
            offset=offset,
        )
        return {"total": total, "limit": limit, "offset": offset, "items": items}

    @app.get("/api/v1/pages/{page_id}", tags=["pages"])
    async def api_page_detail(request: Request, page_id: int) -> dict[str, Any]:
        detail = await _get_repo(request).get_page_detail(page_id)
        if detail is None:
            raise HTTPException(status_code=404, detail=f"Page {page_id} not found")
        return detail

    @app.get("/api/v1/hosts", tags=["hosts"])
    async def api_list_hosts(
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        min_requests: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        items = await _get_repo(request).list_hosts(
            limit=limit, offset=offset, min_requests=min_requests
        )
        return {"count": len(items), "items": items}

    @app.get("/api/v1/hosts/{host}", tags=["hosts"])
    async def api_host_detail(request: Request, host: str) -> dict[str, Any]:
        detail = await _get_repo(request).get_host_detail(host)
        if detail is None:
            raise HTTPException(status_code=404, detail=f"Host {host!r} not found")
        return detail

    @app.get("/api/v1/graph", tags=["topology"])
    async def api_host_graph(
        request: Request,
        limit_edges: int = Query(default=250, ge=1, le=2000),
        link_type: str | None = Query(
            default=None, description="Filter: external_onion | external_clearnet | internal"
        ),
    ) -> dict[str, Any]:
        return await _get_repo(request).get_host_graph(limit_edges=limit_edges, link_type=link_type)

    @app.get("/api/v1/runs", tags=["operations"])
    async def api_runs(
        request: Request,
        limit: int = Query(default=20, ge=1, le=100),
    ) -> dict[str, Any]:
        items = await _get_repo(request).list_runs(limit=limit)
        return {"count": len(items), "items": items}

    @app.get("/api/v1/frontier", tags=["operations"])
    async def api_frontier(
        request: Request,
        status: str | None = Query(
            default=None, description="pending | in_progress | done | failed | skipped"
        ),
        limit: int = Query(default=50, ge=1, le=500),
    ) -> dict[str, Any]:
        items = await _get_repo(request).list_frontier(status=status, limit=limit)
        return {"count": len(items), "items": items}

    # ── Self-Contained Air-Gapped HTML Explorer UI ─────────────────────────────

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    async def ui_overview(request: Request) -> HTMLResponse:
        active = _get_repo(request)
        stats = await active.get_summary_stats()
        runs = await active.list_runs(limit=10)
        recent_pages, _ = await active.list_pages(limit=10, offset=0)
        return templates.TemplateResponse(
            request=request,
            name="overview.html",
            context={
                "active_nav": "overview",
                "version": __version__,
                "stats": stats,
                "runs": runs,
                "recent_pages": recent_pages,
            },
        )

    @app.get("/search", response_class=HTMLResponse, include_in_schema=False)
    async def ui_search(
        request: Request,
        q: str = "",
        host: str = "",
        status_code: str = "",
        language: str = "",
    ) -> HTMLResponse:
        active = _get_repo(request)
        parsed_status = int(status_code) if status_code.isdigit() else None
        results: list[dict[str, Any]]
        total: int
        mode: str

        if q.strip():
            results = await active.search_pages(query=q.strip(), limit=100)
            total = len(results)
            mode = "fts"
        else:
            results, total = await active.list_pages(
                host=host.strip() or None,
                status_code=parsed_status,
                language=language.strip() or None,
                limit=50,
                offset=0,
            )
            mode = "browse"

        return templates.TemplateResponse(
            request=request,
            name="search.html",
            context={
                "active_nav": "search",
                "version": __version__,
                "q": q,
                "host": host,
                "status_code": status_code,
                "language": language,
                "mode": mode,
                "total": total,
                "results": results,
            },
        )

    @app.get("/pages/{page_id}", response_class=HTMLResponse, include_in_schema=False)
    async def ui_page_detail(request: Request, page_id: int) -> HTMLResponse:
        detail = await _get_repo(request).get_page_detail(page_id)
        if detail is None:
            raise HTTPException(status_code=404, detail=f"Page {page_id} not found")
        return templates.TemplateResponse(
            request=request,
            name="page_detail.html",
            context={
                "active_nav": "search",
                "version": __version__,
                "page": detail,
            },
        )

    @app.get("/hosts", response_class=HTMLResponse, include_in_schema=False)
    async def ui_hosts(request: Request, min_requests: int = 0) -> HTMLResponse:
        hosts = await _get_repo(request).list_hosts(limit=100, offset=0, min_requests=min_requests)
        return templates.TemplateResponse(
            request=request,
            name="hosts.html",
            context={
                "active_nav": "hosts",
                "version": __version__,
                "hosts": hosts,
                "min_requests": min_requests,
            },
        )

    @app.get("/hosts/{host}", response_class=HTMLResponse, include_in_schema=False)
    async def ui_host_detail(request: Request, host: str) -> HTMLResponse:
        detail = await _get_repo(request).get_host_detail(host)
        if detail is None:
            raise HTTPException(status_code=404, detail=f"Host {host!r} not found")
        return templates.TemplateResponse(
            request=request,
            name="host_detail.html",
            context={
                "active_nav": "hosts",
                "version": __version__,
                "host_detail": detail,
            },
        )

    @app.get("/graph", response_class=HTMLResponse, include_in_schema=False)
    async def ui_graph(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name="graph.html",
            context={
                "active_nav": "graph",
                "version": __version__,
            },
        )

    @app.get("/frontier", response_class=HTMLResponse, include_in_schema=False)
    async def ui_frontier(request: Request, status: str = "") -> HTMLResponse:
        items = await _get_repo(request).list_frontier(status=status or None, limit=100)
        return templates.TemplateResponse(
            request=request,
            name="frontier.html",
            context={
                "active_nav": "frontier",
                "version": __version__,
                "status_filter": status,
                "items": items,
            },
        )

    return app
