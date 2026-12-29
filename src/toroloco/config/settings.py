"""Configuration schema and loader for ToroLoco."""

from __future__ import annotations

import os
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, field_validator


class StorageMode(StrEnum):
    """Controls how much page content is persisted to disk."""

    METADATA_ONLY = "metadata_only"
    TEXT_AND_METADATA = "text_and_metadata"


class CrawlScopeMode(StrEnum):
    """Controls which target network classes the crawler is permitted to fetch."""

    ONION_ONLY = "onion_only"
    CLEARNET_VIA_TOR = "clearnet_via_tor"
    BOTH = "both"


class TorNodeConfig(BaseModel):
    """Connection parameters for a single Tor daemon instance."""

    name: str = Field(default="tor-1", min_length=1)
    socks_host: str = Field(default="127.0.0.1", min_length=1)
    socks_port: int = Field(default=9050, ge=1, le=65535)
    control_host: str = Field(default="127.0.0.1", min_length=1)
    control_port: int = Field(default=9051, ge=1, le=65535)
    control_password: str | None = Field(default=None)
    control_cookie_path: Path | None = Field(default=None)

    @property
    def socks_url(self) -> str:
        """Always return socks5h:// to enforce remote DNS resolution through Tor."""
        return f"socks5h://{self.socks_host}:{self.socks_port}"


class TorSettings(BaseModel):
    """Tor pool, health verification, and circuit rotation settings."""

    nodes: list[TorNodeConfig] = Field(default_factory=lambda: [TorNodeConfig()])
    verify_on_startup: bool = Field(default=True)
    rotate_every_n_requests: int = Field(default=50, ge=0)
    rotate_on_status_codes: list[int] = Field(default_factory=lambda: [403, 429, 503])
    newnym_min_interval_seconds: float = Field(default=10.5, ge=1.0)
    control_timeout_seconds: float = Field(default=10.0, ge=1.0)

    @field_validator("nodes")
    @classmethod
    def validate_nodes_non_empty(cls, value: list[TorNodeConfig]) -> list[TorNodeConfig]:
        if not value:
            raise ValueError("At least one Tor node must be configured.")
        return value


class StorageSettings(BaseModel):
    """PostgreSQL persistence configuration and asyncpg pool settings."""

    database_url: str = Field(
        default="postgresql://toroloco:toroloco_dev_change_me@postgres:5432/toroloco",
        min_length=1,
    )
    readonly_database_url: str | None = Field(
        default=None,
        description="Optional read-only PostgreSQL DSN used by Web Explorer API.",
    )
    pool_min_size: int = Field(default=2, ge=1, le=64)
    pool_max_size: int = Field(default=16, ge=1, le=128)
    stale_lease_seconds: int = Field(default=900, ge=10, le=86400)
    simhash_cache_limit: int = Field(default=100_000, ge=1000, le=5_000_000)
    mode: StorageMode = Field(default=StorageMode.METADATA_ONLY)
    max_text_chars: int = Field(default=50_000, ge=100, le=500_000)


class ScopeSettings(BaseModel):
    """Crawl boundaries, depth/page limits, and safety blocklist."""

    mode: CrawlScopeMode = Field(default=CrawlScopeMode.ONION_ONLY)
    max_depth: int = Field(default=2, ge=0, le=10)
    max_pages: int = Field(default=500, ge=1, le=1_000_000)
    max_pages_per_host: int = Field(
        default=0,
        ge=0,
        le=100_000,
        description="Initial/soft max successful pages per root domain (0 = unlimited).",
    )
    hard_max_pages_per_host: int = Field(
        default=0,
        ge=0,
        le=100_000,
        description=(
            "Ceiling for dynamic wave expansion when all pending hosts hit max_pages_per_host "
            "(0 = disabled, keep max_pages_per_host static)."
        ),
    )
    prioritize_external_links: bool = Field(
        default=True,
        description="Prioritize external .onion/clearnet links over internal links for discovery.",
    )
    allow_subdomains: bool = Field(default=True)
    allowed_domains: list[str] = Field(default_factory=list)
    blocklist_path: Path | None = Field(default=None)
    allow_private_hosts: bool = Field(
        default=False,
        description="Must remain False in production; only True in local unit tests.",
    )


DEFAULT_ALLOWED_CONTENT_TYPES: tuple[str, ...] = (
    "text/html",
    "application/xhtml+xml",
    "text/plain",
    "application/xml",
    "text/xml",
)


class CrawlerSettings(BaseModel):
    """Worker pool, politeness, timeout, retry, and streaming limits."""

    max_concurrency: int = Field(default=8, ge=1, le=128)
    max_per_host_concurrency: int = Field(default=1, ge=1, le=8)
    request_timeout_seconds: float = Field(default=35.0, ge=1.0, le=300.0)
    connect_timeout_seconds: float = Field(default=15.0, ge=1.0, le=120.0)
    max_response_bytes: int = Field(default=2 * 1024 * 1024, ge=1024, le=20 * 1024 * 1024)
    max_redirects: int = Field(default=5, ge=0, le=15)
    max_retries: int = Field(default=2, ge=0, le=10)
    retry_backoff_base: float = Field(default=2.0, ge=0.1, le=30.0)
    user_agent: str = Field(
        default="ToroLoco/0.1 (+https://github.com/davidpablos/toroloco; research-crawler)"
    )
    respect_robots_txt: bool = Field(default=True)
    robots_cache_ttl_seconds: float = Field(default=3600.0, ge=60.0)
    per_host_delay_seconds: float = Field(default=3.0, ge=0.0, le=120.0)
    host_failure_threshold: int = Field(default=3, ge=1, le=50)
    host_cooldown_seconds: float = Field(default=300.0, ge=1.0, le=86400.0)
    simhash_near_dup_threshold: int = Field(default=3, ge=0, le=64)
    allowed_content_types: list[str] = Field(
        default_factory=lambda: list(DEFAULT_ALLOWED_CONTENT_TYPES)
    )


