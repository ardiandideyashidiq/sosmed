"""Minimal pure-Python Trojan and VLESS over WebSocket-TLS local HTTP CONNECT bridge."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import os
import ssl
import struct
import uuid
from dataclasses import dataclass
from typing import Literal
from urllib.parse import parse_qs, unquote, urlsplit

from .logging import get_logger

_CHUNK_SIZE = 32768
_WS_PROXY_SCHEMES = ("trojan://", "vless://")


def is_ws_proxy_url(url: str | None) -> bool:
    """Return True if url uses a supported WebSocket tunnel scheme (trojan:// or vless://)."""
    return bool(url and url.strip().lower().startswith(_WS_PROXY_SCHEMES))


@dataclass(frozen=True, slots=True)
class WsProxyConfig:
    scheme: Literal["trojan", "vless"]
    server: str
    port: int
    secret: bytes
    path: str
    host_header: str
    sni: str
    use_tls: bool


def parse_ws_proxy_url(url: str) -> WsProxyConfig:
    """Parse a trojan:// or vless:// URI (WebSocket + TLS) into a WsProxyConfig."""
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in {"trojan", "vless"}:
        raise ValueError(f"expected trojan:// or vless:// URL, got {parsed.scheme!r}")
    raw_user = unquote(parsed.username or "")
    server = parsed.hostname or ""
    if not raw_user or not server:
        raise ValueError(f"{scheme}:// URL must include credentials and host")

    if scheme == "trojan":
        secret = hashlib.sha224(raw_user.encode("utf-8")).hexdigest().encode("ascii")
        literal_scheme: Literal["trojan", "vless"] = "trojan"
    else:
        secret = uuid.UUID(raw_user).bytes
        literal_scheme = "vless"

    port = parsed.port or 443
    qs = parse_qs(parsed.query)
    transport = (qs.get("type", ["ws"])[0] or "ws").lower()
    if transport != "ws":
        raise ValueError(f"unsupported {scheme} transport {transport!r}; only 'ws' is supported")
    security = (qs.get("security", ["tls"])[0] or "tls").lower()
    if security not in {"tls", "none"}:
        raise ValueError(f"unsupported {scheme} security {security!r}")
    path = qs.get("path", ["/"])[0] or "/"
    if not path.startswith("/"):
        path = "/" + path
    host_header = qs.get("host", [server])[0] or server
    sni = qs.get("sni", [host_header])[0] or host_header
    return WsProxyConfig(
        scheme=literal_scheme,
        server=server,
        port=port,
        secret=secret,
        path=path,
        host_header=host_header,
        sni=sni,
        use_tls=security == "tls",
    )


def _encode_target_address(target_host: str, target_port: int, *, scheme: str) -> bytes:
    """Encode target address/port for Trojan or VLESS CONNECT header."""
    if scheme == "trojan":
        host_bytes = target_host.encode("idna")
        if len(host_bytes) > 255:
            raise ValueError(f"target host too long: {target_host!r}")
        return b"\x03" + bytes([len(host_bytes)]) + host_bytes + struct.pack(">H", target_port)

    # VLESS puts port before address type (0x01=IPv4, 0x02=domain, 0x03=IPv6).
    port_bytes = struct.pack(">H", target_port)
    try:
        ip = ipaddress.ip_address(target_host)
    except ValueError:
        host_bytes = target_host.encode("idna")
        if len(host_bytes) > 255:
            raise ValueError(f"target host too long: {target_host!r}")
        return port_bytes + b"\x02" + bytes([len(host_bytes)]) + host_bytes
    atyp = b"\x01" if ip.version == 4 else b"\x03"
    return port_bytes + atyp + ip.packed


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
    if length:
        key_bytes = (mask * ((length + 3) >> 2))[:length]
        masked = (int.from_bytes(data, "big") ^ int.from_bytes(key_bytes, "big")).to_bytes(
            length, "big"
        )
    else:
        masked = b""
    return hdr + mask + masked


async def _ws_recv(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    write_lock: asyncio.Lock | None = None,
) -> bytes | None:
    """Read the next data payload from a WebSocket stream, handling control frames."""
    try:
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
                frame = _ws_encode(payload, opcode=0xA)
                if write_lock is not None:
                    async with write_lock:
                        writer.write(frame)
                        await writer.drain()
                else:
                    writer.write(frame)
                    await writer.drain()
                continue
            if opcode == 0xA:  # pong
                continue
            return payload
    except asyncio.IncompleteReadError:
        return None


class WsProxyBridge:
    """Localhost HTTP CONNECT server tunneling traffic over Trojan-WS-TLS or VLESS-WS-TLS."""

    def __init__(self, url: str) -> None:
        self.config = parse_ws_proxy_url(url)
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
            "{} bridge listening on {} -> {}:{}",
            self.config.scheme,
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

    def _build_tunnel_header(self, target_host: str, target_port: int) -> bytes:
        cfg = self.config
        addr = _encode_target_address(target_host, target_port, scheme=cfg.scheme)
        if cfg.scheme == "trojan":
            return cfg.secret + b"\r\n\x01" + addr + b"\r\n"
        return b"\x00" + cfg.secret + b"\x00\x01" + addr

    async def _open_tunnel(
        self, target_host: str, target_port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        cfg = self.config
        async with asyncio.timeout(15.0):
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

                ws_writer.write(_ws_encode(self._build_tunnel_header(target_host, target_port)))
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
            async with asyncio.timeout(10.0):
                head = await c_reader.readuntil(b"\r\n\r\n")
            first_line = head.splitlines()[0].decode("ascii", "replace")
            parts = first_line.split(" ", 2)
            if len(parts) < 2 or parts[0].upper() != "CONNECT":
                c_writer.write(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
                await c_writer.drain()
                return
            host, sep, port_s = parts[1].rpartition(":")
            if sep:
                target_host = host.strip("[]")
                target_port = int(port_s)
            else:
                target_host = parts[1].strip("[]")
                target_port = 443

            ws_reader, ws_writer = await self._open_tunnel(target_host, target_port)
            c_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await c_writer.drain()

            ws_write_lock = asyncio.Lock()

            async def client_to_ws() -> None:
                while True:
                    data = await c_reader.read(_CHUNK_SIZE)
                    if not data:
                        break
                    frame = _ws_encode(data)
                    async with ws_write_lock:
                        ws_writer.write(frame)
                        await ws_writer.drain()

            async def ws_to_client() -> None:
                need_vless_hdr = self.config.scheme == "vless"
                hdr_buf = bytearray()
                while True:
                    data = await _ws_recv(ws_reader, ws_writer, ws_write_lock)
                    if data is None:
                        break
                    if need_vless_hdr:
                        hdr_buf.extend(data)
                        if len(hdr_buf) < 2:
                            continue
                        total_hdr = 2 + hdr_buf[1]
                        if len(hdr_buf) < total_hdr:
                            continue
                        need_vless_hdr = False
                        data = bytes(hdr_buf[total_hdr:])
                        hdr_buf.clear()
                        if not data:
                            continue
                    c_writer.write(data)
                    await c_writer.drain()

            t1 = asyncio.create_task(client_to_ws())
            t2 = asyncio.create_task(ws_to_client())
            done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
            # If client half-closed cleanly (t1 done without error), let server->client (t2) finish,
            # bounded by a 30s timeout so a stalled upstream doesn't leak forever.
            if t1 in done and t1.exception() is None and t2 in pending:
                try:
                    async with asyncio.timeout(30.0):
                        await t2
                except TimeoutError:
                    t2.cancel()
                    await asyncio.gather(t2, return_exceptions=True)
            else:
                for t in pending:
                    t.cancel()
                await asyncio.gather(t1, t2, return_exceptions=True)
        except Exception as exc:  # noqa: BLE001
            get_logger().debug("{} relay closed: {}", self.config.scheme, exc)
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
