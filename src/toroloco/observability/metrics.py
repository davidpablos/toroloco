"""Isolated Prometheus telemetry registry for ToroLoco."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, start_http_server


class CrawlerMetrics:
    """Encapsulates Prometheus metrics in a dedicated CollectorRegistry."""

    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.pages_fetched = Counter(
            "toroloco_pages_fetched_total",
            "Total pages successfully fetched and parsed.",
            ["status_class"],
            registry=self.registry,
        )
        self.pages_failed = Counter(
            "toroloco_pages_failed_total",
            "Total fetch failures after retries.",
            ["reason"],
            registry=self.registry,
        )
        self.pages_skipped = Counter(
            "toroloco_pages_skipped_total",
            "Total URLs skipped due to policy, robots.txt, or blocklist.",
            ["reason"],
            registry=self.registry,
        )
        self.links_discovered = Counter(
            "toroloco_links_discovered_total",
            "Total new URLs enqueued into the frontier.",
            registry=self.registry,
        )
        self.circuits_rotated = Counter(
            "toroloco_circuits_rotated_total",
            "Total Tor SIGNAL NEWNYM rotations executed.",
            registry=self.registry,
        )
        self.bytes_downloaded = Counter(
            "toroloco_bytes_downloaded_total",
            "Total response payload bytes downloaded over Tor.",
            registry=self.registry,
        )
        self.fetch_duration = Histogram(
            "toroloco_fetch_duration_seconds",
            "End-to-end HTTP fetch latency over Tor.",
            buckets=(0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 20.0, 35.0, 60.0),
            registry=self.registry,
        )
        self.active_workers = Gauge(
            "toroloco_active_workers",
            "Currently executing crawler worker coroutines.",
            registry=self.registry,
        )
        self.frontier_pending = Gauge(
            "toroloco_frontier_pending",
            "Pending and in-progress URLs in the persistent frontier.",
            registry=self.registry,
        )

    def start_server(self, port: int) -> None:
        """Expose /metrics on the requested port if port > 0."""
        if port > 0:
            start_http_server(port, registry=self.registry)
