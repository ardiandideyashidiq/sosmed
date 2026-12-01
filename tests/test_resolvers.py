"""Resolver behaviour tests using captured-shape protocol fakes."""

from __future__ import annotations

import asyncio

import pytest
from conftest import FakeClient, FakeResponse, json_script, make_ctx, sjs_block

from sosmed.media.errors import AuthRequired, ResolverFailed
from sosmed.media.resolvers.facebook import FacebookResolver
from sosmed.media.resolvers.facebook_marketplace import FacebookMarketplaceResolver
from sosmed.media.resolvers.instagram import InstagramResolver
from sosmed.media.resolvers.reddit import RedditResolver
from sosmed.media.resolvers.tiktok import TikTokResolver
from sosmed.media.resolvers.x import XResolver
from sosmed.media.resolvers.youtube import YouTubeResolver


def test_facebook_anonymous_relay_picks_url_matching_video_id(settings, provider) -> None:
    def relay(video_id: str, url: str) -> dict:
        return {
            "video": {"creation_story": {"short_form_video_context": {"playback_video": {
                "id": video_id, "browser_native_hd_url": url,
            }}}}
        }

    html = sjs_block(relay("123", "https://cdn/target.mp4")) + sjs_block(relay("999", "https://cdn/decoy.mp4"))
    client = FakeClient(get={"facebook.com/reel/123": FakeResponse(
        text=html, url="https://www.facebook.com/reel/123/"
    )})
    ctx = make_ctx(settings, provider, "facebook", "https://www.facebook.com/reel/123/", client)

    result = asyncio.run(FacebookResolver().resolve(ctx))

    assert result is not None
    assert result.via == "relay-data"
    assert result.urls == ["https://cdn/target.mp4"]
    assert client.downloads == ["https://cdn/target.mp4"]


def test_facebook_marketplace_extracts_photos_title_and_description(settings, provider) -> None:
    payload = {
        "viewer": {
            "marketplace_product_details_page": {
                "target": {
                    "id": "1755920652176025",
                    "listing_photos": [
                        {"image": {"uri": "https://cdn/one.jpg"}},
                        {"image": {"uri": "https://cdn/two.jpg"}},
                    ],
                },
                "marketplace_listing_renderable_target": {
                    "marketplace_listing_title": "Infinik hot 50"
                },
                "redacted_description": {"text": "Normal\nGaransi\nLokasi cebongan"},
            }
        }
    }
    client = FakeClient(get={"facebook.com/marketplace/item/": FakeResponse(
        text=sjs_block(payload), url="https://www.facebook.com/marketplace/item/1755920652176025/"
    )})
    ctx = make_ctx(
        settings, provider, "facebook",
        "https://www.facebook.com/marketplace/item/1755920652176025/",
        client,
    )

    result = asyncio.run(FacebookMarketplaceResolver().resolve(ctx))

    assert result is not None
    assert result.via == "marketplace-relay"
    assert result.urls == ["https://cdn/one.jpg", "https://cdn/two.jpg"]
    assert result.caption is not None
    assert "Infinik hot 50" in result.caption
    assert "Garansi" in result.caption


def test_facebook_logged_in_delivery_fragment_is_supported(settings, provider) -> None:
    obj = {"video": {"creation_story": {"attachments": [{"media": {
        "videoDeliveryResponseFragment": {"videoDeliveryResponse": {
            "id": "123",
            "progressive_urls": [{"progressive_url": "https://cdn/logged-in.mp4"}],
        }}
    }}]}}}
    client = FakeClient(get={"facebook.com/reel/123": FakeResponse(
        text=sjs_block(obj), url="https://www.facebook.com/reel/123/"
    )})
    ctx = make_ctx(settings, provider, "facebook", "https://www.facebook.com/reel/123/", client)

    result = asyncio.run(FacebookResolver().resolve(ctx))

    assert result is not None
    assert result.urls == ["https://cdn/logged-in.mp4"]


def test_facebook_logged_in_delivery_fragment_extracts_correlated_caption(settings, provider) -> None:
    feed = [
        {
            "message": {"text": "Other reel"},
            "video": {"id": "999"},
        },
        {
            "message": {"text": "Cat reel caption"},
            "attachments": [{"media": {
                "videoDeliveryResponseFragment": {"videoDeliveryResponse": {
                    "id": "123",
                    "progressive_urls": [{"progressive_url": "https://cdn/logged-in.mp4"}],
                }}
            }}],
        },
    ]
    client = FakeClient(get={"facebook.com/reel/123": FakeResponse(
        text=sjs_block(feed), url="https://www.facebook.com/reel/123/"
    )})
    ctx = make_ctx(settings, provider, "facebook", "https://www.facebook.com/reel/123/", client)

    result = asyncio.run(FacebookResolver().resolve(ctx))

    assert result is not None
    assert result.caption == "Cat reel caption"


