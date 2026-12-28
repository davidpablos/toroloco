"""Storage exporters (JSONL, CSV, GraphML, Graphviz DOT) for crawl analysis."""

from __future__ import annotations

import asyncio
import csv
import json
import xml.etree.ElementTree as ET
from pathlib import Path

from toroloco.storage.repository import CrawlRepository


async def export_pages_jsonl(repo: CrawlRepository, output_path: Path) -> int:
    """Export all crawled pages to newline-delimited JSON."""
    pages = await repo.fetch_all_pages()

    def _write() -> None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with output_path.open("w", encoding="utf-8") as fh:
            for page in pages:
                fh.write(json.dumps(page, ensure_ascii=False, default=str) + "\n")

    await asyncio.to_thread(_write)
    return len(pages)


async def export_pages_csv(repo: CrawlRepository, output_path: Path) -> int:
    """Export page metadata summary to CSV."""
    pages = await repo.fetch_all_pages()
    fieldnames = [
        "canonical_url",
        "host",
        "status_code",
        "content_type",
        "content_length",
        "elapsed_ms",
        "ttfb_ms",
        "title",
        "language",
        "server_header",
        "onion_location",
        "is_near_duplicate",
        "tor_node_name",
        "fetched_at",
    ]

    def _write() -> None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with output_path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            for page in pages:
                writer.writerow(page)

    await asyncio.to_thread(_write)
    return len(pages)


async def export_host_graph_graphml(repo: CrawlRepository, output_path: Path) -> tuple[int, int]:
    """Export directed host-to-host link topology as GraphML (compatible with Gephi / NetworkX)."""
    links = await repo.fetch_all_links()
    hosts_meta = {h["host"]: h for h in await repo.fetch_all_hosts()}

    edge_weights: dict[tuple[str, str, str], int] = {}
    nodes: set[str] = set()
    for link in links:
        src = str(link["source_host"])
        dst = str(link["target_host"])
        ltype = str(link["link_type"])
        nodes.add(src)
        nodes.add(dst)
        key = (src, dst, ltype)
        edge_weights[key] = edge_weights.get(key, 0) + 1

    graphml = ET.Element(
        "graphml",
        attrib={"xmlns": "http://graphml.graphdrawing.org/xmlns"},
    )
    ET.SubElement(
        graphml,
        "key",
        attrib={
            "id": "d_avg_ms",
            "for": "node",
            "attr.name": "avg_latency_ms",
            "attr.type": "double",
        },
    )
    ET.SubElement(
        graphml,
        "key",
        attrib={"id": "d_weight", "for": "edge", "attr.name": "weight", "attr.type": "int"},
    )
    ET.SubElement(
        graphml,
        "key",
        attrib={"id": "d_type", "for": "edge", "attr.name": "link_type", "attr.type": "string"},
    )

    graph = ET.SubElement(
        graphml, "graph", attrib={"id": "toroloco_hosts", "edgedefault": "directed"}
    )
    for host in sorted(nodes):
        node_el = ET.SubElement(graph, "node", attrib={"id": host})
        avg_ms = float(hosts_meta.get(host, {}).get("avg_latency_ms", 0.0))
        data_el = ET.SubElement(node_el, "data", attrib={"key": "d_avg_ms"})
        data_el.text = f"{avg_ms:.1f}"

    for idx, ((src, dst, ltype), weight) in enumerate(sorted(edge_weights.items()), start=1):
        edge_el = ET.SubElement(
            graph, "edge", attrib={"id": f"e{idx}", "source": src, "target": dst}
        )
        w_el = ET.SubElement(edge_el, "data", attrib={"key": "d_weight"})
        w_el.text = str(weight)
        t_el = ET.SubElement(edge_el, "data", attrib={"key": "d_type"})
        t_el.text = ltype

    def _write() -> None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        tree = ET.ElementTree(graphml)
        ET.indent(tree, space="  ")
        tree.write(output_path, encoding="utf-8", xml_declaration=True)

    await asyncio.to_thread(_write)
    return len(nodes), len(edge_weights)


async def export_host_graph_dot(repo: CrawlRepository, output_path: Path) -> tuple[int, int]:
    """Export directed host-to-host link topology in Graphviz DOT format."""
    links = await repo.fetch_all_links()
    edge_weights: dict[tuple[str, str], int] = {}
    nodes: set[str] = set()
    for link in links:
        src = str(link["source_host"])
        dst = str(link["target_host"])
        nodes.add(src)
        nodes.add(dst)
        edge_weights[(src, dst)] = edge_weights.get((src, dst), 0) + 1

    lines = ["digraph toroloco {", '  rankdir="LR";', "  node [shape=box, style=rounded];"]
    for (src, dst), weight in sorted(edge_weights.items()):
        safe_src = src.replace('"', '\\"')
        safe_dst = dst.replace('"', '\\"')
        lines.append(f'  "{safe_src}" -> "{safe_dst}" [label="{weight}"];')
    lines.append("}")
    content = "\n".join(lines) + "\n"

    def _write() -> None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(content, encoding="utf-8")

    await asyncio.to_thread(_write)
    return len(nodes), len(edge_weights)
