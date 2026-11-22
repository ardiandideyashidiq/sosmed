"""TikTok resolver — early-abort SSR playAddr + fast httpx tikwm fallback."""

from __future__ import annotations

import re
from typing import Any

from ..errors import AuthRequired, ResolverFailed
from ..extractors import clean_caption, expand_shortlink
from ..models import AuthTier, MediaKind, MediaResult, Platform
from ..transport import balanced_object
from .base import ResolveContext, Resolver, collect

_SHORT_HOST_RE = re.compile(
    r"^https?://(?:(?:vm|vt|t)\.tiktok\.com/|[^/]*tiktok\.com/t/)", re.IGNORECASE
)
_TT_MIRROR_RE = re.compile(
    r"^(https?://)(?:www\.)?(?:vxtiktok|tnktok|tfxktok)\.com/", re.IGNORECASE
)
_VIDEO_URL_RE = re.compile(r"/@[^/]+/(?:video|photo)/\d+")


def _tiktok_stop(buf: bytes) -> bool:
    for marker in (b"__UNIVERSAL_DATA_FOR_REHYDRATION__", b"SIGI_STATE"):
        pos = buf.find(marker)
        if pos >= 0 and buf.find(b"</script>", pos) >= 0:
            return True
    return False


class TikTokResolver(Resolver):
    name = "tiktok-ssr"
    platforms = frozenset({Platform.TIKTOK})
    min_tier = AuthTier.NONE

    async def resolve(self, ctx: ResolveContext) -> MediaResult | None:
        headers = ctx.cookies.headers_for(Platform.TIKTOK)
        target_url = _TT_MIRROR_RE.sub(r"\1www.tiktok.com/", ctx.url)
        if _SHORT_HOST_RE.match(target_url) and hasattr(ctx.client, "probe_redirect"):
            target_url = await expand_shortlink(
                ctx.client, target_url, headers=headers, stop_pattern=_VIDEO_URL_RE
            )

        if hasattr(ctx.client, "stream_until"):
            raw, final_url = await ctx.client.stream_until(target_url, _tiktok_stop, headers=headers)
            page = raw.decode("utf-8", "replace")
        else:
            response = await ctx.client.get(target_url, headers=headers)
            page = response.text
            final_url = str(response.url or target_url)

        result = MediaResult(platform=Platform.TIKTOK, via=self.name)
        sources, caption = self._from_ssr(page)
        if sources:
            result.caption = caption
            await collect(
                ctx, result, sources[0], "tiktok_video.mp4", MediaKind.VIDEO,
                referer="https://www.tiktok.com/",
            )
            return result

        if "slardar" in page.lower() or "captcha" in page.lower():
            if not ctx.request.allow_third_party and not ctx.settings.allow_third_party:
                raise AuthRequired("cookies", "WAF challenge; allow_third_party or cookies required")
            result.via = "tikwm-fallback"
            result.warnings.append("direct SSR was WAF-blocked; used third-party resolver")
            sources, caption = await self._from_tikwm(ctx, final_url)
            if sources:
                result.caption = caption
                await collect(
                    ctx, result, sources[0], "tiktok_video.mp4", MediaKind.VIDEO,
                    referer="https://www.tiktok.com/",
                )
                return result
        raise ResolverFailed(self.name, "no playAddr found")

    @staticmethod
    def _from_ssr(page: str) -> tuple[list[str], str | None]:
        marker = (
            "__UNIVERSAL_DATA_FOR_REHYDRATION__"
            if "__UNIVERSAL_DATA_FOR_REHYDRATION__" in page
            else "SIGI_STATE" if "SIGI_STATE" in page else ""
        )
        if not marker:
            return [], None
        data = balanced_object(page, marker)
        if marker.startswith("__UNIVERSAL"):
            item = (
                data.get("__DEFAULT_SCOPE__", {})
                .get("webapp.video-detail", {})
                .get("itemInfo", {})
                .get("itemStruct", {})
            )
        else:
            module = data.get("ItemModule") or {}
            item = next(iter(module.values()), {})
        video = item.get("video") or {}
        sources: list[str] = []
        addr: Any = video.get("playAddr")
        if isinstance(addr, str):
            sources.append(addr)
        elif isinstance(addr, dict):
            sources.extend(u for u in (addr.get("urlList") or []) if isinstance(u, str))
        play_struct = video.get("PlayAddrStruct") or {}
        if isinstance(play_struct, dict):
            sources.extend(u for u in (play_struct.get("UrlList") or []) if isinstance(u, str))
        for variant in video.get("bitrateInfo") or []:
            play = variant.get("PlayAddr") or variant.get("playAddr") or {}
            sources.extend(u for u in (play.get("UrlList") or play.get("urlList") or []) if isinstance(u, str))
        return [u for u in dict.fromkeys(sources) if u.startswith("http")], clean_caption(item.get("desc"))

    @staticmethod
    async def _from_tikwm(ctx: ResolveContext, url: str) -> tuple[list[str], str | None]:
        data = await ctx.client.json(
            "https://www.tikwm.com/api/", params={"url": url, "hd": "1"}, fast=True
        )
        if data.get("code") != 0:
            raise ResolverFailed("tikwm", str(data.get("msg")))
        item = data.get("data") or {}
        return [u for u in (item.get("hdplay"), item.get("play")) if isinstance(u, str)], clean_caption(
            item.get("title")
        )
