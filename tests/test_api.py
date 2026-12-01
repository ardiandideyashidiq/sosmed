"""Public API tests: platform detection, orchestration and the resolver chain."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Self

import pytest
from conftest import make_ctx

from sosmed.media import api
from sosmed.media.config import Settings
from sosmed.media.errors import MediaNotFound, ResolverFailed, UnsupportedPlatform
from sosmed.media.models import (
    AuthTier,
    MediaItem,
    MediaKind,
    MediaRequest,
    MediaResult,
    Platform,
)
from sosmed.media.registry import ResolverRegistry


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.youtube.com/watch?v=x", Platform.YOUTUBE),
        ("https://youtu.be/x", Platform.YOUTUBE),
        ("https://www.facebook.com/reel/1", Platform.FACEBOOK),
        ("https://web.facebook.com/reel/1", Platform.FACEBOOK),
        ("https://www.instagram.com/reel/x", Platform.INSTAGRAM),
        ("https://kkinstagram.com/reel/x", Platform.INSTAGRAM),
        ("https://d.kkinstagram.com/reel/x", Platform.INSTAGRAM),
        ("https://www.tiktok.com/@u/video/1", Platform.TIKTOK),
        ("https://t.tiktok.com/i18n/share/video/1", Platform.TIKTOK),
        ("https://vxtiktok.com/@u/video/1", Platform.TIKTOK),
        ("https://www.reddit.com/r/x/comments/y/z", Platform.REDDIT),
        ("https://sh.reddit.com/r/x/comments/y/z", Platform.REDDIT),
        ("https://vxreddit.com/r/x/comments/y/z", Platform.REDDIT),
        ("https://x.com/u/status/1", Platform.X),
        ("https://twitter.com/u/status/1", Platform.X),
        ("https://fixvx.com/u/status/1", Platform.X),
        ("https://mobile.x.com/u/status/1", Platform.X),
    ],
)
def test_detect_platform(url: str, expected: Platform) -> None:
    assert api.detect_platform(url) is expected


def test_detect_platform_rejects_unknown_host() -> None:
    with pytest.raises(UnsupportedPlatform):
        api.detect_platform("https://example.com/post/1")


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/live/da-WFG3W9ZI",
        "https://m.youtube.com/live/da-WFG3W9ZI?si=abc",
        "https://www.youtube.com/live",
        "https://www.youtube.com/LIVE/da-WFG3W9ZI",
    ],
)
def test_detect_platform_rejects_youtube_live(url: str) -> None:
    with pytest.raises(UnsupportedPlatform):
        api.detect_platform(url)


class _FakeClient:
    bearer = None

    def __init__(self, *args: object, **kwargs: object) -> None:
        return None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


class _OkResolver:
    name = "ok"
    platforms = frozenset({Platform.YOUTUBE})

    async def resolve(self, ctx):
        return MediaResult(platform=ctx.platform, via=self.name, urls=["https://media"])


class _FailingResolver:
    name = "always-fails"
    platforms = frozenset({Platform.YOUTUBE})

    async def resolve(self, ctx):
        raise ResolverFailed(self.name, "boom")


def test_fetch_media_uses_registry_without_network(monkeypatch, settings: Settings) -> None:
    monkeypatch.setattr(api, "_settings", settings)
    monkeypatch.setattr(api, "_registry", ResolverRegistry([_OkResolver()]))
    monkeypatch.setattr(api, "Client", _FakeClient)

    result = api.fetch_media(MediaRequest(url="https://www.youtube.com/watch?v=abc"))

    assert result.via == "ok"
    assert result.urls == ["https://media"]
    assert result.source_url == "https://www.youtube.com/watch?v=abc"


def test_fetch_media_async_returns_same_contract(monkeypatch, settings: Settings) -> None:
    monkeypatch.setattr(api, "_settings", settings)
    monkeypatch.setattr(api, "_registry", ResolverRegistry([_OkResolver()]))
    monkeypatch.setattr(api, "Client", _FakeClient)

    result = asyncio.run(api.fetch_media_async(MediaRequest(url="https://youtu.be/abc")))

    assert result.via == "ok"


class _FileResolver:
    name = "file"
    platforms = frozenset({Platform.YOUTUBE})

    def __init__(self, path: Path) -> None:
        self.path = path
        self.calls = 0

    async def resolve(self, ctx):
        self.calls += 1
        return MediaResult(
            platform=Platform.YOUTUBE,
            via=self.name,
            items=[
                MediaItem(
                    MediaKind.VIDEO, self.path, "https://cdn/video.mp4", "video/mp4",
                    self.path.stat().st_size,
                )
            ],
        )


def test_fetch_media_caches_results(monkeypatch, settings: Settings, tmp_path: Path) -> None:

    media = tmp_path / "video.mp4"
    media.write_bytes(b"data")
    resolver = _FileResolver(media)
    monkeypatch.setattr(api, "_settings", settings)
    monkeypatch.setattr(api, "_registry", ResolverRegistry([resolver]))
    monkeypatch.setattr(api, "Client", _FakeClient)
    request = MediaRequest(url="https://www.youtube.com/watch?v=abc")

    first = api.fetch_media(request)
    second = api.fetch_media(request)

    assert resolver.calls == 1
    assert "served from cache" not in first.warnings
    assert "served from cache" in second.warnings
    assert second.items[0].path.exists()
    assert second.items[0].path.read_bytes() == b"data"


def test_canonical_url_drops_tracking_params() -> None:
    from sosmed.media.cache import canonical_url

    url = (
        "https://www.facebook.com/marketplace/item/1755920652176025/"
        "?ref=browse_tab&referral_code=top_picks&utm_source=ig&fbclid=xyz"
    )
    assert canonical_url(url) == "https://www.facebook.com/marketplace/item/1755920652176025"


def test_registry_opens_circuit_after_three_failures(settings, provider) -> None:
    failing, ok = _FailingResolver(), _OkResolver()
    registry = ResolverRegistry([failing, ok])

    for _ in range(3):
        ctx = make_ctx(settings, provider, Platform.YOUTUBE, "https://youtu.be/abc", _FakeClient())
        assert asyncio.run(registry.resolve(ctx)).via == "ok"

    health = registry._health[("always-fails", Platform.YOUTUBE)]
    assert health.failures == 3
    assert health.open_until > time.monotonic()
    ctx = make_ctx(settings, provider, Platform.YOUTUBE, "https://youtu.be/abc", _FakeClient())
    assert asyncio.run(registry.resolve(ctx)).via == "ok"
    assert health.failures == 3  # skipped during cooldown, not incremented


def test_registry_raises_media_not_found_when_nothing_works(settings, provider) -> None:
    registry = ResolverRegistry([_FailingResolver()])
    ctx = make_ctx(settings, provider, Platform.YOUTUBE, "https://youtu.be/abc", _FakeClient())
    with pytest.raises(MediaNotFound):
        asyncio.run(registry.resolve(ctx))


def test_fetch_media_dry_run_uses_link_cache(monkeypatch, settings: Settings) -> None:
    resolver = _OkResolver()
    calls = 0
    orig = resolver.resolve

    async def counted(ctx):
        nonlocal calls
        calls += 1
        return await orig(ctx)

    resolver.resolve = counted  # type: ignore[method-assign]
    monkeypatch.setattr(api, "_settings", settings)
    monkeypatch.setattr(api, "_registry", ResolverRegistry([resolver]))
    monkeypatch.setattr(api, "Client", _FakeClient)
    req = MediaRequest(url="https://www.youtube.com/watch?v=linkcache123", dry_run=True)

    first = api.fetch_media(req)
    second = api.fetch_media(req)

    assert calls == 1
    assert first.urls == ["https://media"]
    assert second.urls == ["https://media"]


def test_fetch_media_yt_dlp_skips_link_cache_on_download(
    monkeypatch, settings: Settings, tmp_path: Path
) -> None:
    calls = 0

    class _YtDlpStubResolver:
        name = "yt-dlp"
        platforms = frozenset({Platform.YOUTUBE})
        min_tier = AuthTier.NONE

        async def resolve(self, ctx):
            nonlocal calls
            calls += 1
            if ctx.request.dry_run:
                return MediaResult(
                    platform=Platform.YOUTUBE,
                    via=self.name,
                    urls=["https://yt/video_only.mp4", "https://yt/audio_only.m4a"],
                )
            out = tmp_path / "youtube_muxed.mp4"
            out.write_bytes(b"muxed-mp4")
            return MediaResult(
                platform=Platform.YOUTUBE,
                via=self.name,
                urls=["https://yt/video_only.mp4", "https://yt/audio_only.m4a"],
                items=[
                    MediaItem(
                        kind=MediaKind.VIDEO,
                        path=out,
                        source_url="https://yt/video_only.mp4",
                        mime="video/mp4",
                        size=9,
                    )
                ],
            )

    monkeypatch.setattr(api, "_settings", settings)
    monkeypatch.setattr(api, "_registry", ResolverRegistry([_YtDlpStubResolver()]))
    monkeypatch.setattr(api, "Client", _FakeClient)

    dry = api.fetch_media(MediaRequest(url="https://www.youtube.com/watch?v=ytdlp123", dry_run=True))
    full = api.fetch_media(MediaRequest(url="https://www.youtube.com/watch?v=ytdlp123", dry_run=False))

    assert dry.items == []
    assert calls == 2
    assert len(full.items) == 1
    assert full.items[0].path.read_bytes() == b"muxed-mp4"
