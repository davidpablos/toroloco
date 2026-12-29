"""In-memory CrawlRepository implementation for deterministic unit & integration testing."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any

from toroloco.config.settings import StorageMode
from toroloco.models import FrontierItem, FrontierStatus, HostHealth, ParsedPage, utc_now
from toroloco.safety.simhash import hamming_distance
from toroloco.safety.url_policy import extract_onion_root


class InMemoryCrawlRepository:
    """Thread/task-safe in-memory repository implementing the full CrawlRepository contract."""

    def __init__(self, storage_mode: StorageMode = StorageMode.METADATA_ONLY) -> None:
        self.storage_mode = storage_mode
        self._lock = asyncio.Lock()
        self._next_frontier_id = 1
        self._next_page_id = 1
        self._runs: dict[str, dict[str, Any]] = {}
        self._frontier: dict[int, FrontierItem] = {}
        self._frontier_by_canonical: dict[str, int] = {}
        self._frontier_next_attempt: dict[int, datetime] = {}
        self._frontier_errors: dict[int, str | None] = {}
        self._pages: dict[str, dict[str, Any]] = {}
        self._links: dict[tuple[str, str], dict[str, Any]] = {}
        self._hosts: dict[str, HostHealth] = {}
        self._host_last_claimed: dict[str, float] = {}
        self._seen_simhashes: list[int] = []

    async def initialize(self) -> None:
        async with self._lock:
            for item in self._frontier.values():
                if item.status == FrontierStatus.IN_PROGRESS:
                    item.status = FrontierStatus.PENDING

    async def close(self) -> None:
        return None

    async def start_run(self, run_id: str, scope_mode: str, storage_mode: str) -> None:
        async with self._lock:
            self._runs[run_id] = {
                "run_id": run_id,
                "started_at": utc_now().isoformat(),
                "finished_at": None,
                "scope_mode": scope_mode,
                "storage_mode": storage_mode,
                "pages_fetched": 0,
                "pages_failed": 0,
                "status": "running",
            }

    async def finish_run(
        self, run_id: str, pages_fetched: int, pages_failed: int, status: str = "completed"
    ) -> None:
        async with self._lock:
            if run_id in self._runs:
                self._runs[run_id].update(
                    {
                        "finished_at": utc_now().isoformat(),
                        "pages_fetched": pages_fetched,
                        "pages_failed": pages_failed,
                        "status": status,
                    }
                )

    async def enqueue_url(
        self,
        url: str,
        canonical_url: str,
        host: str,
        depth: int,
        priority: int = 0,
        discovered_from: str | None = None,
    ) -> bool:
        return (
            await self.enqueue_many([(url, canonical_url, host, depth, priority, discovered_from)])
            > 0
        )

    async def enqueue_many(self, items: list[tuple[str, str, str, int, int, str | None]]) -> int:
        inserted = 0
        now = utc_now()
        async with self._lock:
            for url, canonical_url, host, depth, priority, discovered_from in items:
                if canonical_url in self._frontier_by_canonical:
                    continue
                fid = self._next_frontier_id
                self._next_frontier_id += 1
                item = FrontierItem(
                    id=fid,
                    url=url,
                    canonical_url=canonical_url,
                    host=host,
                    depth=depth,
                    priority=priority,
                    discovered_from=discovered_from,
                    status=FrontierStatus.PENDING,
                )
                self._frontier[fid] = item
                self._frontier_by_canonical[canonical_url] = fid
                self._frontier_next_attempt[fid] = now
                inserted += 1
        return inserted

    def _root_host_success_count_locked(self, host: str) -> int:
        root = extract_onion_root(host)
        if root is None:
            return self._hosts[host].success_count if host in self._hosts else 0
        return sum(
            h.success_count
            for name, h in self._hosts.items()
            if name == root or name.endswith(f".{root}")
        )

    async def claim_next(
        self, busy_or_cooled_hosts: set[str], max_pages_per_host: int = 0
    ) -> FrontierItem | None:
        now = utc_now()
        async with self._lock:
            candidates = [
                item
                for item in self._frontier.values()
                if item.status == FrontierStatus.PENDING
                and self._frontier_next_attempt.get(item.id, now) <= now
                and item.host not in busy_or_cooled_hosts
                and not self._is_host_cooled_locked(item.host, now)
                and (
                    max_pages_per_host <= 0
                    or self._root_host_success_count_locked(item.host) < max_pages_per_host
                )
            ]
            if not candidates:
                return None

            chosen = min(
                candidates,
                key=lambda item: (
                    -item.priority,
                    item.depth,
                    self._host_last_claimed.get(item.host, 0.0),
                    item.id,
                ),
            )
            chosen.status = FrontierStatus.IN_PROGRESS
            self._host_last_claimed[chosen.host] = now.timestamp()
            return chosen

    def _is_host_cooled_locked(self, host: str, now: datetime) -> bool:
        health = self._hosts.get(host)
        return (
            health is not None and health.cooldown_until is not None and health.cooldown_until > now
        )

    async def mark_frontier_status(
        self, item_id: int, status: FrontierStatus, error_reason: str | None = None
    ) -> None:
        async with self._lock:
            if item_id in self._frontier:
                self._frontier[item_id].status = status
                self._frontier_errors[item_id] = error_reason

    async def requeue_frontier_item(
        self, item_id: int, retries: int, delay_seconds: float, error_reason: str
    ) -> None:
        async with self._lock:
            if item_id in self._frontier:
                self._frontier[item_id].status = FrontierStatus.PENDING
                self._frontier[item_id].retries = retries
                self._frontier_errors[item_id] = error_reason
                self._frontier_next_attempt[item_id] = utc_now() + timedelta(seconds=delay_seconds)

    async def pending_count(self) -> int:
        async with self._lock:
            return sum(
                1
                for item in self._frontier.values()
                if item.status in {FrontierStatus.PENDING, FrontierStatus.IN_PROGRESS}
            )

    def is_near_duplicate(self, simhash: int | None, threshold: int) -> bool:
        if simhash is None or simhash == 0:
            return False
        return any(
            hamming_distance(simhash, existing) <= threshold for existing in self._seen_simhashes
        )

    async def save_page(self, run_id: str, page: ParsedPage) -> None:
        stored_text = (
            page.text_content if self.storage_mode == StorageMode.TEXT_AND_METADATA else None
        )
        async with self._lock:
            existing = self._pages.get(page.canonical_url)
            page_id = int(existing["id"]) if existing else self._next_page_id
            if not existing:
                self._next_page_id += 1
            self._pages[page.canonical_url] = {
                "id": page_id,
                "run_id": run_id,
                "url": page.url,
                "canonical_url": page.canonical_url,
                "host": page.host,
                "status_code": page.status_code,
                "content_type": page.content_type,
                "content_length": page.content_length,
                "elapsed_ms": page.elapsed_ms,
                "ttfb_ms": page.ttfb_ms,
                "tor_node_name": page.tor_node_name,
                "title": page.title,
                "meta_description": page.meta_description,
                "language": page.language,
                "headings": list(page.headings),
                "text_content": stored_text,
                "content_sha256": page.content_sha256,
                "simhash": page.simhash,
                "is_near_duplicate": page.is_near_duplicate,
                "server_header": page.server_header,
                "powered_by_header": page.powered_by_header,
                "onion_location": page.onion_location,
                "redirect_chain": list(page.redirect_chain),
                "fetched_at": page.fetched_at.isoformat(),
            }
            for link in page.links:
                key = (page.canonical_url, link.canonical_url)
                if key not in self._links:
                    self._links[key] = {
                        "source_canonical_url": page.canonical_url,
                        "source_host": page.host,
                        "target_canonical_url": link.canonical_url,
                        "target_host": link.target_host,
                        "anchor_text": link.anchor_text[:200],
                        "rel": link.rel[:100],
                        "link_type": link.link_type.value,
                        "discovered_at": page.fetched_at.isoformat(),
                    }
            if page.simhash is not None and page.simhash != 0:
                self._seen_simhashes.append(page.simhash)

    async def record_host_outcome(
        self,
        host: str,
        success: bool,
        elapsed_ms: float,
        status_code: int | None,
        failure_threshold: int,
        cooldown_seconds: float,
    ) -> HostHealth:
        now = utc_now()
        async with self._lock:
            health = self._hosts.get(host) or HostHealth(host=host)
            health.total_requests += 1
            if success:
                health.success_count += 1
                health.consecutive_failures = 0
                health.cooldown_until = None
                health.avg_latency_ms = (
                    elapsed_ms
                    if health.avg_latency_ms <= 0.0
                    else (0.3 * elapsed_ms + 0.7 * health.avg_latency_ms)
                )
            else:
                health.error_count += 1
                health.consecutive_failures += 1
                if health.consecutive_failures >= failure_threshold:
                    health.cooldown_until = now + timedelta(seconds=cooldown_seconds)
            health.last_status_code = status_code
            health.last_seen_at = now
            self._hosts[host] = health
            return health

    async def get_summary_stats(self) -> dict[str, Any]:
        async with self._lock:
            pages = list(self._pages.values())
            avg_ms = (
                round(sum(float(p["elapsed_ms"]) for p in pages) / len(pages), 1) if pages else 0.0
            )
            host_buckets: dict[str, list[float]] = {}
            for p in pages:
                host_buckets.setdefault(str(p["host"]), []).append(float(p["elapsed_ms"]))
            top_hosts_raw: list[dict[str, Any]] = [
                {
                    "host": h,
                    "page_count": len(lats),
                    "avg_ms": round(sum(lats) / len(lats), 1),
                }
                for h, lats in host_buckets.items()
            ]
            top_hosts = sorted(
                top_hosts_raw,
                key=lambda r: int(r["page_count"]),
                reverse=True,
            )[:10]

            return {
                "pages_total": len(pages),
                "pages_near_duplicate": sum(1 for p in pages if p["is_near_duplicate"]),
                "links_total": len(self._links),
                "hosts_total": len(self._hosts),
                "frontier_pending": sum(
                    1 for f in self._frontier.values() if f.status == FrontierStatus.PENDING
                ),
                "frontier_done": sum(
                    1 for f in self._frontier.values() if f.status == FrontierStatus.DONE
                ),
                "frontier_failed": sum(
                    1 for f in self._frontier.values() if f.status == FrontierStatus.FAILED
                ),
                "frontier_skipped": sum(
                    1 for f in self._frontier.values() if f.status == FrontierStatus.SKIPPED
                ),
                "runs_total": len(self._runs),
                "avg_elapsed_ms": avg_ms,
                "top_hosts": top_hosts,
            }

    async def search_pages(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        terms = [t.lower() for t in query.split() if t.strip()]
        async with self._lock:
            matches: list[dict[str, Any]] = []
            for p in self._pages.values():
                haystack = " ".join(
                    str(p.get(k) or "") for k in ("title", "meta_description", "text_content")
                ).lower()
                score = sum(haystack.count(term) for term in terms)
                if score > 0:
                    matches.append(
                        {
                            "id": p["id"],
                            "canonical_url": p["canonical_url"],
                            "host": p["host"],
                            "title": p["title"],
                            "meta_description": p["meta_description"],
                            "language": p["language"],
                            "status_code": p["status_code"],
                            "elapsed_ms": p["elapsed_ms"],
                            "fetched_at": p["fetched_at"],
                            "rank": float(score),
                        }
                    )
            matches.sort(key=lambda m: float(m["rank"]), reverse=True)
            return matches[:limit]

    async def list_pages(
        self,
        host: str | None = None,
        status_code: int | None = None,
        language: str | None = None,
        near_duplicate: bool | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        async with self._lock:
            filtered = list(self._pages.values())
            if host:
                target = host.lower().strip()
                filtered = [p for p in filtered if p["host"] == target]
            if status_code is not None:
                filtered = [p for p in filtered if p["status_code"] == status_code]
            if language:
                filtered = [p for p in filtered if p["language"] == language]
            if near_duplicate is not None:
                filtered = [p for p in filtered if bool(p["is_near_duplicate"]) is near_duplicate]
            filtered.sort(key=lambda p: (str(p["fetched_at"]), int(p["id"])), reverse=True)
            total = len(filtered)
            return [dict(p) for p in filtered[offset : offset + limit]], total

    async def get_page_detail(self, page_id: int) -> dict[str, Any] | None:
        async with self._lock:
            page = next((p for p in self._pages.values() if int(p["id"]) == page_id), None)
            if page is None:
                return None
            detail = dict(page)
            canonical = str(page["canonical_url"])
            detail["outbound_links"] = [
                dict(link)
                for link in self._links.values()
                if link["source_canonical_url"] == canonical
            ]
            detail["inbound_links"] = [
                dict(link)
                for link in self._links.values()
                if link["target_canonical_url"] == canonical
            ]
            return detail

    async def list_hosts(
        self, limit: int = 50, offset: int = 0, min_requests: int = 0
    ) -> list[dict[str, Any]]:
        async with self._lock:
            page_counts: dict[str, int] = {}
            for p in self._pages.values():
                h = str(p["host"])
                page_counts[h] = page_counts.get(h, 0) + 1
            referring: dict[str, set[str]] = {}
            for link in self._links.values():
                if link["source_host"] != link["target_host"]:
                    referring.setdefault(str(link["target_host"]), set()).add(
                        str(link["source_host"])
                    )
            rows: list[dict[str, Any]] = []
            for health in self._hosts.values():
                if health.total_requests < min_requests:
                    continue
                uptime = (
                    round(100.0 * health.success_count / health.total_requests, 1)
                    if health.total_requests > 0
                    else 0.0
                )
                rows.append(
                    {
                        "host": health.host,
                        "total_requests": health.total_requests,
                        "success_count": health.success_count,
                        "error_count": health.error_count,
                        "consecutive_failures": health.consecutive_failures,
                        "avg_latency_ms": round(health.avg_latency_ms, 1),
                        "last_status_code": health.last_status_code,
                        "cooldown_until": (
                            health.cooldown_until.isoformat() if health.cooldown_until else None
                        ),
                        "last_seen_at": (
                            health.last_seen_at.isoformat() if health.last_seen_at else None
                        ),
                        "page_count": page_counts.get(health.host, 0),
                        "referring_hosts": len(referring.get(health.host, set())),
                        "uptime_pct": uptime,
                    }
                )
            rows.sort(
                key=lambda r: (
                    int(r["referring_hosts"]),
                    int(r["page_count"]),
                    int(r["total_requests"]),
                ),
                reverse=True,
            )
            return rows[offset : offset + limit]

    async def get_host_detail(self, host: str) -> dict[str, Any] | None:
        clean = host.lower().strip()
        pages, total_pages = await self.list_pages(host=clean, limit=50, offset=0)
        async with self._lock:
            health = self._hosts.get(clean)
            if health is None and total_pages == 0:
                return None

            in_counts: dict[str, int] = {}
            out_counts: dict[tuple[str, str], int] = {}
            for link in self._links.values():
                src, dst = str(link["source_host"]), str(link["target_host"])
                if dst == clean and src != clean:
                    in_counts[src] = in_counts.get(src, 0) + 1
                if src == clean and dst != clean:
                    key = (dst, str(link["link_type"]))
                    out_counts[key] = out_counts.get(key, 0) + 1

            host_hashes = {
                str(p["content_sha256"])
                for p in self._pages.values()
                if p["host"] == clean and p.get("content_sha256")
            }
            mirrors = sorted(
                {
                    str(p["host"])
                    for p in self._pages.values()
                    if p["host"] != clean and str(p.get("content_sha256") or "") in host_hashes
                }
            )
            total_req = health.total_requests if health else 0
            success_cnt = health.success_count if health else 0
            return {
                "host": clean,
                "total_requests": total_req,
                "success_count": success_cnt,
                "error_count": health.error_count if health else 0,
                "consecutive_failures": health.consecutive_failures if health else 0,
                "avg_latency_ms": round(health.avg_latency_ms, 1) if health else 0.0,
                "uptime_pct": round(100.0 * success_cnt / total_req, 1) if total_req > 0 else 0.0,
                "last_status_code": health.last_status_code if health else None,
                "cooldown_until": (
                    health.cooldown_until.isoformat() if health and health.cooldown_until else None
                ),
                "last_seen_at": (
                    health.last_seen_at.isoformat() if health and health.last_seen_at else None
                ),
                "total_pages": total_pages,
                "pages": pages,
                "inbound_hosts": [
                    {"host": h, "link_count": c}
                    for h, c in sorted(in_counts.items(), key=lambda kv: kv[1], reverse=True)
                ],
                "outbound_hosts": [
                    {"host": h, "link_type": lt, "link_count": c}
                    for (h, lt), c in sorted(out_counts.items(), key=lambda kv: kv[1], reverse=True)
                ],
                "mirror_hosts": mirrors,
            }

    async def get_host_graph(
        self, limit_edges: int = 250, link_type: str | None = None
    ) -> dict[str, Any]:
        async with self._lock:
            weights: dict[tuple[str, str, str], int] = {}
            for link in self._links.values():
                src, dst, lt = (
                    str(link["source_host"]),
                    str(link["target_host"]),
                    str(link["link_type"]),
                )
                if src == dst:
                    continue
                if link_type and lt != link_type:
                    continue
                weights[(src, dst, lt)] = weights.get((src, dst, lt), 0) + 1

            ranked = sorted(weights.items(), key=lambda kv: kv[1], reverse=True)[:limit_edges]
            node_set: set[str] = set()
            edges: list[dict[str, Any]] = []
            for (src, dst, lt), w in ranked:
                node_set.add(src)
                node_set.add(dst)
                edges.append({"source": src, "target": dst, "link_type": lt, "weight": w})

            page_counts: dict[str, int] = {}
            for p in self._pages.values():
                h = str(p["host"])
                page_counts[h] = page_counts.get(h, 0) + 1

            nodes = [
                {
                    "id": h,
                    "is_onion": h.endswith(".onion"),
                    "avg_latency_ms": round(self._hosts[h].avg_latency_ms, 1)
                    if h in self._hosts
                    else 0.0,
                    "page_count": page_counts.get(h, 0),
                }
                for h in sorted(node_set)
            ]
            return {"nodes": nodes, "edges": edges}

    async def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        async with self._lock:
            runs = sorted(self._runs.values(), key=lambda r: str(r["started_at"]), reverse=True)
            return [dict(r) for r in runs[:limit]]

    async def list_frontier(
        self, status: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        async with self._lock:
            items = list(self._frontier.values())
            if status:
                items = [f for f in items if f.status.value == status]
            items.sort(key=lambda f: f.id, reverse=True)
            return [
                {
                    "id": f.id,
                    "canonical_url": f.canonical_url,
                    "host": f.host,
                    "depth": f.depth,
                    "priority": f.priority,
                    "status": f.status.value,
                    "retries": f.retries,
                    "error_reason": self._frontier_errors.get(f.id),
                    "updated_at": utc_now().isoformat(),
                }
                for f in items[:limit]
            ]

    async def fetch_all_pages(self) -> list[dict[str, Any]]:
        async with self._lock:
            return [dict(p) for p in self._pages.values()]

    async def fetch_all_links(self) -> list[dict[str, Any]]:
        async with self._lock:
            return [dict(link) for link in self._links.values()]

    async def fetch_all_hosts(self) -> list[dict[str, Any]]:
        async with self._lock:
            return [
                {
                    "host": h.host,
                    "total_requests": h.total_requests,
                    "success_count": h.success_count,
                    "error_count": h.error_count,
                    "consecutive_failures": h.consecutive_failures,
                    "avg_latency_ms": h.avg_latency_ms,
                    "last_status_code": h.last_status_code,
                    "cooldown_until": h.cooldown_until.isoformat() if h.cooldown_until else None,
                    "last_seen_at": h.last_seen_at.isoformat() if h.last_seen_at else None,
                }
                for h in self._hosts.values()
            ]

    async def get_active_cooldown_hosts(self) -> set[str]:
        now = utc_now()
        async with self._lock:
            return {
                h.host
                for h in self._hosts.values()
                if h.cooldown_until is not None and h.cooldown_until > now
            }
