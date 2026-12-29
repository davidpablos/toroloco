"""Unit tests for URL canonicalization, .onion v3 validation, SSRF guard, blocklist, and SimHash."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from toroloco.config.settings import CrawlerSettings, CrawlScopeMode, ScopeSettings
from toroloco.models import LinkType, UrlClassification
from toroloco.safety import (
    Blocklist,
    UrlSafetyPolicy,
    canonicalize_url,
    classify_host,
    classify_link,
    compute_simhash,
    extract_onion_root,
    from_signed_int64,
    hamming_distance,
    to_signed_int64,
)

VALID_ONION_V3 = "2gzyxa5ihm7nsggfxnu52rck2vv4rvmdlkiu3zzui5du4xyclen53wid.onion"
OTHER_ONION_V3 = "duckduckgogg42xjoc72x3sjasowoarfbgcmvfimaftt6twagswzczad.onion"
DEPRECATED_ONION_V2 = "expyuzz4wqqyqhjn.onion"


class TestHostClassification:
    def test_valid_onion_v3_and_subdomain(self) -> None:
        assert classify_host(VALID_ONION_V3) == UrlClassification.ONION_V3
        assert classify_host(f"www.{VALID_ONION_V3}") == UrlClassification.ONION_V3
        assert extract_onion_root(f"blog.{VALID_ONION_V3}") == VALID_ONION_V3

    def test_deprecated_onion_v2_detected(self) -> None:
        assert classify_host(DEPRECATED_ONION_V2) == UrlClassification.ONION_V2_DEPRECATED
        assert extract_onion_root(DEPRECATED_ONION_V2) is None

    def test_invalid_onion_length_rejected(self) -> None:
        assert classify_host("short.onion") == UrlClassification.INVALID
        # Invalid base32 char '1' or '8'
        bad_v3 = "1" * 56 + ".onion"
        assert classify_host(bad_v3) == UrlClassification.INVALID

    @pytest.mark.parametrize(
        "host",
        [
            "localhost",
            "127.0.0.1",
            "10.0.0.1",
            "172.16.5.4",
            "192.168.1.1",
            "169.254.169.254",
            "::1",
            "tor-1",
            "service.internal",
            "printer.local",
        ],
    )
    def test_ssrf_private_hosts_classified(self, host: str) -> None:
        assert classify_host(host) == UrlClassification.PRIVATE_OR_LOCAL

    def test_clearnet_hosts(self) -> None:
        assert classify_host("example.org") == UrlClassification.CLEARNET
        assert classify_host("1.1.1.1") == UrlClassification.CLEARNET


class TestCanonicalizationAndPolicy:
    def test_canonicalize_normalizes_and_strips_tracking(self) -> None:
        raw = f"HTTP://{VALID_ONION_V3.upper()}:80/a/b/../c/?utm_source=x&z=2&a=1&fbclid=9#frag"
        assert canonicalize_url(raw) == f"http://{VALID_ONION_V3}/a/c/?a=1&z=2"

    def test_canonicalize_rejects_non_http_and_credentials(self) -> None:
        assert canonicalize_url("javascript:alert(1)") is None
        assert canonicalize_url("ftp://example.org/file") is None
        assert canonicalize_url(f"http://user:pass@{VALID_ONION_V3}/") is None

    def test_classify_links(self) -> None:
        assert classify_link(VALID_ONION_V3, f"sub.{VALID_ONION_V3}") == LinkType.INTERNAL
        assert classify_link(VALID_ONION_V3, OTHER_ONION_V3) == LinkType.EXTERNAL_ONION
        assert classify_link(VALID_ONION_V3, "example.org") == LinkType.EXTERNAL_CLEARNET

    def test_policy_onion_only_scope_and_ssrf(self) -> None:
        policy = UrlSafetyPolicy(
            ScopeSettings(mode=CrawlScopeMode.ONION_ONLY, max_depth=2),
            CrawlerSettings(),
        )
        ok, canonical, reason = policy.check_url(f"http://{VALID_ONION_V3}/docs", depth=1)
        assert ok is True
        assert canonical == f"http://{VALID_ONION_V3}/docs"
        assert reason is None

        ok, _, reason = policy.check_url("https://example.org/", depth=0)
        assert ok is False
        assert reason == "out_of_scope:onion_only"

        ok, _, reason = policy.check_url(f"http://{DEPRECATED_ONION_V2}/", depth=0)
        assert ok is False
        assert reason == "deprecated_onion_v2"

        ok, _, reason = policy.check_url("http://127.0.0.1:9051/", depth=0)
        assert ok is False
        assert reason == "ssrf_private_host_blocked"

        ok, _, reason = policy.check_url(f"http://{VALID_ONION_V3}/deep", depth=3)
        assert ok is False
        assert reason is not None and reason.startswith("depth_exceeded")

    def test_content_type_allowlist(self) -> None:
        policy = UrlSafetyPolicy(ScopeSettings(), CrawlerSettings())
        assert policy.is_content_type_allowed("text/html; charset=utf-8") is True
        assert policy.is_content_type_allowed("application/xhtml+xml") is True
        assert policy.is_content_type_allowed("image/png") is False
        assert policy.is_content_type_allowed("application/octet-stream") is False
        assert policy.is_content_type_allowed(None) is False


class TestBlocklistAndSimHash:
    def test_blocklist_host_hash_and_keyword(self, tmp_path: Path) -> None:
        sha256_target = hashlib.sha256(OTHER_ONION_V3.encode("utf-8")).hexdigest()
        md5_domain = "5ekxbftvqg26oir5wle3p27ax3wksbxcecnm6oemju7bjra2pn26s3qd.onion"
        md5_target = hashlib.md5(md5_domain.encode("utf-8"), usedforsecurity=False).hexdigest()
        bl_file = tmp_path / "blocklist.txt"
        bl_file.write_text(
            "\n".join(
                [
                    "# comment",
                    VALID_ONION_V3,
                    sha256_target,
                    md5_target,
                    "keyword:forbidden_secret",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        bl = Blocklist.from_file(bl_file)
        assert len(bl) == 4

        assert bl.is_host_blocked(VALID_ONION_V3)[0] is True
        assert bl.is_host_blocked(f"sub.{VALID_ONION_V3}")[0] is True
        assert bl.is_host_blocked(OTHER_ONION_V3)[0] is True
        assert bl.is_host_blocked(md5_domain)[0] is True
        assert bl.is_host_blocked(f"sub.{md5_domain}")[0] is True
        assert bl.is_host_blocked("example.org")[0] is False
        assert bl.is_text_blocked("Page with FORBIDDEN_SECRET content")[0] is True
        assert bl.is_text_blocked("Clean research documentation")[0] is False

    def test_simhash_near_duplicates_and_int64_conversion(self) -> None:
        doc_a = (
            "Tor onion services provide end to end encrypted connections "
            "between clients and hidden servers without exposing IP addresses."
        )
        doc_b = (
            "Tor onion services provide end to end encrypted connections "
            "between clients and hidden servers without exposing network addresses."
        )
        doc_c = "Completely unrelated culinary recipe about spicy ramen noodles and broth."

        h_a = compute_simhash(doc_a)
        h_b = compute_simhash(doc_b)
        h_c = compute_simhash(doc_c)

        assert hamming_distance(h_a, h_a) == 0
        assert hamming_distance(h_a, h_b) < hamming_distance(h_a, h_c)

        # Roundtrip unsigned <-> signed 64-bit for SQLite storage
        high_bit = (1 << 63) + 123456789
        assert from_signed_int64(to_signed_int64(high_bit)) == high_bit
