"""Rich Typer CLI for operating ToroLoco crawls, Tor diagnostics, search, stats, and exports."""

from __future__ import annotations

import asyncio
import contextlib
import signal
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.live import Live
from rich.panel import Panel
from rich.table import Table

from toroloco import __version__
from toroloco.config.settings import AppConfig, CrawlScopeMode, StorageMode
from toroloco.crawler.ahmia import AhmiaDiscoverer
from toroloco.crawler.engine import CrawlerEngine
from toroloco.models import CrawlStats, utc_now
from toroloco.observability.logging import configure_logging
from toroloco.storage.exporters import (
    export_host_graph_dot,
    export_host_graph_graphml,
    export_pages_csv,
    export_pages_jsonl,
)
from toroloco.storage.postgres import PostgresCrawlRepository
from toroloco.tor.pool import TorPool

app = typer.Typer(
    name="toroloco",
    help="Production-grade, isolated, asynchronous Tor (.onion & clearnet-via-Tor) web crawler.",
    no_args_is_help=True,
)
console = Console()


class ExportFormat(StrEnum):
    JSONL = "jsonl"
    CSV = "csv"
    GRAPHML = "graphml"
    DOT = "dot"


def _load_config(config_path: Path | None, dsn: str | None = None) -> AppConfig:
    cfg = AppConfig.from_yaml(config_path) if config_path is not None else AppConfig.from_env()
    if dsn is not None:
        cfg.storage.database_url = dsn
    return cfg


def _render_tui_panel(stats: CrawlStats, tor_pool: TorPool) -> Panel:
    elapsed = max(0.001, (utc_now() - stats.started_at).total_seconds())
    rate = stats.pages_fetched / elapsed

    grid = Table.grid(expand=True, padding=(0, 2))
    grid.add_column(style="bold cyan", ratio=1)
    grid.add_column(ratio=2)
    grid.add_row("Run ID", stats.run_id)
    grid.add_row("Elapsed / Rate", f"{elapsed:.1f}s  ({rate:.2f} pages/s)")
    grid.add_row("Pages Fetched", f"[green]{stats.pages_fetched}[/green]")
    grid.add_row("Pages Failed", f"[red]{stats.pages_failed}[/red]")
    grid.add_row(
        "Skipped (Policy / Near-Dup)",
        f"{stats.pages_skipped_policy} / {stats.pages_skipped_duplicate}",
    )
    grid.add_row("Links Discovered", str(stats.links_discovered))
    grid.add_row("Active Workers / Frontier", f"{stats.active_workers} / {stats.queue_pending}")
    grid.add_row("Bytes Downloaded", f"{stats.bytes_downloaded / 1024:.1f} KiB")
    grid.add_row("Circuits Rotated (NEWNYM)", str(stats.circuits_rotated))
    grid.add_row("Last URL", stats.last_url[:80] or "-")
    grid.add_row("Last Status", stats.last_status or "-")

    tor_summary = ", ".join(
        f"{n['name']}({'OK' if n['healthy'] else 'ERR'} {n['ewma_latency_ms']}ms)"
        for n in tor_pool.snapshot()
    )
    grid.add_row("Tor Pool", tor_summary or "-")

    return Panel(
        grid,
        title=f"[bold magenta]ToroLoco v{__version__}[/bold magenta]",
        border_style="magenta",
    )


@app.command()
def version() -> None:
    """Display ToroLoco version and active transport, storage, and safety guarantees."""
    console.print(f"[bold magenta]ToroLoco[/bold magenta] v{__version__}")
    console.print("• Transport: strict [cyan]socks5h://[/cyan] (remote DNS resolution via Tor)")
    console.print(
        "• Storage: [cyan]PostgreSQL + asyncpg[/cyan] "
        "(FOR UPDATE SKIP LOCKED frontier, JSONB, GIN full-text search)"
    )
    console.print(
        "• Safety: text/HTML allowlist, streaming byte caps, SSRF guard, .onion v3 validation"
    )


