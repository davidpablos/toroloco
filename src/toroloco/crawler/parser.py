"""Fast HTML metadata, text, header fingerprint, and link graph extraction."""

from __future__ import annotations

import hashlib
import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup, Tag

from toroloco.config.settings import StorageMode
from toroloco.models import ExtractedLink, FetchResult, ParsedPage
from toroloco.safety.simhash import compute_simhash
from toroloco.safety.url_policy import canonicalize_url, classify_link

_WHITESPACE_RE = re.compile(r"\s+")
_STRIP_TAGS = ("script", "style", "noscript", "svg", "template", "iframe")


def _clean_text(raw: str, max_len: int | None = None) -> str:
    cleaned = _WHITESPACE_RE.sub(" ", raw).strip()
    if max_len is not None and len(cleaned) > max_len:
        return cleaned[:max_len].rstrip()
    return cleaned


class HtmlParser:
    """Extracts structured metadata, SimHash fingerprints, and canonical outbound links."""

    def __init__(
        self,
        storage_mode: StorageMode = StorageMode.METADATA_ONLY,
        max_text_chars: int = 50_000,
    ) -> None:
        self.storage_mode = storage_mode
        self.max_text_chars = max_text_chars

    def parse(self, fetch: FetchResult) -> ParsedPage:
        """Parse an HTTP FetchResult into a structured ParsedPage."""
        final_canonical = canonicalize_url(fetch.final_url) or fetch.final_url
        source_host = (urlsplit(final_canonical).hostname or "").lower()
        content_type = (
            (fetch.content_type or "application/octet-stream").split(";")[0].strip().lower()
        )

        headers_lower = {k.lower(): v for k, v in fetch.headers.items()}
        server_header = headers_lower.get("server")
        powered_by = headers_lower.get("x-powered-by")
        onion_location = headers_lower.get("onion-location")

        title: str | None = None
        meta_description: str | None = None
        language: str | None = None
        headings: list[str] = []
        links: list[ExtractedLink] = []
        visible_text = ""

        if content_type in {"text/html", "application/xhtml+xml"} and fetch.body:
            soup = BeautifulSoup(fetch.body, "lxml")

            html_tag = soup.find("html")
            if isinstance(html_tag, Tag):
                lang_attr = html_tag.get("lang")
                if isinstance(lang_attr, str) and lang_attr.strip():
                    language = lang_attr.strip()[:32]

            if soup.title and soup.title.string:
                title = _clean_text(soup.title.string, max_len=512) or None

            for meta in soup.find_all("meta"):
                if not isinstance(meta, Tag):
                    continue
                name = str(meta.get("name") or meta.get("property") or "").lower().strip()
                http_equiv = str(meta.get("http-equiv") or "").lower().strip()
                content = meta.get("content")
                if not isinstance(content, str) or not content.strip():
                    continue
                if name in {"description", "og:description"} and meta_description is None:
                    meta_description = _clean_text(content, max_len=1000)
                if http_equiv == "onion-location" and onion_location is None:
                    onion_location = content.strip()

            # Extract outbound links BEFORE stripping tags
            seen_targets: set[str] = set()
            for anchor in soup.find_all("a", href=True):
                if not isinstance(anchor, Tag):
                    continue
                href = anchor.get("href")
                if not isinstance(href, str):
                    continue
                canonical_target = canonicalize_url(href, base_url=final_canonical)
                if canonical_target is None or canonical_target in seen_targets:
                    continue
                seen_targets.add(canonical_target)
                target_host = (urlsplit(canonical_target).hostname or "").lower()
                if not target_host:
                    continue
                rel_raw = anchor.get("rel")
                rel = " ".join(rel_raw) if isinstance(rel_raw, list) else str(rel_raw or "")
                links.append(
                    ExtractedLink(
                        url=href.strip(),
                        canonical_url=canonical_target,
                        target_host=target_host,
                        anchor_text=_clean_text(anchor.get_text(" "), max_len=200),
                        rel=rel.strip()[:100],
                        link_type=classify_link(source_host, target_host),
                    )
                )

            # Extract top headings
            for h_tag in soup.find_all(["h1", "h2", "h3"]):
                text = _clean_text(h_tag.get_text(" "), max_len=256)
                if text:
                    headings.append(text)
                if len(headings) >= 25:
                    break

            # Strip non-visible / executable elements before extracting visible text
            for tag_name in _STRIP_TAGS:
                for el in soup.find_all(tag_name):
                    el.decompose()

            visible_text = _clean_text(soup.get_text(" "), max_len=self.max_text_chars)
        elif content_type in {"text/plain", "text/xml", "application/xml"} and fetch.body:
            decoded = fetch.body.decode("utf-8", errors="replace")
            visible_text = _clean_text(decoded, max_len=self.max_text_chars)

        content_sha256: str | None = None
        simhash: int | None = None
        if visible_text:
            content_sha256 = hashlib.sha256(visible_text.encode("utf-8")).hexdigest()
            simhash = compute_simhash(visible_text)

        return ParsedPage(
            url=fetch.requested_url,
            canonical_url=final_canonical,
            host=source_host,
            status_code=fetch.status_code or 0,
            content_type=content_type,
            content_length=fetch.content_length,
            elapsed_ms=round(fetch.elapsed_ms, 2),
            ttfb_ms=round(fetch.ttfb_ms, 2),
            tor_node_name=fetch.tor_node_name,
            title=title,
            meta_description=meta_description,
            language=language,
            headings=headings,
            text_content=(
                visible_text
                if self.storage_mode == StorageMode.TEXT_AND_METADATA and visible_text
                else None
            ),
            content_sha256=content_sha256,
            simhash=simhash,
            server_header=server_header,
            powered_by_header=powered_by,
            onion_location=onion_location,
            redirect_chain=list(fetch.redirect_chain),
            links=links,
        )
