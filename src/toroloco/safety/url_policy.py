"""URL canonicalization, .onion v3 validation, SSRF guards, and crawl scope policies."""

from __future__ import annotations

import ipaddress
import posixpath
import re
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from toroloco.config.settings import CrawlerSettings, CrawlScopeMode, ScopeSettings
from toroloco.models import LinkType, UrlClassification
from toroloco.safety.blocklist import Blocklist

# Tor v3 onion addresses are 56 base32 characters (a-z, 2-7) + ".onion"
_ONION_V3_LABEL_RE = re.compile(r"^[a-z2-7]{56}$")
# Legacy Tor v2 onion addresses were 16 base32 characters (deprecated since 2021)
_ONION_V2_LABEL_RE = re.compile(r"^[a-z2-7]{16}$")
_VALID_HOST_RE = re.compile(r"^[a-z0-9.-]+$")
_PRIVATE_TLDS = (".local", ".localhost", ".internal", ".lan", ".home.arpa")
_TRACKING_PARAM_PREFIXES = ("utm_",)
_TRACKING_PARAMS = frozenset({"fbclid", "gclid", "mc_cid", "mc_eid", "ref_src"})


def is_private_or_local_host(host: str) -> bool:
    """Return True if host resolves syntactically to loopback, RFC1918, link-local, or internal."""
    clean = host.lower().strip(".").strip("[]")
    if not clean:
        return True
    if clean in {"localhost", "ip6-localhost", "ip6-loopback"}:
        return True
    if any(clean.endswith(tld) for tld in _PRIVATE_TLDS):
        return True
    # Single-label hostnames (e.g., "tor-1", "redis", "metadata") are container/local names
    if "." not in clean and ":" not in clean:
        return True
    try:
        ip = ipaddress.ip_address(clean)
        return (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )
    except ValueError:
        return False


def classify_host(host: str) -> UrlClassification:
    """Classify a hostname into ONION_V3, ONION_V2_DEPRECATED, CLEARNET, PRIVATE, or INVALID."""
    clean = host.lower().strip(".")
    if not clean:
        return UrlClassification.INVALID

    if is_private_or_local_host(clean):
        return UrlClassification.PRIVATE_OR_LOCAL

    if clean.endswith(".onion"):
        labels = clean.split(".")
        if len(labels) < 2:
            return UrlClassification.INVALID
        onion_root = labels[-2]
        if _ONION_V3_LABEL_RE.match(onion_root):
            return UrlClassification.ONION_V3
        if _ONION_V2_LABEL_RE.match(onion_root):
            return UrlClassification.ONION_V2_DEPRECATED
        return UrlClassification.INVALID

    # Check IP literals (public IPv4/IPv6 allowed as clearnet)
    try:
        ipaddress.ip_address(clean.strip("[]"))
        return UrlClassification.CLEARNET
    except ValueError:
        pass

    if not _VALID_HOST_RE.match(clean) or ".." in clean or "." not in clean:
        return UrlClassification.INVALID

    return UrlClassification.CLEARNET


def extract_onion_root(host: str) -> str | None:
    """Return the root `<56chars>.onion` domain for a v3 onion host (including subdomains)."""
    clean = host.lower().strip(".")
    if classify_host(clean) != UrlClassification.ONION_V3:
        return None
    parts = clean.split(".")
    return f"{parts[-2]}.onion"


def canonicalize_url(raw_url: str, base_url: str | None = None) -> str | None:
    """Normalize and canonicalize a URL; return None if invalid or unsupported scheme."""
    candidate = raw_url.strip()
    if not candidate:
        return None
    if base_url is not None:
        candidate = urljoin(base_url, candidate)

    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return None

    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        return None

    if not parsed.hostname:
        return None

    # Reject userinfo credentials in URLs (e.g. http://user:pass@host)
    if parsed.username or parsed.password:
        return None

    host = parsed.hostname.lower().strip(".")
    try:
        port = parsed.port
    except ValueError:
        return None

    # Format netloc without default port
    host_fmt = f"[{host}]" if ":" in host else host
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        netloc = host_fmt
    else:
        netloc = f"{host_fmt}:{port}"

    # Normalize path (resolve /../ and /./ segments, preserve trailing slash if directory)
    raw_path = parsed.path or "/"
    normalized_path = posixpath.normpath(raw_path)
    if not normalized_path.startswith("/"):
        normalized_path = "/" + normalized_path
    if raw_path.endswith("/") and not normalized_path.endswith("/"):
        normalized_path += "/"

    # Filter tracking query parameters and sort deterministically
    query_pairs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_PARAMS
        and not any(k.lower().startswith(prefix) for prefix in _TRACKING_PARAM_PREFIXES)
    ]
    query_pairs.sort()
    query = urlencode(query_pairs, doseq=True)

    return urlunsplit((scheme, netloc, normalized_path, query, ""))


