"""Pure parsing helpers — the foundation every resolver relies on."""

from __future__ import annotations

from sosmed.media.transport import (
    balanced_object,
    embedded_query_data,
    find_blocks,
    first_block,
    host_of,
    walk_blocks,
)


def test_balanced_object_handles_nested_braces_and_strings() -> None:
    text = 'prefix marker {"a": {"b": "}"}, "n": 2} trailing'
    assert balanced_object(text, "marker") == {"a": {"b": "}"}, "n": 2}


def test_embedded_query_data_collects_bbox_results_recursively() -> None:
    payload = {"x": {"__bbox": {"result": {"data": {"platform": "x"}}}}}
    assert embedded_query_data(payload) == [{"platform": "x"}]


def test_walk_blocks_finds_objects_and_reports_paths() -> None:
    blocks = [{"a": [{"target": 1, "other": {"target": 2}}]}]
    hits = walk_blocks(blocks, lambda obj: "target" in obj)
    assert [path for path, _ in hits] == [".a[0]", ".a[0].other"]
    assert [obj["target"] for _, obj in hits] == [1, 2]


def test_find_blocks_and_first_block_preserve_preorder() -> None:
    blocks = [{"a": [{"target": 1, "other": {"target": 2}}]}]
    hits = find_blocks(blocks, lambda obj: "target" in obj)
    assert [obj["target"] for obj in hits] == [1, 2]
    first = first_block(blocks, lambda obj: "target" in obj)
    assert first is not None and first["target"] == 1
    assert first_block(blocks, lambda obj: "missing" in obj) is None


def test_balanced_object_handles_script_tag_and_non_dict_error() -> None:
    import pytest

    html = '<script id="SIGI_STATE">{"k": [1, 2]}</script><div>tail</div>'
    assert balanced_object(html, "SIGI_STATE") == {"k": [1, 2]}
    with pytest.raises(ValueError, match="no '\\{'"):
        balanced_object("marker without brace", "marker")


def test_host_of_strips_www_and_returns_lowercase() -> None:
    assert host_of("https://WWW.Example.COM/path") == "example.com"


def test_download_reports_progress(monkeypatch, tmp_path) -> None:
    import asyncio
    from contextlib import asynccontextmanager
    from typing import ClassVar

    from sosmed.media.config import Settings
    from sosmed.media.transport import Client

    class FakeStream:
        status_code = 200
        headers: ClassVar[dict[str, str]] = {"content-length": "6", "content-type": "video/mp4"}

        async def aiter_bytes(self, size: int | None = None):
            yield b"abc"
            yield b"def"

    class FakeHttpx:
        @asynccontextmanager
        async def stream(self, *args, **kwargs):
            yield FakeStream()

    monkeypatch.setattr("sosmed.media.transport._get_httpx_client", lambda _s: FakeHttpx())
    client = Client(Settings(verbose=False))
    seen: list[tuple[int, int]] = []

    path = asyncio.run(
        client.download(
            "https://example.com/v.mp4",
            tmp_path / "v.bin",
            progress=lambda d, t: seen.append((d, t)),
        )
    )

    assert path.name == "v.mp4"  # extension sniffed from Content-Type
    assert path.read_bytes() == b"abcdef"
    assert seen == [(3, 6), (6, 6)]


def test_download_resumes_with_range_on_remote_protocol_error(monkeypatch, tmp_path) -> None:
    import asyncio
    from contextlib import asynccontextmanager

    import httpx

    from sosmed.media.config import Settings
    from sosmed.media.transport import Client

    seen_ranges: list[str | None] = []

    class FlakyStream1:
        status_code = 200
        headers = httpx.Headers({"content-length": "6", "content-type": "video/mp4"})

        async def aiter_bytes(self, size: int | None = None):
            yield b"abc"
            raise httpx.RemoteProtocolError("peer closed connection")

    class ResumeStream2:
        status_code = 206
        headers = httpx.Headers(
            {"content-length": "3", "content-range": "bytes 3-5/6", "content-type": "video/mp4"}
        )

        async def aiter_bytes(self, size: int | None = None):
            yield b"def"

    class FakeHttpx:
        @asynccontextmanager
        async def stream(self, method, url, headers=None, **kwargs):
            seen_ranges.append((headers or {}).get("Range"))
            yield FlakyStream1() if len(seen_ranges) == 1 else ResumeStream2()

    monkeypatch.setattr("sosmed.media.transport._get_httpx_client", lambda _s: FakeHttpx())
    client = Client(Settings(verbose=False))
    seen: list[tuple[int, int]] = []

    path = asyncio.run(
        client.download(
            "https://example.com/v.mp4",
            tmp_path / "v.bin",
            progress=lambda d, t: seen.append((d, t)),
        )
    )

    assert seen_ranges == [None, "bytes=3-"]
    assert path.name == "v.mp4"
    assert path.read_bytes() == b"abcdef"
    assert seen == [(3, 6), (6, 6)]
