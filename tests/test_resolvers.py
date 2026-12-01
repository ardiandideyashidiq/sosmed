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


def test_youtube_uses_innertube_direct_url(settings, provider) -> None:
    client = FakeClient(
        get={"youtube.com/watch": FakeResponse(text='{"INNERTUBE_API_KEY":"KEY"}')},
        post={"youtubei/v1/player": {
            "playabilityStatus": {"status": "OK"},
            "streamingData": {"formats": [{"itag": 18, "mimeType": "video/mp4",
                                           "url": "https://yt/video.mp4"}]},
        }},
    )
    ctx = make_ctx(settings, provider, "youtube", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", client)

    result = asyncio.run(YouTubeResolver().resolve(ctx))

    assert result is not None
    assert result.via == "innertube-android"
    assert result.urls == ["https://yt/video.mp4"]


def test_youtube_music_prefers_opus_audio(settings, provider) -> None:
    client = FakeClient(
        get={"youtube.com/watch": FakeResponse(text='{"INNERTUBE_API_KEY":"KEY"}')},
        post={"youtubei/v1/player": {
            "playabilityStatus": {"status": "OK"},
            "streamingData": {
                "formats": [{"itag": 18, "mimeType": "video/mp4", "url": "https://yt/video.mp4"}],
                "adaptiveFormats": [
                    {"itag": 140, "mimeType": 'audio/mp4; codecs="mp4a.40.2"', "bitrate": 131000, "url": "https://yt/a.m4a"},
                    {"itag": 251, "mimeType": 'audio/webm; codecs="opus"', "bitrate": 150000, "url": "https://yt/a.opus"},
                ],
            },
        }},
    )
    ctx = make_ctx(
        settings, provider, "youtube",
        "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
        client, dry_run=True,
    )

    result = asyncio.run(YouTubeResolver().resolve(ctx))

    assert result is not None
    assert result.urls == ["https://yt/a.opus"]


def test_youtube_prefers_highest_adaptive_quality(settings, provider) -> None:
    client = FakeClient(
        get={"youtube.com/watch": FakeResponse(text='{"INNERTUBE_API_KEY":"KEY"}')},
        post={"youtubei/v1/player": {
            "playabilityStatus": {"status": "OK"},
            "streamingData": {
                "formats": [{"itag": 18, "height": 360, "mimeType": "video/mp4", "url": "https://yt/360.mp4"}],
                "adaptiveFormats": [
                    {"itag": 136, "height": 720, "bitrate": 1200000, "mimeType": 'video/mp4; codecs="avc1.4d401f"', "url": "https://yt/720.mp4"},
                    {"itag": 248, "height": 1080, "bitrate": 2600000, "mimeType": 'video/webm; codecs="vp9"', "url": "https://yt/1080.webm"},
                    {"itag": 137, "height": 1080, "bitrate": 2400000, "mimeType": 'video/mp4; codecs="avc1.640028"', "url": "https://yt/1080.mp4"},
                    {"itag": 251, "bitrate": 160000, "mimeType": 'audio/webm; codecs="opus"', "url": "https://yt/a.opus"},
                    {"itag": 140, "bitrate": 131000, "mimeType": 'audio/mp4; codecs="mp4a.40.2"', "url": "https://yt/a.m4a"},
                ],
            },
        }},
    )
    ctx = make_ctx(
        settings, provider, "youtube",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        client, dry_run=True,
    )

    result = asyncio.run(YouTubeResolver().resolve(ctx))

    assert result is not None
    assert result.urls == ["https://yt/1080.mp4", "https://yt/a.m4a"]
    assert settings.max_bytes == 2 * 1024 * 1024 * 1024


def test_youtube_falls_back_across_innertube_clients(settings, provider) -> None:
    seen_clients: list[str] = []

    class MultiClientFake(FakeClient):
        async def post_json(self, url: str, payload: dict, **kwargs) -> dict:
            cname = payload["context"]["client"]["clientName"]
            seen_clients.append(cname)
            if cname == "ANDROID":
                return {"playabilityStatus": {"status": "LOGIN_REQUIRED", "reason": "bot"}}
            return {
                "playabilityStatus": {"status": "OK"},
                "streamingData": {
                    "formats": [{"itag": 18, "mimeType": "video/mp4", "url": "https://yt/fallback.mp4"}],
                },
            }

    client = MultiClientFake(
        get={"youtube.com/watch": FakeResponse(text='{"INNERTUBE_API_KEY":"KEY"}')},
    )
    ctx = make_ctx(
        settings, provider, "youtube",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        client, dry_run=True,
    )

    result = asyncio.run(YouTubeResolver().resolve(ctx))

    assert result is not None
    assert seen_clients == ["ANDROID", "IOS_PRODUCER"]
    assert result.urls == ["https://yt/fallback.mp4"]


def test_youtube_skips_live_path(settings, provider) -> None:
    ctx = make_ctx(settings, provider, "youtube", "https://www.youtube.com/live/da-WFG3W9ZI", FakeClient())
    assert asyncio.run(YouTubeResolver().resolve(ctx)) is None


def test_youtube_rejects_live_stream_metadata(settings, provider) -> None:
    client = FakeClient(
        get={"youtube.com/watch": FakeResponse(text='{"INNERTUBE_API_KEY":"KEY"}')},
        post={"youtubei/v1/player": {
            "playabilityStatus": {"status": "OK"},
            "videoDetails": {"title": "Live Stream", "isLive": True},
            "streamingData": {},
        }},
    )
    ctx = make_ctx(settings, provider, "youtube", "https://www.youtube.com/watch?v=da-WFG3W9ZI", client)

    with pytest.raises(ResolverFailed, match="live streams are not supported"):
        asyncio.run(YouTubeResolver().resolve(ctx))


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