def classify_link(source_host: str, target_host: str) -> LinkType:
    """Determine if an outbound link is internal, external .onion, or external clearnet."""
    src = source_host.lower().strip(".")
    dst = target_host.lower().strip(".")
    if src == dst:
        return LinkType.INTERNAL
    src_onion = extract_onion_root(src)
    dst_onion = extract_onion_root(dst)
    if src_onion and dst_onion and src_onion == dst_onion:
        return LinkType.INTERNAL
    if dst_onion is not None:
        return LinkType.EXTERNAL_ONION
    return LinkType.EXTERNAL_CLEARNET


class UrlSafetyPolicy:
    """Enforces scope, SSRF protection, .onion v3 validation, blocklist, and content-type rules."""

    def __init__(
        self,
        scope: ScopeSettings,
        crawler: CrawlerSettings,
        blocklist: Blocklist | None = None,
    ) -> None:
        self.scope = scope
        self.crawler = crawler
        self.blocklist = blocklist or Blocklist()
        self._allowed_domains = {d.lower().strip(".") for d in scope.allowed_domains if d.strip()}
        self._allowed_ctypes = {ct.lower().strip() for ct in crawler.allowed_content_types}

    def check_url(self, raw_url: str, depth: int) -> tuple[bool, str | None, str | None]:
        """Validate a URL against all safety and scope rules.

        Returns `(allowed, canonical_url, rejection_reason)`.
        """
        if depth > self.scope.max_depth:
            return False, None, f"depth_exceeded:{depth}>{self.scope.max_depth}"

        canonical = canonicalize_url(raw_url)
        if canonical is None:
            return False, None, "invalid_or_unsupported_url"

        host = (urlsplit(canonical).hostname or "").lower()
        classification = classify_host(host)

        if classification == UrlClassification.INVALID:
            return False, canonical, "invalid_host"
        if classification == UrlClassification.ONION_V2_DEPRECATED:
            return False, canonical, "deprecated_onion_v2"
        if (
            classification == UrlClassification.PRIVATE_OR_LOCAL
            and not self.scope.allow_private_hosts
        ):
            return False, canonical, "ssrf_private_host_blocked"

        # Scope check
        if classification != UrlClassification.PRIVATE_OR_LOCAL:
            if (
                self.scope.mode == CrawlScopeMode.ONION_ONLY
                and classification != UrlClassification.ONION_V3
            ):
                return False, canonical, "out_of_scope:onion_only"
            if (
                self.scope.mode == CrawlScopeMode.CLEARNET_VIA_TOR
                and classification != UrlClassification.CLEARNET
            ):
                return False, canonical, "out_of_scope:clearnet_only"

        # Allowed domains restriction (if configured)
        if self._allowed_domains and not self._matches_allowed_domain(host):
            return False, canonical, "domain_not_in_allowlist"

        # Blocklist checks
        host_blocked, reason = self.blocklist.is_host_blocked(host)
        if host_blocked:
            return False, canonical, reason

        url_blocked, kw_reason = self.blocklist.is_text_blocked(canonical)
        if url_blocked:
            return False, canonical, kw_reason

        return True, canonical, None

    def _matches_allowed_domain(self, host: str) -> bool:
        if host in self._allowed_domains:
            return True
        if self.scope.allow_subdomains:
            return any(host.endswith(f".{domain}") for domain in self._allowed_domains)
        return False

    def is_content_type_allowed(self, content_type_header: str | None) -> bool:
        """Return True only for safe text/HTML/XML MIME types (never binaries/media)."""
        if not content_type_header:
            return False
        mime = content_type_header.split(";", maxsplit=1)[0].strip().lower()
        return mime in self._allowed_ctypes