class ObservabilitySettings(BaseModel):
    """Logging and optional Prometheus metrics settings."""

    log_level: str = Field(default="INFO")
    log_format: str = Field(default="console")
    metrics_port: int = Field(default=0, ge=0, le=65535)


class AppConfig(BaseModel):
    """Root configuration aggregating all ToroLoco subsystems."""

    storage: StorageSettings = Field(default_factory=StorageSettings)
    scope: ScopeSettings = Field(default_factory=ScopeSettings)
    crawler: CrawlerSettings = Field(default_factory=CrawlerSettings)
    tor: TorSettings = Field(default_factory=TorSettings)
    observability: ObservabilitySettings = Field(default_factory=ObservabilitySettings)

    @classmethod
    def from_yaml(cls, path: Path) -> AppConfig:
        """Load configuration from a YAML file and apply environment overrides."""
        raw: dict[str, Any] = {}
        if path.exists():
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw = loaded
        config = cls.model_validate(raw)
        return config.apply_env_overrides()

    @classmethod
    def from_env(cls) -> AppConfig:
        """Build default configuration overlaid with TOROLOCO_* environment variables."""
        return cls().apply_env_overrides()

    def apply_env_overrides(self) -> AppConfig:
        """Overlay explicit environment variables (ideal for Docker Compose)."""
        data = self.model_dump()

        if database_url := os.getenv("TOROLOCO_DATABASE_URL"):
            data["storage"]["database_url"] = database_url
        if readonly_url := os.getenv("TOROLOCO_READONLY_DATABASE_URL"):
            data["storage"]["readonly_database_url"] = readonly_url
        if pool_max := os.getenv("TOROLOCO_DB_POOL_MAX_SIZE"):
            data["storage"]["pool_max_size"] = int(pool_max)
        if storage_mode := os.getenv("TOROLOCO_STORAGE_MODE"):
            data["storage"]["mode"] = storage_mode

        if scope_mode := os.getenv("TOROLOCO_SCOPE"):
            data["scope"]["mode"] = scope_mode
        if max_depth := os.getenv("TOROLOCO_MAX_DEPTH"):
            data["scope"]["max_depth"] = int(max_depth)
        if max_pages := os.getenv("TOROLOCO_MAX_PAGES"):
            data["scope"]["max_pages"] = int(max_pages)
        if max_per_host := os.getenv("TOROLOCO_MAX_PAGES_PER_HOST"):
            data["scope"]["max_pages_per_host"] = int(max_per_host)
        if hard_max_per_host := os.getenv("TOROLOCO_HARD_MAX_PAGES_PER_HOST"):
            data["scope"]["hard_max_pages_per_host"] = int(hard_max_per_host)
        if prio_ext := os.getenv("TOROLOCO_PRIORITIZE_EXTERNAL"):
            data["scope"]["prioritize_external_links"] = prio_ext.strip().lower() in {
                "1",
                "true",
                "yes",
                "on",
            }
        if blocklist := os.getenv("TOROLOCO_BLOCKLIST_PATH"):
            data["scope"]["blocklist_path"] = Path(blocklist)

        if concurrency := os.getenv("TOROLOCO_MAX_CONCURRENCY"):
            data["crawler"]["max_concurrency"] = int(concurrency)
        if delay := os.getenv("TOROLOCO_PER_HOST_DELAY"):
            data["crawler"]["per_host_delay_seconds"] = float(delay)

        if log_level := os.getenv("TOROLOCO_LOG_LEVEL"):
            data["observability"]["log_level"] = log_level
        if log_format := os.getenv("TOROLOCO_LOG_FORMAT"):
            data["observability"]["log_format"] = log_format
        if metrics_port := os.getenv("TOROLOCO_METRICS_PORT"):
            data["observability"]["metrics_port"] = int(metrics_port)

        # Comma-separated Tor nodes spec: "tor-1:9050:9051,tor-2:9050:9051"
        if tor_nodes_env := os.getenv("TOROLOCO_TOR_NODES"):
            control_pw = os.getenv("TOROLOCO_TOR_CONTROL_PASSWORD")
            parsed_nodes: list[dict[str, Any]] = []
            for idx, entry in enumerate(tor_nodes_env.split(","), start=1):
                entry = entry.strip()
                if not entry:
                    continue
                parts = entry.split(":")
                if len(parts) == 2:
                    host, socks_p = parts[0], int(parts[1])
                    control_p = 9051
                elif len(parts) == 3:
                    host, socks_p, control_p = parts[0], int(parts[1]), int(parts[2])
                else:
                    raise ValueError(
                        f"Invalid TOROLOCO_TOR_NODES entry '{entry}'. "
                        "Expected 'host:socks_port' or 'host:socks_port:control_port'."
                    )
                node_name = host if host.startswith("tor-") else f"tor-{idx}-{host}"
                parsed_nodes.append(
                    {
                        "name": node_name,
                        "socks_host": host,
                        "socks_port": socks_p,
                        "control_host": host,
                        "control_port": control_p,
                        "control_password": control_pw,
                    }
                )
            if parsed_nodes:
                data["tor"]["nodes"] = parsed_nodes
        elif control_pw := os.getenv("TOROLOCO_TOR_CONTROL_PASSWORD"):
            for node in data["tor"]["nodes"]:
                if not node.get("control_password"):
                    node["control_password"] = control_pw

        return AppConfig.model_validate(data)