@app.command("init-db")
def init_db(
    config: Annotated[Path | None, typer.Option("--config", "-c", help="YAML config path.")] = None,
    dsn: Annotated[str | None, typer.Option("--dsn", help="PostgreSQL connection DSN.")] = None,
) -> None:
    """Initialize PostgreSQL tables, partial indexes, and GIN full-text search index."""
    cfg = _load_config(config, dsn)

    async def _run() -> None:
        repo = PostgresCrawlRepository(
            dsn=cfg.storage.database_url,
            storage_mode=cfg.storage.mode,
            pool_min_size=1,
            pool_max_size=4,
        )
        await repo.initialize()
        await repo.close()

    asyncio.run(_run())
    console.print("[green]Initialized PostgreSQL schema and indexes successfully.[/green]")


@app.command("tor-check")
def tor_check(
    config: Annotated[Path | None, typer.Option("--config", "-c", help="YAML config path.")] = None,
) -> None:
    """Verify Tor ControlPort connectivity, bootstrap status, and built circuits for all nodes."""
    cfg = _load_config(config)

    async def _run() -> None:
        pool = TorPool(cfg.tor, cfg.crawler)
        reports = await pool.check_all_nodes()

        table = Table(title="Tor Node Pool Diagnostics")
        table.add_column("Node", style="bold cyan")
        table.add_column("SOCKS5h")
        table.add_column("ControlPort")
        table.add_column("Status")
        table.add_column("Version")
        table.add_column("Bootstrap")
        table.add_column("Circuits", justify="right")

        all_ready = True
        for r in reports:
            ready = r.reachable and r.bootstrap_progress >= 100
            if not ready:
                all_ready = False
            status_txt = (
                "[green]READY[/green]"
                if ready
                else f"[red]ERROR: {r.error or 'bootstrapping'}[/red]"
            )
            table.add_row(
                r.name,
                r.socks_url,
                r.control_endpoint,
                status_txt,
                r.tor_version or "-",
                f"{r.bootstrap_progress}% ({r.bootstrap_summary})" if r.reachable else "-",
                str(r.built_circuits),
            )
        console.print(table)
        if not all_ready:
            raise typer.Exit(code=1)

    asyncio.run(_run())