def test_facebook_share_post_fallback_to_cookies_does_not_abort_early(settings, provider) -> None:
    decoy_chunk = sjs_block({"actor": {"photo_image": {"uri": "https://cdn/avatar.jpg"}}}).encode()
    story_chunk = sjs_block({
        "url": "https://www.facebook.com/permalink.php?story_fbid=pfbid02abc&id=1",
        "message": {"text": "Target post caption"},
        "attachments": [{"media": {"__typename": "Photo", "id": "777"}}],
    }).encode()
    photo_chunk = sjs_block({
        "id": "777",
        "photo_image": {"uri": "https://cdn/target.jpg"},
    }).encode()
    final_url = "https://www.facebook.com/permalink.php?story_fbid=pfbid02abc&id=1"

    class _StreamingFakeClient(FakeClient):
        async def stream_until(self, url, stop_check, *, headers=None, anon=False, **_kwargs):
            if anon:
                return b"<html><title>Log in to Facebook</title></html>", final_url
            buf = bytearray()
            for chunk in (decoy_chunk, story_chunk, photo_chunk):
                buf.extend(chunk)
                if stop_check(buf):
                    break
            return bytes(buf), final_url

    client = _StreamingFakeClient()
    client.cookies = object()  # type: ignore[assignment]
    ctx = make_ctx(settings, provider, "facebook", "https://www.facebook.com/share/p/193ftJ6odW/", client)

    result = asyncio.run(FacebookResolver().resolve(ctx))

    assert result is not None
    assert result.via == "relay-data"
    assert result.urls == ["https://cdn/target.jpg"]
    assert result.caption == "Target post caption"


def test_instagram_video_versions_are_used(settings, provider) -> None:
    data = {"__bbox": {"result": {"data": {"xig_polaris_media": {
        "if_not_gated_logged_out": {
            "video_versions": [
                {"url": "https://ig/small.mp4", "width": 540, "height": 960},
                {"url": "https://ig/large.mp4", "width": 1080, "height": 1920},
            ],
            "caption": {"text": "IG caption"},
        }
    }}}}}
    client = FakeClient(get={"instagram.com/reel/": FakeResponse(
        text=json_script(data), url="https://www.instagram.com/reel/abc/"
    )})
    ctx = make_ctx(settings, provider, "instagram", "https://www.instagram.com/reel/abc/", client)

    result = asyncio.run(InstagramResolver().resolve(ctx))

    assert result is not None
    assert result.via == "embedded-graphql"
    assert result.urls == ["https://ig/large.mp4"]
    assert result.caption == "IG caption"


def test_instagram_carousel_extracts_photos_and_caption(settings, provider) -> None:
    data = {"__bbox": {"result": {"data": {"xdt_api__v1__media__shortcode__web_info": {"items": [{
        "caption": {"text": "Carousel caption"},
        "carousel_media": [
            {"image_versions2": {"candidates": [
                {"url": "https://ig/1_sm.jpg", "width": 320, "height": 320},
                {"url": "https://ig/1_lg.jpg", "width": 1080, "height": 1080},
            ]}},
            {"image_versions2": {"candidates": [
                {"url": "https://ig/2_lg.jpg", "width": 1080, "height": 1350},
            ]}},
        ],
    }]}}}}}
    client = FakeClient(get={"instagram.com/p/": FakeResponse(
        text=json_script(data), url="https://www.instagram.com/p/DgCQYIQmi4X/"
    )})
    ctx = make_ctx(settings, provider, "instagram", "https://kkinstagram.com/p/DgCQYIQmi4X/", client)

    result = asyncio.run(InstagramResolver().resolve(ctx))

    assert result is not None
    assert result.urls == ["https://ig/1_lg.jpg", "https://ig/2_lg.jpg"]
    assert result.caption == "Carousel caption"


