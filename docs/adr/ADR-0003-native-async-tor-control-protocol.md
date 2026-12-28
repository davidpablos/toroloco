# ADR-0003: Native Async Tor Control Protocol v1 Client

- **Status:** Accepted
- **Date:** 2026-12-28

## Context

A production Tor crawler needs to verify Tor bootstrap progress before starting, monitor built circuits, and rotate circuits (`SIGNAL NEWNYM`) across a pool of Tor daemons when rate-limited (`403/429/503`) or after N requests.

The traditional Python library for Tor control (`stem`) is unmaintained/slow-moving, synchronous (blocking the `asyncio` event loop), and has recurring compatibility issues on Python 3.12+ (e.g., removed stdlib modules like `telnetlib` / `distutils`).

## Decision

We implemented a clean, zero-dependency, pure-`asyncio` **Tor Control Protocol v1** client (`toroloco.tor.control.TorControlClient`) supporting:
- `AUTHENTICATE` (hashed password, hex cookie file, and null authentication)
- Single-line (`250 `) and multi-line (`250-`, `250+ ... .`) protocol framing
- `GETINFO version`, `GETINFO status/bootstrap-phase`, `GETINFO circuit-status`, `GETINFO traffic/read`, `GETINFO traffic/written`
- `SIGNAL NEWNYM` with per-node `asyncio.Lock` and `10.5s` cooldown (matching Tor's 10-second `NEWNYM` rate limit)
- Multi-node `TorPool` with EWMA latency routing and round-robin fairness

## Consequences

- **Positive**: Zero blocking I/O on the event loop, full Python 3.12/3.13/3.14 compatibility, trivial unit testing with an in-process mock TCP ControlPort server, and minimal dependency tree.
- **Negative**: Only the subset of Tor Control Protocol commands needed for crawling and diagnostics is implemented (extensible via `TorControlClient.command()`).