@app.command()
def crawl(
    seed: Annotated[
        list[str] | None, typer.Option("--seed", "-s", help="Seed URL (repeatable).")
    ] = None,
    seeds_file: Annotated[
        Path | None, typer.Option("--seeds-file", "-f", help="File with one seed URL per line.")
    ] = None,
    config: Annotated[
        Path | None, typer.Option("--config", "-c", help="YAML configuration file.")
    ] = None,
    dsn: Annotated[
        str | None, typer.Option("--dsn", help="Override PostgreSQL connection DSN.")
    ] = None,
    scope: Annotated[
        CrawlScopeMode | None, typer.Option("--scope", help="Crawl scope mode.")
    ] = None,
    storage_mode: Annotated[
        StorageMode | None,
        typer.Option("--storage-mode", help="metadata_only or text_and_metadata."),
    ] = None,
    max_pages: Annotated[
        int | None, typer.Option("--max-pages", help="Maximum pages to crawl in this run.")
    ] = None,
    max_depth: Annotated[
        int | None, typer.Option("--max-depth", help="Maximum link traversal depth.")
    ] = None,
    max_pages_per_host: Annotated[
        int | None,
        typer.Option(
            "--max-pages-per-host",
            help="Initial/soft max pages per root .onion domain (0 = unlimited).",
        ),
    ] = None,
    hard_max_pages_per_host: Annotated[
        int | None,
        typer.Option(
            "--hard-max-pages-per-host",
            help="Ceiling for dynamic wave expansion when hosts hit soft cap (0 = disabled).",
        ),
    ] = None,
    prioritize_external: Annotated[
        bool | None,
        typer.Option(
            "--prioritize-external/--no-prioritize-external",
            help="Prioritize external .onion/clearnet links over internal links.",
        ),
    ] = None,
    concurrency: Annotated[
        int | None, typer.Option("--concurrency", help="Concurrent async workers.")
    ] = None,
    delay: Annotated[
        float | None, typer.Option("--delay", help="Per-host politeness delay (seconds).")
    ] = None,
    blocklist: Annotated[
        Path | None, typer.Option("--blocklist", help="Path to blocklist file.")
    ] = None,
    verify_tor: Annotated[
        bool,
        typer.Option("--verify-tor/--no-verify-tor", help="Verify Tor bootstrap before starting."),
    ] = True,
    tui: Annotated[
        bool, typer.Option("--tui/--no-tui", help="Render live Rich dashboard.")
    ] = False,
    metrics_port: Annotated[
        int | None, typer.Option("--metrics-port", help="Expose Prometheus /metrics on port.")
    ] = None,
) -> None:
    """Start or resume an isolated asynchronous crawl over Tor backed by PostgreSQL."""
    cfg = _load_config(config, dsn)
    if scope is not None:
        cfg.scope.mode = scope
    if storage_mode is not None:
        cfg.storage.mode = storage_mode
    if max_pages is not None:
        cfg.scope.max_pages = max_pages
    if max_depth is not None:
        cfg.scope.max_depth = max_depth
    if max_pages_per_host is not None:
        cfg.scope.max_pages_per_host = max_pages_per_host
    if hard_max_pages_per_host is not None:
        cfg.scope.hard_max_pages_per_host = hard_max_pages_per_host
    if prioritize_external is not None:
        cfg.scope.prioritize_external_links = prioritize_external
    if concurrency is not None:
        cfg.crawler.max_concurrency = concurrency
    if delay is not None:
        cfg.crawler.per_host_delay_seconds = delay
    if blocklist is not None:
        cfg.scope.blocklist_path = blocklist
    if metrics_port is not None:
        cfg.observability.metrics_port = metrics_port
    cfg.tor.verify_on_startup = verify_tor

    configure_logging(
        level="CRITICAL" if tui else cfg.observability.log_level,
        log_format=cfg.observability.log_format,
    )

    all_seeds: list[str] = list(seed or [])
    if seeds_file is not None:
        if not seeds_file.exists():
            console.print(f"[red]Seeds file not found:[/red] {seeds_file}")
            raise typer.Exit(code=2)
        all_seeds.extend(seeds_file.read_text(encoding="utf-8").splitlines())

    async def _run() -> CrawlStats:
        engine = CrawlerEngine(cfg)
        loop = asyncio.get_running_loop()

        def _handle_signal() -> None:
            engine.request_stop()

        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, _handle_signal)

        if tui:
            with Live(
                _render_tui_panel(CrawlStats(run_id="starting"), engine.tor_pool),
                console=console,
                refresh_per_second=4,
            ) as live:
                return await engine.run(
                    seeds=all_seeds,
                    on_progress=lambda st: live.update(_render_tui_panel(st, engine.tor_pool)),
                )
        return await engine.run(seeds=all_seeds)

    stats = asyncio.run(_run())
    console.print(
        f"[bold green]Crawl {stats.run_id} finished:[/bold green] "
        f"fetched={stats.pages_fetched}, failed={stats.pages_failed}, "
        f"skipped={stats.pages_skipped_policy}, links={stats.links_discovered}, "
        f"rotations={stats.circuits_rotated}"
    )


