"""Tests for shared bytes-level extractors and LinkCache."""

from __future__ import annotations

import asyncio
import re

from sosmed.media.cache import LinkCache
from sosmed.media.extractors import (
    clean_caption,
    expand_shortlink,
    extract_og_meta,
    iter_json_scripts,
)
from sosmed.media.models import MediaKind, Platform, ResolvedLinks, ResolvedMediaItem


def test_iter_json_scripts_scans_bytes_with_filter() -> None:
    html = (
        b'<script data-sjs>{"skip":1}</script>'
        b'<script data-sjs>{"id":"123","url":"https://cdn/v.mp4"}</script>'
        b'<script data-sjs>not-json</script>'
    )
    hits = list(iter_json_scripts(html, marker=b"data-sjs>", contains=(b"123",)))
    assert hits == [{"id": "123", "url": "https://cdn/v.mp4"}]


def test_extract_og_meta_and_clean_caption() -> None:
    html = (
        b'<head><meta property="og:image" content="https://cdn/a.jpg&amp;x=1">'
        b'<meta property="og:description" content="  Hello &amp; world  "></head>'
    )
    img, desc = extract_og_meta(html)
    assert img == "https://cdn/a.jpg&x=1"
    assert desc == "Hello & world"
    assert clean_caption("  <b>hi</b> &amp; bye ", limit=10) == "<b>hi</b> "


def test_expand_shortlink_stops_on_pattern() -> None:
    class FakeProbeClient:
        def __init__(self) -> None:
            self.calls = 0

        async def probe_redirect(self, url: str, **kwargs):
            self.calls += 1
            if "s/abc" in url:
                return "https://www.reddit.com/r/sub/comments/xyz/post/"
            return url

    client = FakeProbeClient()
    resolved = asyncio.run(
        expand_shortlink(
            client,
            "https://www.reddit.com/r/sub/s/abc",
            stop_pattern=re.compile(r"/comments/[a-z0-9]+/"),
        )
    )
    assert resolved == "https://www.reddit.com/r/sub/comments/xyz/post/"
    assert client.calls == 1


def test_expand_shortlink_retries_transient_probe_timeout() -> None:
    """Regression: a proxied HEAD that times out once (empty-error 5s timeout
    on a Reddit /s/ link) must not abort expansion."""

    class FlakyProbeClient:
        def __init__(self) -> None:
            self.calls = 0

        async def probe_redirect(self, url: str, **kwargs):
            self.calls += 1
            if self.calls < 3:
                return None  # probe_redirect swallows timeouts as None
            return "https://www.reddit.com/r/sub/comments/xyz/post/"

    client = FlakyProbeClient()
    resolved = asyncio.run(
        expand_shortlink(
            client,
            "https://www.reddit.com/r/sub/s/abc",
            stop_pattern=re.compile(r"/comments/[a-z0-9]+/"),
            timeout=15.0,
            retries=2,
        )
    )
    assert resolved == "https://www.reddit.com/r/sub/comments/xyz/post/"
    assert client.calls == 3


def test_expand_shortlink_falls_back_to_get_when_probe_always_misses() -> None:
    from types import SimpleNamespace

    class DeadProbeClient:
        async def probe_redirect(self, url: str, **kwargs):
            return None

        async def get(self, url: str, **kwargs):
            if kwargs.get("fast") is False:
                raise RuntimeError("fast engine should be tried first")
            return SimpleNamespace(
                headers={"location": "https://www.reddit.com/r/sub/comments/xyz/post/"},
                url=url,
            )

    resolved = asyncio.run(
        expand_shortlink(
            DeadProbeClient(),
            "https://www.reddit.com/r/sub/s/abc",
            stop_pattern=re.compile(r"/comments/[a-z0-9]+/"),
            timeout=15.0,
            retries=1,
        )
    )
    assert resolved == "https://www.reddit.com/r/sub/comments/xyz/post/"


def test_expand_shortlink_falls_back_to_curl_get_when_fast_get_fails() -> None:
    from types import SimpleNamespace

    class CurlOnlyClient:
        async def probe_redirect(self, url: str, **kwargs):
            return None

        async def get(self, url: str, **kwargs):
            if kwargs.get("fast"):
                raise RuntimeError("fast engine blocked")
            return SimpleNamespace(
                headers={"location": "https://www.reddit.com/r/sub/comments/xyz/post/"},
                url=url,
            )

    resolved = asyncio.run(
        expand_shortlink(
            CurlOnlyClient(),
            "https://www.reddit.com/r/sub/s/abc",
            stop_pattern=re.compile(r"/comments/[a-z0-9]+/"),
            timeout=15.0,
            retries=0,
        )
    )
    assert resolved == "https://www.reddit.com/r/sub/comments/xyz/post/"


def test_link_cache_roundtrip(settings) -> None:
    LinkCache._mem.clear()
    cache = LinkCache(settings)
    links = ResolvedLinks(
        platform=Platform.X,
        via="syndication",
        items=[ResolvedMediaItem(url="https://pbs.twimg.com/a.jpg", filename="x_0.jpg", kind=MediaKind.PHOTO, image=True)],
        caption="hello",
    )
    cache.put("k1", links)
    mem_hit = cache.get("k1")
    assert mem_hit is not None
    assert mem_hit.items[0].url == "https://pbs.twimg.com/a.jpg"

    LinkCache._mem.clear()
    disk_hit = cache.get("k1")
    assert disk_hit is not None
    assert disk_hit.caption == "hello"
