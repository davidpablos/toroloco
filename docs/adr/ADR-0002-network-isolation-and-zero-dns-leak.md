# ADR-0002: Docker Network Air-Gap & Zero-DNS-Leak Transport

- **Status:** Accepted
- **Date:** 2026-12-28

## Context

A single accidental clearnet DNS lookup or direct TCP connection from a Tor crawler immediately deanonymizes the operator's host IP address and leaks target `.onion` hostnames to upstream DNS resolvers. Additionally, the operator requires complete host isolation so neither Tor nor Python dependencies pollute the host OS.

## Decision

We enforce **defense-in-depth isolation** across both container networking and application transport:

1. **Network Air-Gap (`docker-compose.yml`)**:
   - The `crawler` container attaches **exclusively** to `crawler_internal`, configured with `internal: true` (no default gateway to the internet).
   - Only `tor-1` and `tor-2` attach to both `crawler_internal` and `tor_egress`.
   - Tor ports (`9050`, `9051`) are never published to the host network.
2. **Container Hardening**:
   - Non-root UIDs (`tor`, `toroloco`), `read_only: true` root filesystems, `cap_drop: [ALL]`, `no-new-privileges:true`, and `noexec,nosuid` `tmpfs` for `/tmp`.
   - Tor containers disable relay/exit roles (`ORPort 0`, `ExitPolicy reject *:*`), disable disk writes where possible (`AvoidDiskWrites 1`), and enable stream isolation (`IsolateClientAddr IsolateDestAddr IsolateDestPort`).
3. **Application Transport Guard**:
   - `TorNodeConfig.socks_url` unconditionally constructs `socks5h://` URLs and `TorPool` constructs `ProxyConnector.from_url(..., rdns=True)`, guaranteeing remote DNS resolution over Tor for both page fetches and `/robots.txt` requests.
   - `aiohttp.DummyCookieJar()` prevents cross-request cookie tracking.

## Consequences

- **Positive**: Even a severe bug in Python HTTP code cannot leak IP or DNS directly to the internet when deployed via Docker Compose. The host remains completely clean.
- **Negative**: Running local non-Docker crawls requires manually running a Tor SOCKS5 proxy; therefore Docker Compose is the primary recommended execution mode.