@app.command()
def stats(
    config: Annotated[Path | None, typer.Option("--config", "-c", help="YAML config path.")] = None,
    dsn: Annotated[str | None, typer.Option("--dsn", help="PostgreSQL connection DSN.")] = None,
) -> None:
    """Display aggregate crawl statistics and top crawled hosts from PostgreSQL."""
    cfg = _load_config(config, dsn)

    async def _run() -> None:
        repo = PostgresCrawlRepository(
            dsn=cfg.storage.database_url, pool_min_size=1, pool_max_size=4
        )
        await repo.initialize()
        summary = await repo.get_summary_stats()
        await repo.close()

        overview = Table(title="ToroLoco PostgreSQL Summary")
        overview.add_column("Metric", style="bold cyan")
        overview.add_column("Value", justify="right")
        overview.add_row("Total Crawl Runs", str(summary["runs_total"]))
        overview.add_row("Pages Stored", str(summary["pages_total"]))
        overview.add_row("Near-Duplicate Pages", str(summary["pages_near_duplicate"]))
        overview.add_row("Directed Graph Edges (Links)", str(summary["links_total"]))
        overview.add_row("Unique Hosts Observed", str(summary["hosts_total"]))
        overview.add_row("Avg Fetch Latency (ms)", str(summary["avg_elapsed_ms"]))
        overview.add_row("Frontier Pending", str(summary["frontier_pending"]))
        frontier_summary = (
            f"{summary['frontier_done']} / "
            f"{summary['frontier_failed']} / "
            f"{summary['frontier_skipped']}"
        )
        overview.add_row("Frontier Done / Failed / Skipped", frontier_summary)
        console.print(overview)

        if summary["top_hosts"]:
            top = Table(title="Top Hosts")
            top.add_column("Host", style="cyan")
            top.add_column("Pages", justify="right")
            top.add_column("Avg Latency (ms)", justify="right")
            for row in summary["top_hosts"]:
                top.add_row(str(row["host"]), str(row["page_count"]), str(row["avg_ms"]))
            console.print(top)

    asyncio.run(_run())


@app.command()
def search(
    query: Annotated[
        str, typer.Argument(help="Full-text search query (PostgreSQL websearch syntax).")
    ],
    limit: Annotated[int, typer.Option("--limit", "-n", help="Max results to return.")] = 20,
    config: Annotated[Path | None, typer.Option("--config", "-c", help="YAML config path.")] = None,
    dsn: Annotated[str | None, typer.Option("--dsn", help="PostgreSQL connection DSN.")] = None,
) -> None:
    """Run ranked full-text search across crawled pages using PostgreSQL GIN index."""
    cfg = _load_config(config, dsn)

    async def _run() -> None:
        repo = PostgresCrawlRepository(
            dsn=cfg.storage.database_url, pool_min_size=1, pool_max_size=4
        )
        await repo.initialize()
        results = await repo.search_pages(query=query, limit=limit)
        await repo.close()

        table = Table(title=f"Full-Text Search Results: {query!r}")
        table.add_column("Rank", justify="right", style="magenta")
        table.add_column("Title", style="bold")
        table.add_column("URL", style="cyan")
        table.add_column("Status", justify="right")
        for r in results:
            table.add_row(
                str(r["rank"]),
                str(r["title"] or "-")[:50],
                str(r["canonical_url"])[:75],
                str(r["status_code"]),
            )
        console.print(table)
        if not results:
            console.print("[yellow]No matching pages found.[/yellow]")

    asyncio.run(_run())


@app.command()
def export(
    fmt: Annotated[
        ExportFormat, typer.Option("--format", "-t", help="Output format.")
    ] = ExportFormat.JSONL,
    output: Annotated[Path, typer.Option("--output", "-o", help="Output file path.")] = Path(
        "data/export.jsonl"
    ),
    config: Annotated[Path | None, typer.Option("--config", "-c", help="YAML config path.")] = None,
    dsn: Annotated[str | None, typer.Option("--dsn", help="PostgreSQL connection DSN.")] = None,
) -> None:
    """Export crawled pages or host link graph (JSONL, CSV, GraphML, DOT)."""
    cfg = _load_config(config, dsn)

    async def _run() -> None:
        repo = PostgresCrawlRepository(
            dsn=cfg.storage.database_url, pool_min_size=1, pool_max_size=4
        )
        await repo.initialize()
        try:
            if fmt == ExportFormat.JSONL:
                count = await export_pages_jsonl(repo, output)
                console.print(f"[green]Exported {count} pages to[/green] {output}")
            elif fmt == ExportFormat.CSV:
                count = await export_pages_csv(repo, output)
                console.print(f"[green]Exported {count} pages to[/green] {output}")
            elif fmt == ExportFormat.GRAPHML:
                nodes, edges = await export_host_graph_graphml(repo, output)
                console.print(
                    f"[green]Exported GraphML ({nodes} nodes, {edges} edges) to[/green] {output}"
                )
            elif fmt == ExportFormat.DOT:
                nodes, edges = await export_host_graph_dot(repo, output)
                console.print(
                    f"[green]Exported Graphviz DOT ({nodes} nodes, {edges} edges)[/green] "
                    f"to {output}"
                )
        finally:
            await repo.close()

    asyncio.run(_run())