def _fake_ydl_factory(
    info_factory,
    *,
    captured_opts: list[dict] | None = None,
    error: Exception | None = None,
    write_ext: str | None = ".mp4",
    payload: bytes = b"video-bytes",
):
    class _FakeYdl:
        def __init__(self, opts: dict) -> None:
            self.opts = opts
            if captured_opts is not None:
                captured_opts.append(opts)

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def extract_info(self, url: str, download: bool = False) -> dict:
            if error is not None:
                raise error
            info = info_factory(url, download, self.opts)
            if download and write_ext is not None:
                outtmpl = self.opts["outtmpl"]
                target = outtmpl.replace("%(ext)s", write_ext.lstrip("."))
                from pathlib import Path

                p = Path(target)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(payload)
                info.setdefault("requested_downloads", [{"filepath": str(p)}])
            return info

    return _FakeYdl


def test_youtube_downloads_video_and_caption(settings, provider) -> None:
    captured: list[dict] = []
    factory = _fake_ydl_factory(
        lambda url, download, opts: {
            "title": "Test Video",
            "description": "Video description",
            "requested_formats": [
                {"url": "https://yt/1080.mp4"},
                {"url": "https://yt/a.m4a"},
            ],
        },
        captured_opts=captured,
    )
    client = FakeClient()
    ctx = make_ctx(settings, provider, "youtube", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", client)

    result = asyncio.run(YouTubeResolver(ydl_factory=factory).resolve(ctx))

    assert result is not None
    assert result.via == "yt-dlp"
    assert result.urls == ["https://yt/1080.mp4", "https://yt/a.m4a"]
    assert len(result.items) == 1
    assert result.items[0].path.name == "youtube_dQw4w9WgXcQ.mp4"
    assert result.items[0].path.is_file()
    assert result.items[0].mime == "video/mp4"
    assert result.caption == "Test Video\n\nVideo description"
    assert captured[0]["noplaylist"] is True
    assert captured[0]["merge_output_format"] == "mp4"


def test_youtube_music_prefers_opus_audio(settings, provider) -> None:
    captured: list[dict] = []
    factory = _fake_ydl_factory(
        lambda url, download, opts: {
            "title": "Track",
            "url": "https://yt/a.opus",
        },
        captured_opts=captured,
        write_ext=".opus",
        payload=b"opus-bytes",
    )
    ctx = make_ctx(
        settings, provider, "youtube",
        "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
        FakeClient(),
    )

    result = asyncio.run(YouTubeResolver(ydl_factory=factory).resolve(ctx))

    assert result is not None
    assert result.urls == ["https://yt/a.opus"]
    assert len(result.items) == 1
    assert result.items[0].path.suffix == ".opus"
    assert result.items[0].mime == "audio/opus"
    assert captured[0]["format"] == "bestaudio/best"
    assert captured[0]["postprocessors"][0]["preferredcodec"] == "opus"


def test_youtube_dry_run_returns_urls_without_download(settings, provider) -> None:
    seen_download: list[bool] = []

    def _info(url: str, download: bool, opts: dict) -> dict:
        seen_download.append(download)
        return {
            "title": "Dry Video",
            "requested_formats": [
                {"url": "https://yt/1080.mp4"},
                {"url": "https://yt/a.m4a"},
            ],
        }

    factory = _fake_ydl_factory(_info)
    ctx = make_ctx(
        settings, provider, "youtube",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        FakeClient(), dry_run=True,
    )

    result = asyncio.run(YouTubeResolver(ydl_factory=factory).resolve(ctx))

    assert result is not None
    assert seen_download == [False]
    assert result.items == []
    assert result.urls == ["https://yt/1080.mp4", "https://yt/a.m4a"]


def test_youtube_forwards_proxy_and_in_memory_cookies(settings, provider) -> None:
    from http.cookiejar import Cookie, MozillaCookieJar
    from pathlib import Path

    from sosmed.media.auth import _MEMORY_COOKIES, clear_memory_cookies
    from sosmed.media.models import Platform

    jar = MozillaCookieJar()
    jar.set_cookie(
        Cookie(
            version=0, name="SID", value="secret", port=None, port_specified=False,
            domain=".youtube.com", domain_specified=True, domain_initial_dot=True,
            path="/", path_specified=True, secure=True, expires=None, discard=True,
            comment=None, comment_url=None, rest={},
        )
    )
    _MEMORY_COOKIES[Platform.YOUTUBE] = (jar, "fp")
    captured: list[dict] = []
    seen_cookie_contents: list[str] = []

    def _info(url: str, download: bool, opts: dict) -> dict:
        cpath = Path(opts["cookiefile"])
        seen_cookie_contents.append(cpath.read_text())
        return {"title": "OK", "url": "https://yt/v.mp4"}

    client = FakeClient()
    client.proxy_url = "http://127.0.0.1:9999"  # type: ignore[attr-defined]
    factory = _fake_ydl_factory(_info, captured_opts=captured)
    ctx = make_ctx(
        settings, provider, "youtube",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        client, dry_run=True,
    )
    try:
        result = asyncio.run(YouTubeResolver(ydl_factory=factory).resolve(ctx))
    finally:
        clear_memory_cookies()

    assert result is not None
    assert captured[0]["proxy"] == "http://127.0.0.1:9999"
    assert "SID" in seen_cookie_contents[0]
    assert not Path(captured[0]["cookiefile"]).exists()


def test_youtube_skips_live_path(settings, provider) -> None:
    ctx = make_ctx(settings, provider, "youtube", "https://www.youtube.com/live/da-WFG3W9ZI", FakeClient())
    assert asyncio.run(YouTubeResolver().resolve(ctx)) is None


def test_youtube_rejects_live_stream_metadata(settings, provider) -> None:
    factory = _fake_ydl_factory(
        lambda url, download, opts: {"title": "Live Stream", "is_live": True, "url": "https://yt/live.m3u8"}
    )
    ctx = make_ctx(settings, provider, "youtube", "https://www.youtube.com/watch?v=da-WFG3W9ZI", FakeClient())

    with pytest.raises(ResolverFailed, match="live streams are not supported"):
        asyncio.run(YouTubeResolver(ydl_factory=factory).resolve(ctx))


def test_youtube_maps_bot_check_to_auth_required(settings, provider) -> None:
    from yt_dlp.utils import DownloadError

    factory = _fake_ydl_factory(
        lambda url, download, opts: {},
        error=DownloadError("ERROR: Sign in to confirm you're not a bot"),
    )
    ctx = make_ctx(settings, provider, "youtube", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", FakeClient())

    with pytest.raises(AuthRequired):
        asyncio.run(YouTubeResolver(ydl_factory=factory).resolve(ctx))


def test_youtube_error_containing_age_substring_maps_to_resolver_failed(settings, provider) -> None:
    from yt_dlp.utils import DownloadError

    factory = _fake_ydl_factory(
        lambda url, download, opts: {},
        error=DownloadError("HTTP Error 403: Forbidden on watch page"),
    )
    ctx = make_ctx(settings, provider, "youtube", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", FakeClient())

    with pytest.raises(ResolverFailed):
        asyncio.run(YouTubeResolver(ydl_factory=factory).resolve(ctx))


def test_youtube_rejects_oversized_download(settings, provider) -> None:
    from dataclasses import replace

    from sosmed.media.errors import FetchError

    small_settings = replace(settings, max_bytes=5)
    factory = _fake_ydl_factory(
        lambda url, download, opts: {"title": "Big", "url": "https://yt/big.mp4"},
        payload=b"0123456789",
    )
    ctx = make_ctx(small_settings, provider, "youtube", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", FakeClient())

    with pytest.raises(FetchError, match="refusing to write more than 5 bytes"):
        asyncio.run(YouTubeResolver(ydl_factory=factory).resolve(ctx))


def test_reddit_prefers_oauth_when_bearer_is_available(settings, provider) -> None:
    listing = [{"data": {"children": [{"data": {
        "url": "https://i.redd.it/pic.jpg", "is_video": False, "title": "Reddit title",
    }}]}}]
    client = FakeClient(
        get={"reddit.com/r/ReZero/s/": FakeResponse(
            url="https://www.reddit.com/r/ReZero/comments/abc123/post/"
        )},
        json={"oauth.reddit.com/comments/abc123": listing},
        bearer="fake-token",
    )
    ctx = make_ctx(settings, provider, "reddit", "https://www.reddit.com/r/ReZero/s/abc123", client)

    result = asyncio.run(RedditResolver().resolve(ctx))

    assert result is not None
    assert result.via == "oauth"
    assert result.urls == ["https://i.redd.it/pic.jpg"]
    assert result.caption == "Reddit title"


def test_reddit_extracts_crosspost_video(settings, provider) -> None:
    listing = [{"data": {"children": [{"data": {
        "url": "https://v.redd.it/abc",
        "is_video": False,
        "title": "Crosspost cat",
        "crosspost_parent_list": [{
            "is_video": True,
            "media": {"reddit_video": {"fallback_url": "https://v.redd.it/abc/CMAF_720.mp4"}},
        }],
    }}]}}]
    client = FakeClient(json={"old.reddit.com/comments/xyz123": listing})
    ctx = make_ctx(settings, provider, "reddit", "https://www.reddit.com/r/Kucing/comments/xyz123/post/", client)

    result = asyncio.run(RedditResolver().resolve(ctx))

    assert result is not None
    assert result.urls == ["https://v.redd.it/abc/CMAF_720.mp4"]
    assert result.caption == "Crosspost cat"


def test_reddit_returns_text_only_post(settings, provider) -> None:
    listing = [{"data": {"children": [{"data": {
        "is_self": True,
        "title": "Prompt guide",
        "selftext": "Isi tulisan panjang tanpa gambar.",
        "url": "https://www.reddit.com/r/ArtCraftAI/comments/1y80egb/prompt_guide/",
    }}]}}]
    client = FakeClient(json={"old.reddit.com/comments/1y80egb": listing})
    ctx = make_ctx(settings, provider, "reddit", "https://rxddit.com/r/ArtCraftAI/comments/1y80egb/", client)

    result = asyncio.run(RedditResolver().resolve(ctx))

    assert result is not None
    assert bool(result) is True
    assert result.items == []
    assert result.urls == []
    assert result.caption == "Prompt guide\n\nIsi tulisan panjang tanpa gambar."


def test_reddit_raises_when_neither_media_nor_text(settings, provider) -> None:
    listing = [{"data": {"children": [{"data": {
        "title": "",
        "selftext": "",
        "url": "https://www.reddit.com/r/ArtCraftAI/comments/empty1/",
    }}]}}]
    client = FakeClient(json={"old.reddit.com/comments/empty1": listing})
    ctx = make_ctx(settings, provider, "reddit", "https://www.reddit.com/r/ArtCraftAI/comments/empty1/", client)

    with pytest.raises(ResolverFailed):
        asyncio.run(RedditResolver().resolve(ctx))


def test_reddit_shortlink_redirect_without_trailing_slash(settings, provider) -> None:
    listing = [{"data": {"children": [{"data": {
        "is_self": True,
        "title": "Shortlink title",
        "selftext": "Shortlink body",
        "url": "https://www.reddit.com/r/Android/comments/1y66e3w/shortlink_title/",
    }}]}}]
    client = FakeClient(
        get={"redd.it/1y66e3w": FakeResponse(
            url="https://www.reddit.com/comments/1y66e3w"
        )},
        json={"old.reddit.com/comments/1y66e3w": listing},
    )
    ctx = make_ctx(settings, provider, "reddit", "https://redd.it/1y66e3w", client)

    result = asyncio.run(RedditResolver().resolve(ctx))

    assert result is not None
    assert result.caption == "Shortlink title\n\nShortlink body"


def test_reddit_falls_back_to_vxreddit_when_json_endpoints_fail(settings, provider) -> None:
    from sosmed.media.errors import FetchError

    long_desc = "x" * 600
    vx_html = (
        '<html><head>'
        '<meta property="og:title" content="lmao" />'
        f'<meta property="og:description" content="{long_desc}" />'
        '<meta property="og:image" content="https://i.redd.it/zk7jkfaskt4i1.png" />'
        '</head></html>'
    )

    class BlockedJsonClient(FakeClient):
        async def json(self, url: str, **kwargs) -> object:
            raise FetchError(f"GET {url} -> HTTP 403")

    client = BlockedJsonClient(
        get={"vxreddit.com/comments/1y9ksu0": FakeResponse(text=vx_html)},
    )
    ctx = make_ctx(
        settings, provider, "reddit",
        "https://rxddit.com/r/GeminiAI/comments/1y9ksu0/lmao/",
        client,
    )

    result = asyncio.run(RedditResolver().resolve(ctx))

    assert result is not None
    assert result.via == "vxreddit"
    assert result.urls == ["https://i.redd.it/zk7jkfaskt4i1.png"]
    assert result.caption == f"lmao\n\n{long_desc}"


def test_reddit_share_link_survives_probe_and_fast_get_failure(settings, provider) -> None:
    """Regression for the /s/ 45vKJJxuD5 failure: probe timed out, fast GET
    timed out, resolver returned no result. The curl/cookie GET must rescue it."""
    from sosmed.media.errors import FetchError

    listing = [{"data": {"children": [{"data": {
        "is_self": True,
        "title": "anathema: native macOS 27 kernel and boot",
        "selftext": "Body text",
        "url": "https://www.reddit.com/r/hackintosh/comments/1y9p7r0/post/",
    }}]}}]

    class CurlRescueClient(FakeClient):
        async def probe_redirect(self, url: str, **kwargs):
            return None  # timed out, as in production

        async def get(self, url: str, **kwargs):
            if kwargs.get("fast"):
                raise FetchError(f"GET {url}: ReadTimeout()")
            return FakeResponse(
                url="https://www.reddit.com/r/hackintosh/s/45vKJJxuD5",
                headers={"location": "https://www.reddit.com/r/hackintosh/comments/1y9p7r0/post/"},
            )

    client = CurlRescueClient(json={"old.reddit.com/comments/1y9p7r0": listing})
    ctx = make_ctx(
        settings, provider, "reddit",
        "https://www.reddit.com/r/hackintosh/s/45vKJJxuD5",
        client,
    )

    result = asyncio.run(RedditResolver().resolve(ctx))

    assert result is not None
    assert "anathema" in (result.caption or "")


def test_reddit_uses_cookie_json_when_fast_json_is_blocked(settings, provider) -> None:
    """Anonymous fast JSON returns 403 from datacenter egress; the session
    cookie path (fast=False) returns the real listing."""
    from sosmed.media.errors import FetchError

    listing = [{"data": {"children": [{"data": {
        "url": "https://i.redd.it/ballerina.jpg", "is_video": False, "title": "Ballerinas",
    }}]}}]

    class CookieJsonClient(FakeClient):
        async def json(self, url: str, **kwargs):
            if kwargs.get("fast"):
                raise FetchError(f"GET {url} -> HTTP 403")
            return listing

    client = CookieJsonClient()
    ctx = make_ctx(
        settings, provider, "reddit",
        "https://www.reddit.com/r/SipsTea/comments/1y6mrva/post/",
        client,
    )

    result = asyncio.run(RedditResolver().resolve(ctx))

    assert result is not None
    assert result.via == "cookie-json"
    assert result.urls == ["https://i.redd.it/ballerina.jpg"]


def test_x_syndication_media_details(settings, provider) -> None:
    client = FakeClient(json={"cdn.syndication.twimg.com": {
        "text": "X caption",
        "mediaDetails": [{"media_url_https": "https://pbs.twimg.com/photo.jpg"}],
    }})
    ctx = make_ctx(settings, provider, "x", "https://x.com/user/status/123", client)

    result = asyncio.run(XResolver().resolve(ctx))

    assert result is not None
    assert result.urls == ["https://pbs.twimg.com/photo.jpg"]
    assert result.caption == "X caption"


def test_tiktok_ssr_playaddr(settings, provider) -> None:
    html = '<script id="SIGI_STATE">{"ItemModule":{"abc":{"desc":"TT caption","video":{"playAddr":"https://tt/video.mp4"}}}}</script>'
    client = FakeClient(get={"tiktok.com/@u/video/": FakeResponse(text=html)})
    ctx = make_ctx(settings, provider, "tiktok", "https://www.tiktok.com/@u/video/abc", client)

    result = asyncio.run(TikTokResolver().resolve(ctx))

    assert result is not None
    assert result.via == "tiktok-ssr"
    assert result.urls == ["https://tt/video.mp4"]
    assert result.caption == "TT caption"


def test_tiktok_third_party_is_opt_in(settings, provider) -> None:
    client = FakeClient(get={"tiktok.com/@u/video/": FakeResponse(text="<html>slardar</html>")})
    ctx = make_ctx(settings, provider, "tiktok", "https://www.tiktok.com/@u/video/abc", client)
    with pytest.raises(AuthRequired):
        asyncio.run(TikTokResolver().resolve(ctx))


def test_tiktok_third_party_fallback_when_enabled(settings, provider) -> None:
    client = FakeClient(
        get={"tiktok.com/@u/video/": FakeResponse(text="<html>slardar</html>")},
        json={"tikwm.com/api/": {"code": 0, "data": {"hdplay": "https://tt/hd.mp4"}}},
    )
    ctx = make_ctx(
        settings, provider, "tiktok", "https://www.tiktok.com/@u/video/abc",
        client, allow_third_party=True,
    )

    result = asyncio.run(TikTokResolver().resolve(ctx))

    assert result is not None
    assert result.via == "tikwm-fallback"
    assert result.urls == ["https://tt/hd.mp4"]
    assert result.warnings
