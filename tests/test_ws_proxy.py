"""Network-free tests for the pure-Python Trojan/VLESS WS-TLS bridge and proxy config."""

from __future__ import annotations

import asyncio
import hashlib
import struct
import uuid

import pytest

from sosmed.media.config import Settings
from sosmed.media.transport import (
    _ensure_proxy,
    _resolve_proxy_sync,
    close_shared_clients,
)
from sosmed.media.ws_proxy import parse_ws_proxy_url


def test_parse_trojan_url_full() -> None:
    cfg = parse_ws_proxy_url(
        "trojan://secretpass@example.com:8443"
        "?security=tls&type=ws&path=%2Ftrojan-ws&host=cdn.example.com&sni=sni.example.com#tag"
    )
    assert cfg.scheme == "trojan"
    assert cfg.server == "example.com"
    assert cfg.port == 8443
    assert cfg.path == "/trojan-ws"
    assert cfg.host_header == "cdn.example.com"
    assert cfg.sni == "sni.example.com"
    assert cfg.use_tls is True
    assert cfg.secret == hashlib.sha224(b"secretpass").hexdigest().encode("ascii")


def test_parse_vless_url_full() -> None:
    uid = "d878bbed-b36c-4330-9eb2-bfd903fe04ec"
    cfg = parse_ws_proxy_url(
        f"vless://{uid}@wti1.xmd.my.id:443"
        "?security=tls&type=ws&headerType=&path=%2Fvless-ws&host=wti1.xmd.my.id&sni=wti1.xmd.my.id&fp=#tag"
    )
    assert cfg.scheme == "vless"
    assert cfg.server == "wti1.xmd.my.id"
    assert cfg.port == 443
    assert cfg.path == "/vless-ws"
    assert cfg.host_header == "wti1.xmd.my.id"
    assert cfg.sni == "wti1.xmd.my.id"
    assert cfg.use_tls is True
    assert cfg.secret == uuid.UUID(uid).bytes


@pytest.mark.parametrize(
    "url",
    [
        "http://user@example.com:8080",
        "trojan://example.com:443?type=ws",
        "vless://not-a-uuid@example.com:443?type=ws",
        "vless://d878bbed-b36c-4330-9eb2-bfd903fe04ec@example.com:443?type=grpc",
        "trojan://pw@example.com:443?type=ws&security=reality",
    ],
)
def test_parse_ws_proxy_url_rejects_invalid(url: str) -> None:
    with pytest.raises(ValueError):
        parse_ws_proxy_url(url)


def test_settings_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SOSMED_PROXY", raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8080")
    assert Settings.from_env().proxy is None

    trojan_url = "trojan://pw@example.com:443?type=ws"
    monkeypatch.setenv("HTTPS_PROXY", trojan_url)
    assert Settings().proxy == trojan_url

    vless_url = "vless://d878bbed-b36c-4330-9eb2-bfd903fe04ec@example.com:443?type=ws"
    monkeypatch.setenv("HTTPS_PROXY", vless_url)
    assert Settings().proxy == vless_url

    monkeypatch.setenv("SOSMED_PROXY", "http://127.0.0.1:3128")
    assert Settings.from_env().proxy == "http://127.0.0.1:3128"


def _ws_server_frame(data: bytes) -> bytes:
    n = len(data)
    if n < 126:
        return bytes([0x82, n]) + data
    return struct.pack("!BBH", 0x82, 126, n) + data


async def _ws_read_masked_frame(reader: asyncio.StreamReader) -> bytes:
    b1, b2 = await reader.readexactly(2)
    assert (b1 & 0x0F) == 0x2
    assert (b2 & 0x80) == 0x80
    length = b2 & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", await reader.readexactly(2))
    mask = await reader.readexactly(4)
    payload = await reader.readexactly(length)
    return bytes(b ^ mask[i & 3] for i, b in enumerate(payload))


def test_trojan_bridge_connect_and_relay() -> None:
    asyncio.run(_run_bridge_test("trojan"))


def test_vless_bridge_connect_and_relay() -> None:
    asyncio.run(_run_bridge_test("vless"))


