"""Minimal pure-Python Trojan-over-WebSocket-TLS local HTTP CONNECT bridge."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import ssl
import struct
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlsplit

from .logging import get_logger

_CHUNK_SIZE = 32768


@dataclass(frozen=True, slots=True)
class TrojanConfig:
    server: str
    port: int
    password: str
    path: str
    host_header: str
    sni: str
    use_tls: bool

    @property
    def password_hash(self) -> bytes:
        return hashlib.sha224(self.password.encode("utf-8")).hexdigest().encode("ascii")


def parse_trojan_url(url: str) -> TrojanConfig:
    """Parse a trojan:// URI (WebSocket + TLS) into a TrojanConfig."""
    parsed = urlsplit(url)
    if parsed.scheme.lower() != "trojan":
        raise ValueError(f"expected trojan:// URL, got {parsed.scheme!r}")
    password = unquote(parsed.username or "")
    server = parsed.hostname or ""
    if not password or not server:
        raise ValueError("trojan:// URL must include password and host")
    port = parsed.port or 443
    qs = parse_qs(parsed.query)
    transport = (qs.get("type", ["ws"])[0] or "ws").lower()
    if transport != "ws":
        raise ValueError(f"unsupported trojan transport {transport!r}; only 'ws' is supported")
    security = (qs.get("security", ["tls"])[0] or "tls").lower()
    if security not in {"tls", "none"}:
        raise ValueError(f"unsupported trojan security {security!r}")
    path = qs.get("path", ["/"])[0] or "/"
    if not path.startswith("/"):
        path = "/" + path
    host_header = qs.get("host", [server])[0] or server
    sni = qs.get("sni", [host_header])[0] or host_header
    return TrojanConfig(
        server=server,
        port=port,
        password=password,
        path=path,
        host_header=host_header,
        sni=sni,
        use_tls=security == "tls",
    )


def _ws_encode(data: bytes, opcode: int = 0x2) -> bytes:
    """Encode a single masked client-to-server WebSocket frame."""
    mask = os.urandom(4)
    length = len(data)
    first = 0x80 | opcode
    if length < 126:
        hdr = bytes([first, 0x80 | length])
    elif length < 65536:
        hdr = struct.pack("!BBH", first, 0xFE, length)
    else:
        hdr = struct.pack("!BBQ", first, 0xFF, length)
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
    return hdr + mask + masked


async def _ws_recv(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> bytes | None:
    """Read the next data payload from a WebSocket stream, handling control frames."""
    while True:
        b1, b2 = await reader.readexactly(2)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            (length,) = struct.unpack("!H", await reader.readexactly(2))
        elif length == 127:
            (length,) = struct.unpack("!Q", await reader.readexactly(8))
        mask = await reader.readexactly(4) if masked else b""
        payload = await reader.readexactly(length)
        if masked:
            payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        if opcode == 0x8:  # close
            return None
        if opcode == 0x9:  # ping -> pong
            writer.write(_ws_encode(payload, opcode=0xA))
            await writer.drain()
            continue
        if opcode == 0xA:  # pong
            continue
        return payload


class TrojanBridge:
    """Localhost HTTP CONNECT server tunneling traffic over a Trojan-WS-TLS server."""

    def __init__(self, url: str) -> None:
        self.config = parse_trojan_url(url)
        self._pw_hash = self.config.password_hash
        self._ssl_ctx = ssl.create_default_context() if self.config.use_tls else None
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self.local_url: str | None = None

    async def start(self) -> str:
        if self._server is not None and self.local_url is not None:
            return self.local_url
        self._server = await asyncio.start_server(self._on_client, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        self.local_url = f"http://127.0.0.1:{port}"
        get_logger().debug(
            "trojan bridge listening on {} -> {}:{}",
            self.local_url,
            self.config.server,
            self.config.port,
        )
        return self.local_url

    def _on_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.create_task(self._handle_client(reader, writer))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _open_tunnel(self, target_host: str, target_port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        cfg = self.config
        ws_reader, ws_writer = await asyncio.open_connection(
            cfg.server,
            cfg.port,
            ssl=self._ssl_ctx,
            server_hostname=cfg.sni if cfg.use_tls else None,
        )
        try:
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            handshake = (
                f"GET {cfg.path} HTTP/1.1\r\n"
                f"Host: {cfg.host_header}\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n\r\n"
            ).encode("ascii")
            ws_writer.write(handshake)
            await ws_writer.drain()
            resp = await ws_reader.readuntil(b"\r\n\r\n")
            status_line = resp.splitlines()[0]
            if b"101" not in status_line:
                raise ConnectionError(f"websocket upgrade failed: {status_line!r}")

            host_bytes = target_host.encode("idna")
            if len(host_bytes) > 255:
                raise ValueError(f"target host too long: {target_host!r}")
            trojan_hdr = (
                self._pw_hash
                + b"\r\n\x01\x03"
                + bytes([len(host_bytes)])
                + host_bytes
                + struct.pack(">H", target_port)
                + b"\r\n"
            )
            ws_writer.write(_ws_encode(trojan_hdr))
            await ws_writer.drain()
            return ws_reader, ws_writer
        except Exception:
            ws_writer.close()
            raise

    async def _handle_client(
        self, c_reader: asyncio.StreamReader, c_writer: asyncio.StreamWriter
    ) -> None:
        ws_writer: asyncio.StreamWriter | None = None
        try:
            head = await c_reader.readuntil(b"\r\n\r\n")
            first_line = head.splitlines()[0].decode("ascii", "replace")
            parts = first_line.split(" ", 2)
            if len(parts) < 2 or parts[0].upper() != "CONNECT":
                c_writer.write(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
                await c_writer.drain()
                return
            host, _, port_s = parts[1].rpartition(":")
            target_host = host.strip("[]")
            target_port = int(port_s)

            ws_reader, ws_writer = await self._open_tunnel(target_host, target_port)
            c_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await c_writer.drain()

            async def client_to_ws() -> None:
                while True:
                    data = await c_reader.read(_CHUNK_SIZE)
                    if not data:
                        break
                    ws_writer.write(_ws_encode(data))
                    await ws_writer.drain()

            async def ws_to_client() -> None:
                while True:
                    data = await _ws_recv(ws_reader, ws_writer)
                    if not data:
                        break
                    c_writer.write(data)
                    await c_writer.drain()

            t1 = asyncio.create_task(client_to_ws())
            t2 = asyncio.create_task(ws_to_client())
            _, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            await asyncio.gather(t1, t2, return_exceptions=True)
        except Exception as exc:  # noqa: BLE001
            get_logger().debug("trojan relay closed: {}", exc)
        finally:
            c_writer.close()
            if ws_writer is not None:
                ws_writer.close()

    async def aclose(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self.local_url = None
