"""64-bit SimHash implementation for near-duplicate document detection."""

from __future__ import annotations

import hashlib
import re

_TOKEN_RE = re.compile(r"[a-zA-Z0-9\u00C0-\u024F]{2,}")


def tokenize(text: str) -> list[str]:
    """Extract lowercase alphanumeric tokens from visible text."""
    return _TOKEN_RE.findall(text.lower())


def build_shingles(tokens: list[str], width: int = 3) -> list[str]:
    """Build overlapping word shingles (falls back to unigrams for very short texts)."""
    if len(tokens) < width:
        return tokens
    return [" ".join(tokens[i : i + width]) for i in range(len(tokens) - width + 1)]


def _hash64(feature: str) -> int:
    digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, byteorder="big", signed=False)


def compute_simhash(text: str, shingle_width: int = 3) -> int:
    """Compute a deterministic 64-bit SimHash fingerprint for visible text.

    Returns an unsigned 64-bit integer (0 if no tokens are present).
    """
    tokens = tokenize(text)
    if not tokens:
        return 0

    features = build_shingles(tokens, width=shingle_width)
    weights = [0] * 64

    for feature in features:
        h = _hash64(feature)
        for bit in range(64):
            if (h >> bit) & 1:
                weights[bit] += 1
            else:
                weights[bit] -= 1

    fingerprint = 0
    for bit, weight in enumerate(weights):
        if weight > 0:
            fingerprint |= 1 << bit
    return fingerprint


def hamming_distance(a: int, b: int) -> int:
    """Return number of differing bits between two 64-bit SimHash integers."""
    return (a ^ b).bit_count()


def to_signed_int64(value: int) -> int:
    """Convert unsigned 64-bit integer to SQLite-compatible signed 64-bit integer."""
    if value >= (1 << 63):
        return value - (1 << 64)
    return value


def from_signed_int64(value: int) -> int:
    """Convert SQLite signed 64-bit integer back to unsigned 64-bit integer."""
    if value < 0:
        return value + (1 << 64)
    return value
