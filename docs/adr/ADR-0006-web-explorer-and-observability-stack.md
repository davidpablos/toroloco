# ADR-0006: Read-Only FastAPI Web Explorer & Grafana/Prometheus Observability Stack

- **Status:** Accepted
- **Date:** 2026-12-28

## Context

Once a crawler runs for hours or days across Tor, PostgreSQL accumulates tens of thousands of pages, thousands of `.onion` hosts, and millions of graph edges. Operating purely through CLI commands and ad-hoc `psql` queries limits both **operational exploration** (searching pages, inspecting host dossiers, browsing link neighborhoods, auditing skipped URLs) and **time-series observability** (crawl throughput, Tor latency percentiles, circuit rotation frequency, and PostgreSQL engine health).

We had to decide:
1. Whether the explorer and monitoring stack belong in the same repository or separate repositories.
2. Which web framework and frontend architecture best preserve ToroLoco's OpSec guarantees.
3. How to isolate read-only analytics from crawler writes and Tor egress.

## Decision

1. **Modular Monorepo with Docker Compose Profiles**:
   - Keep `src/toroloco/web/` and `docker/{prometheus,grafana,postgres}/` in the same repository so schema changes, API contracts, SQL dashboards, and CI tests evolve atomically without schema drift.
   - Gate optional stacks behind Docker Compose profiles (`ui` for FastAPI Web Explorer, `monitoring` for Prometheus + Postgres Exporter + Grafana) so the core crawler remains lean.
2. **FastAPI + Zero-CDN Self-Contained Offline UI**:
   - Reuse the existing Python 3.12 + `asyncpg` + Pydantic v2 stack directly via FastAPI (`/api/v1/*` with OpenAPI docs at `/docs`) and Jinja2 templates + vanilla JS HTML5 Canvas topology graph served exclusively from `/static/`.
   - Enforce a strict **Content Security Policy** (`default-src 'self'; img-src 'none'; frame-ancestors 'none'`) and `Referrer-Policy: no-referrer` so the operator's browser **never** contacts external CDNs or loads remote images while inspecting `.onion` crawl data.
3. **Grafana + Prometheus Provisioned as Code**:
   - Prometheus scrapes `crawler:9108` (real-time crawl rate, fetch latency histograms, active workers, `NEWNYM` rotations, skip/fail reasons) and `postgres-exporter:9187` (PostgreSQL health).
   - Grafana provisions **both** Prometheus and PostgreSQL (Read-Only) datasources plus a ready-to-use multi-row dashboard (`toroloco-overview.json`), with telemetry/analytics/Gravatar disabled.
4. **Least-Privilege Read-Only PostgreSQL Role & Localhost-Only Binding**:
   - PostgreSQL initializes a dedicated `toroloco_ro` role (`SELECT` + `pg_monitor` only, with `ALTER DEFAULT PRIVILEGES` covering future tables) shared by FastAPI, Grafana, and `postgres-exporter`.
   - Web Explorer (`:8080`), Grafana (`:3000`), and Prometheus (`:9090`) bind strictly to `127.0.0.1` via a separate `local_ui` bridge and never attach to `tor_egress`.

## Consequences

- **Positive**: Zero manual Grafana setup, zero browser CDN leaks, atomic schema alignment, and clear separation between operational search/topology exploration (FastAPI) and time-series/SQL dashboards (Grafana + Prometheus).
- **Negative**: Adds `fastapi`, `uvicorn`, and `jinja2` to the Python package (~5 MiB in the runtime image) and optional Prometheus/Grafana containers when `monitoring` profile is enabled.
