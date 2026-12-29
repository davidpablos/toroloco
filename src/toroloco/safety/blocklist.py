"""Domain, MD5 (Ahmia-compatible) & SHA-256 hash, and keyword blocklist engine."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

_MD5_RE = re.compile(r"^[a-f0-9]{32}$")
_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")


class Blocklist:
    """Fast O(1) lookup blocklist supporting domains, MD5/SHA-256 host hashes, and keywords."""

    def __init__(
        self,
        hosts: set[str] | None = None,
        host_hashes: set[str] | None = None,
        host_md5_hashes: set[str] | None = None,
        keywords: set[str] | None = None,
    ) -> None:
        self.hosts: set[str] = {h.lower().strip(".") for h in (hosts or set()) if h.strip()}
        self.host_hashes: set[str] = {h.lower().strip() for h in (host_hashes or set())}
        self.host_md5_hashes: set[str] = {h.lower().strip() for h in (host_md5_hashes or set())}
        self.keywords: set[str] = {k.lower().strip() for k in (keywords or set()) if k.strip()}

    @classmethod
    def from_file(cls, path: Path | None) -> Blocklist:
        """Load a blocklist file if provided and existing."""
        if path is None or not path.exists():
            return cls()

        hosts: set[str] = set()
        sha256_hashes: set[str] = set()
        md5_hashes: set[str] = set()
        keywords: set[str] = set()

        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            lower = line.lower()
            if lower.startswith("keyword:"):
                term = lower.removeprefix("keyword:").strip()
                if term:
                    keywords.add(term)
            elif _SHA256_RE.match(lower):
                sha256_hashes.add(lower)
            elif _MD5_RE.match(lower):
                md5_hashes.add(lower)
            else:
                hosts.add(lower.strip("."))

        return cls(
            hosts=hosts,
            host_hashes=sha256_hashes,
            host_md5_hashes=md5_hashes,
            keywords=keywords,
        )

    def _candidate_host_suffixes(self, host: str) -> list[str]:
        """Return host and parent suffixes (e.g., sub.abc.onion -> [sub.abc.onion, abc.onion])."""
        clean = host.lower().strip(".")
        parts = clean.split(".")
        if len(parts) < 2:
            return [clean]
        return [".".join(parts[i:]) for i in range(len(parts) - 1)]

    def is_host_blocked(self, host: str) -> tuple[bool, str | None]:
        """Check whether a hostname matches plain hosts, MD5 (Ahmia), or SHA-256 hashes."""
        for candidate in self._candidate_host_suffixes(host):
            if candidate in self.hosts:
                return True, f"blocklist:host:{candidate}"
            encoded = candidate.encode("utf-8")
            if self.host_md5_hashes:
                md5_digest = hashlib.md5(encoded, usedforsecurity=False).hexdigest()
                if md5_digest in self.host_md5_hashes:
                    return True, f"blocklist:md5:{md5_digest[:12]}"
            if self.host_hashes:
                sha_digest = hashlib.sha256(encoded).hexdigest()
                if sha_digest in self.host_hashes:
                    return True, f"blocklist:sha256:{sha_digest[:12]}"
        return False, None

    def is_text_blocked(self, text: str) -> tuple[bool, str | None]:
        """Check whether a URL path, title, or extracted text hits a keyword rule."""
        if not self.keywords or not text:
            return False, None
        lowered = text.lower()
        for kw in self.keywords:
            if kw in lowered:
                return True, f"blocklist:keyword:{kw}"
        return False, None

    def __len__(self) -> int:
        return (
            len(self.hosts) + len(self.host_hashes) + len(self.host_md5_hashes) + len(self.keywords)
        )
