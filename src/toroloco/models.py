"""Core domain models shared across ToroLoco subsystems."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum


def utc_now() -> datetime:
    """Return timezone-aware UTC timestamp."""
    return datetime.now(UTC)


class UrlClassification(StrEnum):
    """Classification of a candidate URL's target network."""

    ONION_V3 = "onion_v3"
    ONION_V2_DEPRECATED = "onion_v2_deprecated"
    CLEARNET = "clearnet"
    PRIVATE_OR_LOCAL = "private_or_local"
    INVALID = "invalid"


class FrontierStatus(StrEnum):
    """Lifecycle states of a URL inside the persistent frontier."""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


class LinkType(StrEnum):
    """Relationship between source page host and outbound link host."""

    INTERNAL = "internal"
    EXTERNAL_ONION = "external_onion"
    EXTERNAL_CLEARNET = "external_clearnet"


@dataclass(slots=True)
class FrontierItem:
    """A URL queued for crawling."""

    id: int
    url: str
    canonical_url: str
    host: str
    depth: int
    priority: int = 0
    discovered_from: str | None = None
    retries: int = 0
    status: FrontierStatus = FrontierStatus.PENDING


@dataclass(slots=True)
class FetchResult:
    """Raw outcome of an HTTP fetch executed through Tor."""

    requested_url: str
    final_url: str
    status_code: int | None = None
    content_type: str | None = None
    content_length: int = 0
    elapsed_ms: float = 0.0
    ttfb_ms: float = 0.0
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    redirect_chain: list[str] = field(default_factory=list)
    tor_node_name: str = ""
    error: str | None = None
    aborted_reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and self.aborted_reason is None and self.status_code is not None


@dataclass(slots=True)
class ExtractedLink:
    """Normalized outbound link extracted from an HTML document."""

    url: str
    canonical_url: str
    target_host: str
    anchor_text: str
    rel: str
    link_type: LinkType


@dataclass(slots=True)
class ParsedPage:
    """Structured metadata, graph edges, and optional text extracted from a page."""

    url: str
    canonical_url: str
    host: str
    status_code: int
    content_type: str
    content_length: int
    elapsed_ms: float
    ttfb_ms: float
    tor_node_name: str
    title: str | None = None
    meta_description: str | None = None
    language: str | None = None
    headings: list[str] = field(default_factory=list)
    text_content: str | None = None
    content_sha256: str | None = None
    simhash: int | None = None
    is_near_duplicate: bool = False
    server_header: str | None = None
    powered_by_header: str | None = None
    onion_location: str | None = None
    redirect_chain: list[str] = field(default_factory=list)
    links: list[ExtractedLink] = field(default_factory=list)
    fetched_at: datetime = field(default_factory=utc_now)


@dataclass(slots=True)
class HostHealth:
    """Aggregated reachability and latency metrics for a target host."""

    host: str
    total_requests: int = 0
    success_count: int = 0
    error_count: int = 0
    consecutive_failures: int = 0
    avg_latency_ms: float = 0.0
    last_status_code: int | None = None
    cooldown_until: datetime | None = None
    last_seen_at: datetime | None = None


@dataclass(slots=True)
class CrawlStats:
    """Live telemetry counters for an active or completed crawl run."""

    run_id: str
    started_at: datetime = field(default_factory=utc_now)
    pages_fetched: int = 0
    pages_failed: int = 0
    pages_skipped_policy: int = 0
    pages_skipped_duplicate: int = 0
    links_discovered: int = 0
    circuits_rotated: int = 0
    bytes_downloaded: int = 0
    active_workers: int = 0
    queue_pending: int = 0
    last_url: str = ""
    last_status: str = ""
