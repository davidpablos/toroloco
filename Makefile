.PHONY: help venv lint format typecheck test check clean \
        docker-build docker-up docker-down docker-init-db docker-tor-check \
        docker-crawl docker-stats docker-search docker-export docker-psql

UV := uv
COMPOSE := docker compose

help: ## Show available isolated Docker & uv targets
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-20s\033[0m %s\n", $$1, $$2}'

# ── Isolated Python Virtual Environment (uv) ───────────────────────────────────

venv: ## Create/sync isolated .venv with Python 3.12 (never touches system Python)
	$(UV) sync --python 3.12

lint: ## Run Ruff linter inside .venv
	$(UV) run ruff check src tests

format: ## Format code with Ruff inside .venv
	$(UV) run ruff format src tests

typecheck: ## Run strict mypy type checks inside .venv
	$(UV) run mypy src

test: ## Run full pytest suite with coverage inside .venv
	$(UV) run pytest --cov=toroloco --cov-report=term-missing

check: lint typecheck test ## Run all quality gates (lint + mypy + pytest)

clean: ## Remove local build/test caches (preserves data/ and Docker volumes)
	rm -rf .pytest_cache .mypy_cache .ruff_cache htmlcov .coverage

# ── Hardened Multi-Tor + PostgreSQL 17 Docker Environment ──────────────────────

docker-build: ## Build hardened Tor and ToroLoco crawler images
	$(COMPOSE) build

docker-up: ## Start isolated PostgreSQL 17 + multi-Tor pool (postgres, tor-1, tor-2)
	$(COMPOSE) up -d postgres tor-1 tor-2

docker-down: ## Stop and remove infrastructure containers (preserves pg_data volume)
	$(COMPOSE) down

docker-init-db: ## Initialize PostgreSQL schema, partial indexes, and GIN FTS index
	$(COMPOSE) run --rm crawler init-db

docker-tor-check: ## Verify Tor ControlPort bootstrap & built circuits from isolated crawler
	$(COMPOSE) run --rm crawler tor-check

docker-crawl: ## Run an isolated crawl using examples/seeds.txt inside air-gapped container
	mkdir -p data
	$(COMPOSE) run --rm crawler crawl --seeds-file /app/examples/seeds.txt --tui

docker-stats: ## Inspect PostgreSQL crawl statistics from inside the container
	$(COMPOSE) run --rm crawler stats

docker-search: ## Run PostgreSQL GIN full-text search (usage: make docker-search Q="tor onion")
	$(COMPOSE) run --rm crawler search "$(Q)"

docker-export: ## Export crawled pages (JSONL) and host graph (GraphML) to ./data/
	mkdir -p data
	$(COMPOSE) run --rm crawler export --format jsonl --output /data/pages.jsonl
	$(COMPOSE) run --rm crawler export --format graphml --output /data/host_graph.graphml

docker-psql: ## Open an interactive psql shell inside the isolated PostgreSQL container
	$(COMPOSE) exec postgres psql -U $${POSTGRES_USER:-toroloco} -d $${POSTGRES_DB:-toroloco}