async def _run_bridge_test(scheme: str) -> None:
    seen_handshake: list[bytes] = []
    seen_hdr: list[bytes] = []
    uid = "d878bbed-b36c-4330-9eb2-bfd903fe04ec"

    async def fake_ws_server(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            hs = await reader.readuntil(b"\r\n\r\n")
            seen_handshake.append(hs)
            writer.write(
                b"HTTP/1.1 101 Switching Protocols\r\n"
                b"Upgrade: websocket\r\n"
                b"Connection: Upgrade\r\n\r\n"
            )
            await writer.drain()

            seen_hdr.append(await _ws_read_masked_frame(reader))
            payload = await _ws_read_masked_frame(reader)
            reply = b"ECHO:" + payload
            if scheme == "vless":
                # Include 2-byte VLESS response header (version=0, addons_len=2)
                writer.write(_ws_server_frame(b"\x00\x02ab" + reply))
            else:
                writer.write(_ws_server_frame(reply))
            await writer.drain()
        finally:
            writer.close()

    srv = await asyncio.start_server(fake_ws_server, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    cred = "mypw" if scheme == "trojan" else uid
    proxy_url = f"{scheme}://{cred}@127.0.0.1:{port}?security=none&type=ws&path=%2Fws&host=ws.local"

    settings = Settings(proxy=proxy_url)
    try:
        local_url = await _ensure_proxy(settings)
        assert local_url is not None
        assert local_url.startswith("http://127.0.0.1:")
        assert _resolve_proxy_sync(settings) == local_url

        proxy_port = int(local_url.rsplit(":", 1)[1])
        c_reader, c_writer = await asyncio.open_connection("127.0.0.1", proxy_port)
        c_writer.write(b"CONNECT target.example:443 HTTP/1.1\r\nHost: target.example:443\r\n\r\n")
        await c_writer.drain()
        connect_resp = await c_reader.readuntil(b"\r\n\r\n")
        assert connect_resp.startswith(b"HTTP/1.1 200")

        c_writer.write(b"ping")
        await c_writer.drain()
        echoed = await c_reader.readexactly(9)
        assert echoed == b"ECHO:ping"
        c_writer.close()

        assert b"GET /ws HTTP/1.1" in seen_handshake[0]
        assert b"Host: ws.local" in seen_handshake[0]

        if scheme == "trojan":
            expected_hdr = (
                hashlib.sha224(b"mypw").hexdigest().encode("ascii")
                + b"\r\n\x01\x03"
                + bytes([len(b"target.example")])
                + b"target.example"
                + struct.pack(">H", 443)
                + b"\r\n"
            )
        else:
            expected_hdr = (
                b"\x00"
                + uuid.UUID(uid).bytes
                + b"\x00\x01"
                + struct.pack(">H", 443)
                + b"\x02"
                + bytes([len(b"target.example")])
                + b"target.example"
            )
        assert seen_hdr[0] == expected_hdr
    finally:
        await close_shared_clients()
        srv.close()
        await srv.wait_closed()
        assert _resolve_proxy_sync(settings) is None


def test_trojan_bridge_survives_client_half_close() -> None:
    async def _run() -> None:
        async def fake_ws_server(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            try:
                await reader.readuntil(b"\r\n\r\n")
                writer.write(
                    b"HTTP/1.1 101 Switching Protocols\r\n"
                    b"Upgrade: websocket\r\n"
                    b"Connection: Upgrade\r\n\r\n"
                )
                await writer.drain()
                _ = await _ws_read_masked_frame(reader)  # trojan header
                req = await _ws_read_masked_frame(reader)
                await asyncio.sleep(0.05)
                writer.write(_ws_server_frame(b"RESP:" + req))
                writer.write(b"\x88\x00")
                await writer.drain()
            finally:
                writer.close()

        srv = await asyncio.start_server(fake_ws_server, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        settings = Settings(proxy=f"trojan://mypw@127.0.0.1:{port}?security=none&type=ws")
        try:
            local_url = await _ensure_proxy(settings)
            assert local_url is not None
            _, _, port_s = local_url.rpartition(":")
            c_reader, c_writer = await asyncio.open_connection("127.0.0.1", int(port_s))
            c_writer.write(b"CONNECT target.example:443 HTTP/1.1\r\n\r\n")
            await c_writer.drain()
            connect_resp = await c_reader.readuntil(b"\r\n\r\n")
            assert connect_resp.startswith(b"HTTP/1.1 200")
            c_writer.write(b"hello")
            await c_writer.drain()
            c_writer.write_eof()
            resp = await c_reader.readexactly(10)
            assert resp == b"RESP:hello"
            c_writer.close()
        finally:
            await close_shared_clients()
            srv.close()
            await srv.wait_closed()

    asyncio.run(_run())
