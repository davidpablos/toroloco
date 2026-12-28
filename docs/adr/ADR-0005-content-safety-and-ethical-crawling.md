# ADR-0005: Content Safety, SSRF Guardrails & Ethical Crawling Defaults

- **Status:** Accepted
- **Date:** 2026-12-28

## Context

Indiscriminate crawling on Tor carries severe legal, ethical, and operational risks:
- Unmoderated `.onion` services host illicit material (including binary media) that operators must never download or persist.
- Malicious hidden services can issue HTTP `302` redirects pointing at internal Docker services (`127.0.0.1:9051`, `tor-1:9051`, cloud metadata IPs) to attempt SSRF attacks.
- Tarpits and decompression bombs can exhaust crawler memory or disk.
- Hidden services run on constrained hardware and Tor bandwidth is volunteer-donated.

## Decision

ToroLoco ships with **safe-by-default** guardrails enforced at multiple layers:

1. **Metadata-Only Storage by Default (`storage.mode = metadata_only`)**: Only URLs, status codes, timings, headers, titles, descriptions, headings, link topology, and hashes are stored unless the operator explicitly opts into `text_and_metadata`.
2. **Strict MIME Allowlist Before Body Read**: Only `text/html`, `application/xhtml+xml`, `text/plain`, `application/xml`, and `text/xml` are accepted. Any image, video, audio, PDF, or binary response is aborted immediately upon receiving headers without streaming body bytes.
3. **Hard Streaming Size Cap**: Responses exceeding `max_response_bytes` (default 2 MiB) are aborted mid-stream.
4. **Ahmia-Compatible Blocklist**: Supports plain hostnames, SHA-256 host digests (allowing operators to load public banned-domain hash lists without storing cleartext illicit domains), and keyword rules applied both pre-fetch and post-fetch.
5. **`.onion` v3 Only & Hop-by-Hop SSRF Guard**: Rejects deprecated v2 `.onion` addresses (16 chars), userinfo URLs (`user:pass@`), non-HTTP(S) schemes, and private/loopback/link-local/single-label internal hosts — re-checked on **every** HTTP redirect hop (`allow_redirects=False`).
6. **Politeness Defaults**: `respect_robots_txt = true`, `max_per_host_concurrency = 1`, `per_host_delay_seconds = 3.0`.

## Consequences

- **Positive**: Dramatically lowers legal, OpSec, and resource-exhaustion risks out of the box without relying on operator discipline alone.
- **Negative**: Operators who need full-text indexing must explicitly enable `--storage-mode text_and_metadata` and maintain an appropriate domain/hash blocklist.
