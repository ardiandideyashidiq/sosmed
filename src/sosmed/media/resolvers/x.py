"""X resolver — public syndication endpoint over httpx HTTP/2."""

from __future__ import annotations

import html
import os
import re

from ..errors import ResolverFailed
from ..extractors import clean_caption
from ..models import AuthTier, MediaKind, MediaResult, Platform
from .base import ResolveContext, Resolver, collect_many

_STATUS_RE = re.compile(r"/status/(\d+)")


class XResolver(Resolver):
    name = "syndication"
    platforms = frozenset({Platform.X})
    min_tier = AuthTier.NONE

    async def resolve(self, ctx: ResolveContext) -> MediaResult | None:
        match = _STATUS_RE.search(ctx.url)
        if not match:
            return None
        tweet_id = match.group(1)
        data = await ctx.client.json(
            "https://cdn.syndication.twimg.com/tweet-result",
            params={"id": tweet_id, "lang": "en", "token": os.urandom(4).hex()},
            headers=ctx.cookies.headers_for(Platform.X),
            fast=True,
        )
        urls = self._media_urls(data)
        if not urls:
            raise ResolverFailed(self.name, "no mediaDetails in syndication response")
        result = MediaResult(
            platform=Platform.X,
            via=self.name,
            caption=clean_caption(data.get("text")),
        )
        entries = [
            (
                source,
                f"x_{tweet_id}_{index}{'.mp4' if 'video.twimg.com' in source else '.jpg'}",
                MediaKind.VIDEO if "video.twimg.com" in source else MediaKind.PHOTO,
                "video.twimg.com" not in source,
            )
            for index, source in enumerate(urls)
        ]
        await collect_many(ctx, result, entries, referer="https://twitter.com/")
        return result

    @staticmethod
    def _media_urls(data: dict) -> list[str]:
        urls: list[str] = []
        for media in data.get("mediaDetails") or []:
            variants = (media.get("video_info") or {}).get("variants") or []
            mp4s = [v for v in variants if v.get("content_type") == "video/mp4" and v.get("url")]
            if mp4s:
                urls.append(html.unescape(max(mp4s, key=lambda v: v.get("bitrate", 0))["url"]))
            elif media.get("media_url_https"):
                urls.append(html.unescape(media["media_url_https"]))
        return [u for u in dict.fromkeys(urls) if u.startswith("http")]
