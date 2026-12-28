.PHONY: help venv lint format typecheck test check clean \
        docker-build docker-up docker-down docker-tor-check docker-crawl docker-stats docker-export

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

clean: ## Remove local build/test caches (preserves data/)
	rm -rf .pytest_cache .mypy_cache .ruff_cache htmlcov .coverage

# ── Hardened Multi-Tor Docker Environment ──────────────────────────────────────

docker-build: ## Build hardened Tor and ToroLoco crawler images
	$(COMPOSE) build

docker-up: ## Start isolated multi-Tor pool (tor-1, tor-2)
	$(COMPOSE) up -d tor-1 tor-2

docker-down: ## Stop and remove Tor containers
	$(COMPOSE) down

docker-tor-check: ## Verify Tor ControlPort bootstrap & built circuits from isolated crawler
	$(COMPOSE) run --rm crawler tor-check

docker-crawl: ## Run an isolated crawl using examples/seeds.txt inside air-gapped container
	mkdir -p data
	$(COMPOSE) run --rm crawler crawl --seeds-file /app/examples/seeds.txt --tui

docker-stats: ## Inspect SQLite crawl statistics from inside the container
	$(COMPOSE) run --rm crawler stats --db /data/toroloco.db

docker-export: ## Export crawled pages (JSONL) and host graph (GraphML) to ./data/
	$(COMPOSE) run --rm crawler export --format jsonl --output /data/pages.jsonl --db /data/toroloco.db
	$(COMPOSE) run --rm crawler export --format graphml --output /data/host_graph.graphml --db /data/toroloco.db
