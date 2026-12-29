"""Tor-routed streaming HTTP fetcher with hop-by-hop redirect validation and size caps."""

from __future__ import annotations

import asyncio
import random
import time
from typing import Protocol

import aiohttp
import structlog
from aiohttp_socks import (
    ProxyConnectionError as AioProxyConnectionError,
)
from aiohttp_socks import (
    ProxyError as AioProxyError,
)
from aiohttp_socks import (
    ProxyTimeoutError as AioProxyTimeoutError,
)
from python_socks import ProxyConnectionError, ProxyError, ProxyTimeoutError

from toroloco.config.settings import CrawlerSettings
from toroloco.models import FetchResult
from toroloco.safety.url_policy import UrlSafetyPolicy, canonicalize_url
from toroloco.tor.pool import TorNodeState, TorPool

logger = structlog.get_logger(__name__)

_CHUNK_SIZE = 16 * 1024
_RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})


class Fetcher(Protocol):
    """Protocol allowing clean dependency injection in tests and custom transports."""

    async def fetch(self, url: str, depth: int = 0) -> FetchResult: ...

    async def fetch_robots(self, robots_url: str) -> tuple[int | None, str | None]: ...


class TorHttpFetcher:
    """Performs HTTP GET requests strictly through TorPool socks5h sessions."""

    def __init__(
        self,
        tor_pool: TorPool,
        policy: UrlSafetyPolicy,
        settings: CrawlerSettings,
    ) -> None:
        self.tor_pool = tor_pool
        self.policy = policy
        self.settings = settings
        self.circuits_rotated: int = 0

    async def fetch(self, url: str, depth: int = 0) -> FetchResult:
        """Fetch a URL over Tor with retries, redirect validation, and streaming byte caps."""
        last_result: FetchResult | None = None

        for attempt in range(self.settings.max_retries + 1):
            node = self.tor_pool.select_node()
            result = await self._fetch_once(node=node, url=url, depth=depth)
            last_result = result

            # Update Tor pool stats & auto-rotate circuit if triggered
            failed = not result.ok or (result.status_code is not None and result.status_code >= 500)
            rotated = await self.tor_pool.record_outcome(
                node=node,
                elapsed_ms=result.elapsed_ms,
                status_code=result.status_code,
                failed=failed,
            )
            if rotated:
                self.circuits_rotated += 1

            # Do not retry policy aborts or non-transient HTTP responses
            if result.aborted_reason is not None:
                return result
            if result.error is None and result.status_code not in _RETRYABLE_STATUS_CODES:
                return result

            if attempt < self.settings.max_retries:
                backoff = self.settings.retry_backoff_base * (2**attempt) + random.uniform(0.1, 0.8)  # noqa: S311
                logger.debug(
                    "fetch_retry_scheduled",
                    url=url,
                    attempt=attempt + 1,
                    backoff_seconds=round(backoff, 2),
                    error=result.error,
                    status_code=result.status_code,
                )
                await asyncio.sleep(backoff)

        assert last_result is not None
        return last_result

    async def _fetch_once(self, node: TorNodeState, url: str, depth: int) -> FetchResult:
        if node.session is None or node.session.closed:
            return FetchResult(
                requested_url=url,
                final_url=url,
                tor_node_name=node.config.name,
                error="tor_session_not_initialized",
            )

        current_url = url
        redirect_chain: list[str] = []
        started = time.perf_counter()

        for hop in range(self.settings.max_redirects + 1):
            try:
                async with node.session.get(current_url, allow_redirects=False) as resp:
                    ttfb_ms = (time.perf_counter() - started) * 1000.0
                    status = resp.status
                    headers = dict(resp.headers)

                    # Handle HTTP redirects manually so every target hop is validated
                    if status in {301, 302, 303, 307, 308}:
                        location = resp.headers.get("Location")
                        if not location:
                            return FetchResult(
                                requested_url=url,
                                final_url=current_url,
                                status_code=status,
                                headers=headers,
                                elapsed_ms=(time.perf_counter() - started) * 1000.0,
                                ttfb_ms=ttfb_ms,
                                redirect_chain=redirect_chain,
                                tor_node_name=node.config.name,
                                aborted_reason="redirect_missing_location",
                            )
                        if hop >= self.settings.max_redirects:
                            return FetchResult(
                                requested_url=url,
                                final_url=current_url,
                                status_code=status,
                                headers=headers,
                                elapsed_ms=(time.perf_counter() - started) * 1000.0,
                                ttfb_ms=ttfb_ms,
                                redirect_chain=redirect_chain,
                                tor_node_name=node.config.name,
                                aborted_reason="max_redirects_exceeded",
                            )
                        resolved = canonicalize_url(location, base_url=current_url)
                        if resolved is None:
                            return FetchResult(
                                requested_url=url,
                                final_url=current_url,
                                status_code=status,
                                headers=headers,
                                elapsed_ms=(time.perf_counter() - started) * 1000.0,
                                ttfb_ms=ttfb_ms,
                                redirect_chain=redirect_chain,
                                tor_node_name=node.config.name,
                                aborted_reason="redirect_invalid_url",
                            )
                        allowed, canonical_next, reason = self.policy.check_url(
                            resolved, depth=depth
                        )
                        if not allowed or canonical_next is None:
                            return FetchResult(
                                requested_url=url,
                                final_url=resolved,
                                status_code=status,
                                headers=headers,
                                elapsed_ms=(time.perf_counter() - started) * 1000.0,
                                ttfb_ms=ttfb_ms,
                                redirect_chain=redirect_chain,
                                tor_node_name=node.config.name,
                                aborted_reason=f"redirect_blocked:{reason}",
                            )
                        if canonical_next in redirect_chain or canonical_next == current_url:
                            return FetchResult(
                                requested_url=url,
                                final_url=canonical_next,
                                status_code=status,
                                headers=headers,
                                elapsed_ms=(time.perf_counter() - started) * 1000.0,
                                ttfb_ms=ttfb_ms,
                                redirect_chain=redirect_chain,
                                tor_node_name=node.config.name,
                                aborted_reason="redirect_loop_detected",
                            )
                        redirect_chain.append(current_url)
                        current_url = canonical_next
                        continue

                    content_type = resp.headers.get("Content-Type")
                    if status == 200 and not self.policy.is_content_type_allowed(content_type):
                        return FetchResult(
                            requested_url=url,
                            final_url=current_url,
                            status_code=status,
                            content_type=content_type,
                            headers=headers,
                            elapsed_ms=(time.perf_counter() - started) * 1000.0,
                            ttfb_ms=ttfb_ms,
                            redirect_chain=redirect_chain,
                            tor_node_name=node.config.name,
                            aborted_reason=f"disallowed_content_type:{content_type}",
                        )

                    # Reject oversized declared Content-Length before streaming
                    cl_header = resp.headers.get("Content-Length")
                    if (
                        cl_header
                        and cl_header.isdigit()
                        and int(cl_header) > self.settings.max_response_bytes
                    ):
                        return FetchResult(
                            requested_url=url,
                            final_url=current_url,
                            status_code=status,
                            content_type=content_type,
                            content_length=int(cl_header),
                            headers=headers,
                            elapsed_ms=(time.perf_counter() - started) * 1000.0,
                            ttfb_ms=ttfb_ms,
                            redirect_chain=redirect_chain,
                            tor_node_name=node.config.name,
                            aborted_reason="response_exceeds_max_bytes",
                        )

                    # Stream body up to hard byte cap
                    chunks: list[bytes] = []
                    total_bytes = 0
                    async for chunk in resp.content.iter_chunked(_CHUNK_SIZE):
                        total_bytes += len(chunk)
                        if total_bytes > self.settings.max_response_bytes:
                            return FetchResult(
                                requested_url=url,
                                final_url=current_url,
                                status_code=status,
                                content_type=content_type,
                                content_length=total_bytes,
                                headers=headers,
                                elapsed_ms=(time.perf_counter() - started) * 1000.0,
                                ttfb_ms=ttfb_ms,
                                redirect_chain=redirect_chain,
                                tor_node_name=node.config.name,
                                aborted_reason="response_stream_exceeded_max_bytes",
                            )
                        chunks.append(chunk)

                    body = b"".join(chunks)
                    return FetchResult(
                        requested_url=url,
                        final_url=current_url,
                        status_code=status,
                        content_type=content_type,
                        content_length=len(body),
                        elapsed_ms=(time.perf_counter() - started) * 1000.0,
                        ttfb_ms=ttfb_ms,
                        headers=headers,
                        body=body,
                        redirect_chain=redirect_chain,
                        tor_node_name=node.config.name,
                    )

            except (TimeoutError, ProxyTimeoutError, AioProxyTimeoutError):
                return FetchResult(
                    requested_url=url,
                    final_url=current_url,
                    elapsed_ms=(time.perf_counter() - started) * 1000.0,
                    redirect_chain=redirect_chain,
                    tor_node_name=node.config.name,
                    error="timeout",
                )
            except (
                ProxyError,
                ProxyConnectionError,
                AioProxyError,
                AioProxyConnectionError,
            ) as exc:
                return FetchResult(
                    requested_url=url,
                    final_url=current_url,
                    elapsed_ms=(time.perf_counter() - started) * 1000.0,
                    redirect_chain=redirect_chain,
                    tor_node_name=node.config.name,
                    error=f"tor_proxy_error:{exc}",
                )
            except aiohttp.ClientError as exc:
                return FetchResult(
                    requested_url=url,
                    final_url=current_url,
                    elapsed_ms=(time.perf_counter() - started) * 1000.0,
                    redirect_chain=redirect_chain,
                    tor_node_name=node.config.name,
                    error=f"client_error:{type(exc).__name__}:{exc}",
                )
            except OSError as exc:
                return FetchResult(
                    requested_url=url,
                    final_url=current_url,
                    elapsed_ms=(time.perf_counter() - started) * 1000.0,
                    redirect_chain=redirect_chain,
                    tor_node_name=node.config.name,
                    error=f"os_error:{exc}",
                )

        return FetchResult(
            requested_url=url,
            final_url=current_url,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            redirect_chain=redirect_chain,
            tor_node_name=node.config.name,
            aborted_reason="max_redirects_exceeded",
        )

    async def fetch_robots(self, robots_url: str) -> tuple[int | None, str | None]:
        """Fetch /robots.txt strictly through Tor with a 128 KiB safety cap."""
        node = self.tor_pool.select_node()
        if node.session is None or node.session.closed:
            return None, None
        try:
            async with node.session.get(robots_url, allow_redirects=True) as resp:
                raw = await resp.content.read(128 * 1024)
                return resp.status, raw.decode("utf-8", errors="replace")
        except (
            TimeoutError,
            ProxyTimeoutError,
            AioProxyTimeoutError,
            ProxyError,
            AioProxyError,
            ProxyConnectionError,
            AioProxyConnectionError,
            aiohttp.ClientError,
            OSError,
        ):
            return None, None
