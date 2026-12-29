"""Multi-node Tor SOCKS5h pool with EWMA latency routing and rate-limited NEWNYM rotation."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

import aiohttp
import structlog
from aiohttp_socks import ProxyConnector, ProxyType

from toroloco.config.settings import CrawlerSettings, TorNodeConfig, TorSettings
from toroloco.tor.control import BootstrapStatus, TorControlClient, TorControlError

logger = structlog.get_logger(__name__)


@dataclass
class TorNodeHealthReport:
    """Diagnostic snapshot for a single Tor node."""

    name: str
    socks_url: str
    control_endpoint: str
    reachable: bool
    tor_version: str | None = None
    bootstrap_progress: int = 0
    bootstrap_summary: str = ""
    built_circuits: int = 0
    ewma_latency_ms: float = 0.0
    total_requests: int = 0
    total_rotations: int = 0
    error: str | None = None


@dataclass
class TorNodeState:
    """Mutable runtime state for one Tor daemon in the pool."""

    config: TorNodeConfig
    session: aiohttp.ClientSession | None = None
    healthy: bool = True
    ewma_latency_ms: float = 1000.0
    total_requests: int = 0
    requests_since_rotation: int = 0
    total_rotations: int = 0
    consecutive_errors: int = 0
    last_newnym_monotonic: float = 0.0
    tor_version: str | None = None
    bootstrap: BootstrapStatus | None = None
    rotate_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class TorPool:
    """Manages a pool of Tor SOCKS5h nodes with health checks and circuit rotation."""

    def __init__(
        self,
        tor_settings: TorSettings,
        crawler_settings: CrawlerSettings,
    ) -> None:
        self.tor_settings = tor_settings
        self.crawler_settings = crawler_settings
        self._nodes: list[TorNodeState] = [
            TorNodeState(config=node_cfg) for node_cfg in tor_settings.nodes
        ]
        self._rr_cursor = 0
        self._closed = False

    @property
    def nodes(self) -> list[TorNodeState]:
        return self._nodes

    def _create_session(self, node_cfg: TorNodeConfig) -> aiohttp.ClientSession:
        """Build an aiohttp ClientSession strictly bound to SOCKS5 with remote DNS (rdns=True)."""
        socks_url = node_cfg.socks_url
        if not socks_url.startswith("socks5h://"):
            raise ValueError(f"Refusing non-socks5h proxy URL to prevent DNS leaks: {socks_url}")

        # python-socks uses ProxyType.SOCKS5 + rdns=True (it rejects the 'socks5h://' URL scheme)
        connector = ProxyConnector(
            proxy_type=ProxyType.SOCKS5,
            host=node_cfg.socks_host,
            port=node_cfg.socks_port,
            rdns=True,
            limit=max(4, self.crawler_settings.max_concurrency),
        )
        timeout = aiohttp.ClientTimeout(
            total=self.crawler_settings.request_timeout_seconds,
            sock_connect=self.crawler_settings.connect_timeout_seconds,
            sock_read=self.crawler_settings.request_timeout_seconds,
        )
        headers = {
            "User-Agent": self.crawler_settings.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,text/plain;q=0.8",
            "Accept-Language": "en-US,en;q=0.5",
            "DNT": "1",
        }
        return aiohttp.ClientSession(
            connector=connector,
            timeout=timeout,
            headers=headers,
            cookie_jar=aiohttp.DummyCookieJar(),  # Never persist tracking cookies across crawls
            auto_decompress=True,
        )

    async def start(self) -> None:
        """Initialize HTTP sessions for all Tor nodes and optionally verify bootstrap health."""
        for node in self._nodes:
            if node.session is None or node.session.closed:
                node.session = self._create_session(node.config)

        if self.tor_settings.verify_on_startup:
            reports = await self.check_all_nodes()
            ready_count = sum(1 for r in reports if r.reachable and r.bootstrap_progress >= 100)
            if ready_count == 0:
                details = "; ".join(
                    f"{r.name}: {r.error or f'bootstrap {r.bootstrap_progress}%'}" for r in reports
                )
                raise TorControlError(
                    f"No healthy bootstrapped Tor nodes available ({details}). "
                    "Start Tor via `docker compose up -d tor-1` or check Tor ControlPort config."
                )

    async def close(self) -> None:
        """Close all underlying aiohttp sessions and SOCKS connectors."""
        if self._closed:
            return
        self._closed = True
        for node in self._nodes:
            if node.session is not None and not node.session.closed:
                await node.session.close()
                node.session = None

    async def check_node(self, node: TorNodeState) -> TorNodeHealthReport:
        """Probe a Tor node via ControlPort to inspect version, bootstrap phase, and circuits."""
        cfg = node.config
        report = TorNodeHealthReport(
            name=cfg.name,
            socks_url=cfg.socks_url,
            control_endpoint=f"{cfg.control_host}:{cfg.control_port}",
            reachable=False,
            ewma_latency_ms=node.ewma_latency_ms,
            total_requests=node.total_requests,
            total_rotations=node.total_rotations,
        )
        try:
            async with TorControlClient(
                host=cfg.control_host,
                port=cfg.control_port,
                password=cfg.control_password,
                cookie_path=cfg.control_cookie_path,
                timeout=self.tor_settings.control_timeout_seconds,
            ) as ctl:
                version = await ctl.get_version()
                bootstrap = await ctl.get_bootstrap_status()
                circuits = await ctl.get_built_circuit_count()

            node.tor_version = version
            node.bootstrap = bootstrap
            node.healthy = bootstrap.is_ready
            report.reachable = True
            report.tor_version = version
            report.bootstrap_progress = bootstrap.progress
            report.bootstrap_summary = bootstrap.summary
            report.built_circuits = circuits
        except TorControlError as exc:
            node.healthy = False
            report.error = str(exc)
            logger.warning("tor_node_check_failed", node=cfg.name, error=str(exc))
        return report

    async def check_all_nodes(self) -> list[TorNodeHealthReport]:
        """Run health diagnostics concurrently across every configured Tor node."""
        return list(await asyncio.gather(*(self.check_node(node) for node in self._nodes)))

    def select_node(self) -> TorNodeState:
        """Select the best Tor node using health + EWMA latency with round-robin fairness."""
        healthy_nodes = [n for n in self._nodes if n.healthy]
        candidates = healthy_nodes if healthy_nodes else self._nodes

        # Rotate cursor first for fair tie-breaking, then prefer lowest EWMA latency
        offset = self._rr_cursor % len(candidates)
        self._rr_cursor += 1
        ordered = candidates[offset:] + candidates[:offset]
        return min(ordered, key=lambda n: (n.consecutive_errors, n.ewma_latency_ms))

    async def record_outcome(
        self,
        node: TorNodeState,
        elapsed_ms: float,
        status_code: int | None,
        failed: bool,
    ) -> bool:
        """Update latency/error stats and rotate circuit via NEWNYM when policy triggers.

        Returns True if a NEWNYM rotation was executed.
        """
        node.total_requests += 1
        node.requests_since_rotation += 1

        if failed:
            node.consecutive_errors += 1
        else:
            node.consecutive_errors = 0
            # Exponentially weighted moving average (alpha = 0.25)
            node.ewma_latency_ms = 0.25 * elapsed_ms + 0.75 * node.ewma_latency_ms

        rotate_reason: str | None = None
        if (
            self.tor_settings.rotate_every_n_requests > 0
            and node.requests_since_rotation >= self.tor_settings.rotate_every_n_requests
        ):
            rotate_reason = f"request_threshold:{node.requests_since_rotation}"
        elif status_code is not None and status_code in self.tor_settings.rotate_on_status_codes:
            rotate_reason = f"status_code:{status_code}"

        if rotate_reason is not None:
            return await self.rotate_circuit(node, reason=rotate_reason)
        return False

    async def rotate_circuit(self, node: TorNodeState, reason: str = "manual") -> bool:
        """Send SIGNAL NEWNYM to a Tor node while enforcing Tor's 10s rate limit."""
        async with node.rotate_lock:
            now = time.monotonic()
            elapsed_since_last = now - node.last_newnym_monotonic
            if (
                node.last_newnym_monotonic > 0.0
                and elapsed_since_last < self.tor_settings.newnym_min_interval_seconds
            ):
                logger.debug(
                    "tor_newnym_throttled",
                    node=node.config.name,
                    reason=reason,
                    wait_remaining=round(
                        self.tor_settings.newnym_min_interval_seconds - elapsed_since_last, 2
                    ),
                )
                return False

            try:
                async with TorControlClient(
                    host=node.config.control_host,
                    port=node.config.control_port,
                    password=node.config.control_password,
                    cookie_path=node.config.control_cookie_path,
                    timeout=self.tor_settings.control_timeout_seconds,
                ) as ctl:
                    await ctl.signal_newnym()

                node.last_newnym_monotonic = time.monotonic()
                node.requests_since_rotation = 0
                node.total_rotations += 1
                logger.info(
                    "tor_circuit_rotated",
                    node=node.config.name,
                    reason=reason,
                    total_rotations=node.total_rotations,
                )
                return True
            except TorControlError as exc:
                logger.warning(
                    "tor_circuit_rotation_failed",
                    node=node.config.name,
                    reason=reason,
                    error=str(exc),
                )
                return False

    def snapshot(self) -> list[dict[str, Any]]:
        """Return lightweight status dicts for UI and metrics."""
        return [
            {
                "name": n.config.name,
                "socks_url": n.config.socks_url,
                "healthy": n.healthy,
                "ewma_latency_ms": round(n.ewma_latency_ms, 1),
                "total_requests": n.total_requests,
                "total_rotations": n.total_rotations,
                "consecutive_errors": n.consecutive_errors,
            }
            for n in self._nodes
        ]
