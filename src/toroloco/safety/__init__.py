"""Safety, URL canonicalization, SSRF guard, blocklist, and SimHash deduplication."""

from toroloco.safety.blocklist import Blocklist
from toroloco.safety.simhash import (
    compute_simhash,
    from_signed_int64,
    hamming_distance,
    to_signed_int64,
)
from toroloco.safety.url_policy import (
    UrlSafetyPolicy,
    canonicalize_url,
    classify_host,
    classify_link,
    extract_onion_root,
    is_private_or_local_host,
)

__all__ = [
    "Blocklist",
    "UrlSafetyPolicy",
    "canonicalize_url",
    "classify_host",
    "classify_link",
    "compute_simhash",
    "extract_onion_root",
    "from_signed_int64",
    "hamming_distance",
    "is_private_or_local_host",
    "to_signed_int64",
]
