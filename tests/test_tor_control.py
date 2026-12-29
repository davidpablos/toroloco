"""Tests for the pure-asyncio Tor Control Protocol v1 client and multi-node TorPool."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from toroloco.config.settings import CrawlerSettings, TorNodeConfig, TorSettings
from toroloco.tor import TorControlClient, TorControlError, TorPool


class MockTorControlServer:
    """In-process mock Tor ControlPort v1 TCP server for deterministic testing."""

    def __init__(
        self,
        expected_password: str | None = None,
        expected_cookie_hex: str | None = None,
        bootstrap_progress: int = 100,
    ) -> None:
        self.expected_password = expected_password
        self.expected_cookie_hex = expected_cookie_hex
        self.bootstrap_progress = bootstrap_progress
        self.newnym_count = 0
        self.server: asyncio.Server | None = None
        self.port: int = 0

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._handle_client, "127.0.0.1", 0)
        sock = self.server.sockets[0]
        self.port = int(sock.getsockname()[1])
        return self.port

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        authed = False
        try:
            while True:
                raw = await reader.readline()
                if not raw:
                    break
                line = raw.decode("utf-8").strip()

                if line.startswith("AUTHENTICATE"):
                    arg = line[len("AUTHENTICATE") :].strip()
                    if self.expected_cookie_hex is not None:
                        ok = arg.lower() == self.expected_cookie_hex.lower()
                    elif self.expected_password is not None:
                        ok = arg == f'"{self.expected_password}"'
                    else:
                        ok = True

                    if ok:
                        authed = True
                        writer.write(b"250 OK\r\n")
                    else:
                        writer.write(b"515 Authentication failed: Password did not match.\r\n")
                    await writer.drain()
                    continue

                if not authed:
                    writer.write(b"514 Authentication required.\r\n")
                    await writer.drain()
                    continue

                if line == "GETINFO version":
                    writer.write(b"250-version=0.4.8.12\r\n250 OK\r\n")
                elif line == "GETINFO status/bootstrap-phase":
                    msg = (
                        f"250-status/bootstrap-phase=NOTICE BOOTSTRAP "
                        f'PROGRESS={self.bootstrap_progress} TAG=done SUMMARY="Done"\r\n250 OK\r\n'
                    )
                    writer.write(msg.encode())
                elif line == "GETINFO circuit-status":
                    writer.write(
                        b"250+circuit-status=\r\n"
                        b"1 BUILT $AAA~guard,$BBB~mid,$CCC~exit PURPOSE=GENERAL\r\n"
                        b"2 LAUNCHED $DDD~guard PURPOSE=GENERAL\r\n"
                        b"3 BUILT $EEE~guard,$FFF~mid PURPOSE=HS_CLIENT_REND\r\n"
                        b".\r\n"
                        b"250 OK\r\n"
                    )
                elif line == "GETINFO traffic/read":
                    writer.write(b"250-traffic/read=102400\r\n250 OK\r\n")
                elif line == "GETINFO traffic/written":
                    writer.write(b"250-traffic/written=40960\r\n250 OK\r\n")
                elif line == "SIGNAL NEWNYM":
                    self.newnym_count += 1
                    writer.write(b"250 OK\r\n")
                else:
                    writer.write(b"552 Unrecognized key\r\n")
                await writer.drain()
        finally:
            writer.close()


async def test_tor_control_client_full_protocol() -> None:
    mock = MockTorControlServer(expected_password="toroloco-pass")
    port = await mock.start()
    try:
        async with TorControlClient(host="127.0.0.1", port=port, password="toroloco-pass") as ctl:
            assert await ctl.get_version() == "0.4.8.12"
            boot = await ctl.get_bootstrap_status()
            assert boot.progress == 100
            assert boot.is_ready is True
            assert await ctl.get_built_circuit_count() == 2
            assert await ctl.get_traffic_bytes() == (102400, 40960)
            await ctl.signal_newnym()
            assert mock.newnym_count == 1
    finally:
        await mock.stop()


async def test_tor_control_client_cookie_auth_and_bad_password(tmp_path: Path) -> None:
    cookie = tmp_path / "control_auth_cookie"
    cookie.write_bytes(b"\xde\xad\xbe\xef" * 8)

    mock = MockTorControlServer(
        expected_password=None, expected_cookie_hex=cookie.read_bytes().hex()
    )
    port = await mock.start()
    try:
        async with TorControlClient(host="127.0.0.1", port=port, cookie_path=cookie) as ctl:
            assert await ctl.get_version() == "0.4.8.12"

        with pytest.raises(TorControlError):
            async with TorControlClient(host="127.0.0.1", port=port, password="wrong"):
                pass
    finally:
        await mock.stop()


async def test_tor_pool_selection_and_newnym_rate_limit() -> None:
    mock1 = MockTorControlServer(expected_password="pw")
    mock2 = MockTorControlServer(expected_password="pw")
    port1 = await mock1.start()
    port2 = await mock2.start()

    try:
        tor_cfg = TorSettings(
            nodes=[
                TorNodeConfig(
                    name="tor-1", socks_port=9050, control_port=port1, control_password="pw"
                ),
                TorNodeConfig(
                    name="tor-2", socks_port=9052, control_port=port2, control_password="pw"
                ),
            ],
            verify_on_startup=True,
            rotate_every_n_requests=2,
            rotate_on_status_codes=[429],
            newnym_min_interval_seconds=10.5,
        )
        pool = TorPool(tor_cfg, CrawlerSettings())
        reports = await pool.check_all_nodes()
        assert len(reports) == 2
        assert all(r.reachable and r.bootstrap_progress == 100 for r in reports)
        assert all(r.socks_url.startswith("socks5h://") for r in reports)

        node = pool.select_node()
        # First request: no rotation yet
        assert (
            await pool.record_outcome(node, elapsed_ms=250.0, status_code=200, failed=False)
            is False
        )
        # Second request hits rotate_every_n_requests=2 -> rotates once
        assert (
            await pool.record_outcome(node, elapsed_ms=200.0, status_code=200, failed=False) is True
        )
        # Immediate 429 within 10.5s window -> throttled!
        assert (
            await pool.record_outcome(node, elapsed_ms=150.0, status_code=429, failed=False)
            is False
        )
        assert node.total_rotations == 1

        # Lower-latency node gets preferred
        other = next(n for n in pool.nodes if n is not node)
        other.ewma_latency_ms = 5000.0
        node.ewma_latency_ms = 120.0
        assert pool.select_node() is node
        # Verify real aiohttp ProxyConnector creation uses SOCKS5 + rdns=True (no DNS leaks)
        await pool.start()
        try:
            for pool_node in pool.nodes:
                assert pool_node.session is not None
                connector = pool_node.session.connector
                assert connector is not None
                assert getattr(connector, "_rdns", False) is True
        finally:
            await pool.close()
    finally:
        await mock1.stop()
        await mock2.stop()
