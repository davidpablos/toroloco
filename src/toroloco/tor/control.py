"""Pure-asyncio Tor Control Protocol v1 client (zero blocking I/O, no legacy stem dependency)."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType


class TorControlError(Exception):
    """Raised when Tor ControlPort communication or authentication fails."""


@dataclass(slots=True)
class BootstrapStatus:
    """Parsed output of `GETINFO status/bootstrap-phase`."""

    progress: int
    tag: str
    summary: str
    raw: str

    @property
    def is_ready(self) -> bool:
        return self.progress >= 100


@dataclass(slots=True)
class ControlResponse:
    """Parsed reply from the Tor Control Protocol."""

    code: int
    lines: list[str]


_PROGRESS_RE = re.compile(r"PROGRESS=(\d+)")
_TAG_RE = re.compile(r"TAG=([^\s]+)")
_SUMMARY_RE = re.compile(r'SUMMARY="([^"]*)"')


class TorControlClient:
    """Async client speaking Tor Control Protocol v1 over TCP."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 9051,
        password: str | None = None,
        cookie_path: Path | None = None,
        timeout: float = 10.0,
    ) -> None:
        self.host = host
        self.port = port
        self.password = password
        self.cookie_path = cookie_path
        self.timeout = timeout
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None

    async def connect(self) -> None:
        """Open TCP connection and authenticate with Tor ControlPort."""
        try:
            async with asyncio.timeout(self.timeout):
                self._reader, self._writer = await asyncio.open_connection(self.host, self.port)
        except (OSError, TimeoutError) as exc:
            raise TorControlError(
                f"Unable to connect to Tor ControlPort {self.host}:{self.port}: {exc}"
            ) from exc

        await self._authenticate()

    async def close(self) -> None:
        """Close the control connection gracefully."""
        if self._writer is not None:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except OSError:
                pass
            finally:
                self._writer = None
                self._reader = None

    async def __aenter__(self) -> TorControlClient:
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def _authenticate(self) -> None:
        if self.cookie_path is not None and self.cookie_path.exists():
            cookie_hex = self.cookie_path.read_bytes().hex()
            resp = await self.command(f"AUTHENTICATE {cookie_hex}")
        elif self.password is not None:
            escaped = self.password.replace("\\", "\\\\").replace('"', '\\"')
            resp = await self.command(f'AUTHENTICATE "{escaped}"')
        else:
            resp = await self.command("AUTHENTICATE")

        if resp.code != 250:
            raise TorControlError(
                f"Tor ControlPort authentication failed ({resp.code}): {resp.lines}"
            )

    async def command(self, cmd: str) -> ControlResponse:
        """Send a single control command and parse single/multi-line Tor response."""
        if self._reader is None or self._writer is None:
            raise TorControlError("TorControlClient is not connected.")

        try:
            async with asyncio.timeout(self.timeout):
                self._writer.write(f"{cmd}\r\n".encode())
                await self._writer.drain()
                return await self._read_response()
        except (OSError, TimeoutError, asyncio.IncompleteReadError) as exc:
            raise TorControlError(
                f"Tor ControlPort command '{cmd.split()[0]}' failed: {exc}"
            ) from exc

    async def _read_response(self) -> ControlResponse:
        assert self._reader is not None
        lines: list[str] = []
        status_code = 0

        while True:
            raw_line = await self._reader.readline()
            if not raw_line:
                raise TorControlError("Tor ControlPort closed connection unexpectedly.")
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            if len(line) < 4 or not line[:3].isdigit():
                raise TorControlError(f"Malformed Tor ControlPort response line: {line!r}")

            status_code = int(line[:3])
            sep = line[3]
            payload = line[4:]

            if sep == " ":
                lines.append(payload)
                break
            if sep == "-":
                lines.append(payload)
                continue
            if sep == "+":
                # Multi-line data block terminated by a line containing only "."
                data_lines: list[str] = [payload]
                while True:
                    block_raw = await self._reader.readline()
                    if not block_raw:
                        raise TorControlError("Unexpected EOF inside multi-line Tor control reply.")
                    block_line = block_raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    if block_line == ".":
                        break
                    if block_line.startswith(".."):
                        block_line = block_line[1:]
                    data_lines.append(block_line)
                lines.append("\n".join(data_lines))
                continue

            raise TorControlError(
                f"Unsupported Tor ControlPort separator {sep!r} in line: {line!r}"
            )

        return ControlResponse(code=status_code, lines=lines)

    async def get_info(self, key: str) -> str:
        """Query a single `GETINFO <key>` value."""
        resp = await self.command(f"GETINFO {key}")
        if resp.code != 250:
            raise TorControlError(f"GETINFO {key} failed ({resp.code}): {resp.lines}")
        prefix = f"{key}="
        for line in resp.lines:
            if line.startswith(prefix):
                return line[len(prefix) :]
        return ""

    async def get_version(self) -> str:
        """Return running Tor daemon version string."""
        return (await self.get_info("version")).strip()

    async def get_bootstrap_status(self) -> BootstrapStatus:
        """Return parsed Tor bootstrap phase & progress (0-100)."""
        raw = await self.get_info("status/bootstrap-phase")
        progress_match = _PROGRESS_RE.search(raw)
        tag_match = _TAG_RE.search(raw)
        summary_match = _SUMMARY_RE.search(raw)
        return BootstrapStatus(
            progress=int(progress_match.group(1)) if progress_match else 0,
            tag=tag_match.group(1) if tag_match else "unknown",
            summary=summary_match.group(1) if summary_match else raw,
            raw=raw,
        )

    async def get_traffic_bytes(self) -> tuple[int, int]:
        """Return (bytes_read, bytes_written) reported by Tor."""
        read_raw = await self.get_info("traffic/read")
        written_raw = await self.get_info("traffic/written")
        return (int(read_raw or "0"), int(written_raw or "0"))

    async def get_built_circuit_count(self) -> int:
        """Return the number of currently BUILT Tor circuits."""
        raw = await self.get_info("circuit-status")
        count = 0
        for line in raw.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "BUILT":
                count += 1
        return count

    async def signal_newnym(self) -> None:
        """Request Tor to switch to clean circuits (`SIGNAL NEWNYM`)."""
        resp = await self.command("SIGNAL NEWNYM")
        if resp.code != 250:
            raise TorControlError(f"SIGNAL NEWNYM failed ({resp.code}): {resp.lines}")