@app.command("discover-ahmia")
def discover_ahmia(
    queries: Annotated[
        list[str],
        typer.Argument(
            help="One or more search terms to query on Ahmia's official .onion over Tor."
        ),
    ],
    max_per_query: Annotated[
        int, typer.Option("--max-per-query", "-n", help="Max candidate URLs per query.")
    ] = 50,
    enqueue: Annotated[
        bool,
        typer.Option(
            "--enqueue/--dry-run", help="Enqueue discovered .onion v3 seeds into Postgres."
        ),
    ] = True,
    config: Annotated[Path | None, typer.Option("--config", "-c", help="YAML config path.")] = None,
    dsn: Annotated[str | None, typer.Option("--dsn", help="PostgreSQL connection DSN.")] = None,
    blocklist: Annotated[
        Path | None, typer.Option("--blocklist", help="Path to blocklist file.")
    ] = None,
    verify_tor: Annotated[
        bool,
        typer.Option("--verify-tor/--no-verify-tor", help="Verify Tor bootstrap before querying."),
    ] = True,
) -> None:
    """Query Ahmia's official .onion over Tor and enqueue validated v3 .onion seeds."""
    cfg = _load_config(config, dsn)
    if blocklist is not None:
        cfg.scope.blocklist_path = blocklist
    cfg.tor.verify_on_startup = verify_tor
    configure_logging(
        level=cfg.observability.log_level,
        log_format=cfg.observability.log_format,
    )

    async def _run() -> None:
        discoverer = AhmiaDiscoverer(cfg)
        result = await discoverer.discover(
            queries=queries,
            max_per_query=max_per_query,
            enqueue=enqueue,
        )
        table = Table(title=f"Ahmia Tor Discovery ({', '.join(result.queries)})")
        table.add_column("Metric", style="bold cyan")
        table.add_column("Value", justify="right")
        table.add_row("Raw Candidates Found", str(result.urls_found))
        table.add_row("Accepted (Valid v3 + Safe)", str(result.urls_accepted))
        table.add_row("Rejected (Policy / Blocklist)", str(result.urls_rejected))
        table.add_row("Newly Enqueued in Frontier", str(result.urls_enqueued))
        console.print(table)
        if not enqueue and result.discovered_urls:
            for url in result.discovered_urls[:30]:
                console.print(f"  {url}")

    asyncio.run(_run())


@app.command()
def serve(
    host: Annotated[str, typer.Option("--host", help="Bind host address.")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", help="Bind port.")] = 8080,
    config: Annotated[Path | None, typer.Option("--config", "-c", help="YAML config path.")] = None,
    dsn: Annotated[
        str | None, typer.Option("--dsn", help="Read-only PostgreSQL connection DSN.")
    ] = None,
) -> None:
    """Launch the read-only FastAPI REST API and air-gapped Web Explorer UI."""
    import uvicorn

    from toroloco.web.app import create_app

    cfg = _load_config(config, dsn)
    if dsn is not None:
        cfg.storage.readonly_database_url = dsn

    configure_logging(
        level=cfg.observability.log_level,
        log_format=cfg.observability.log_format,
    )
    console.print(
        f"[bold magenta]ToroLoco Explorer[/bold magenta] listening on "
        f"[cyan]http://{host}:{port}[/cyan] (OpenAPI docs at /docs)"
    )
    web_app = create_app(config=cfg)
    uvicorn.run(web_app, host=host, port=port, log_level=cfg.observability.log_level.lower())


if __name__ == "__main__":
    app()
