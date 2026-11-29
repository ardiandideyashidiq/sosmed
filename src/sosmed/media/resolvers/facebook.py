"""Facebook resolver — early-abort Relay bytes scanner + og:image fallback."""

from __future__ import annotations

import html
import re

from ..errors import ResolverFailed
from ..extractors import (
    clean_caption,
    extract_og_meta,
    iter_json_scripts,
    make_script_stop,
)
from ..models import AuthTier, MediaKind, MediaResult, Platform
from ..transport import find_blocks, first_block
from .base import ResolveContext, Resolver, collect, collect_many

_VIDEO_ID_RE = re.compile(r"/(?:reel|videos)/(\d+)|[?&]v=(\d+)|/posts/(\d+)")
_POST_TOKEN_RE = re.compile(
    r"/(?:posts|permalink)/(pfbid[A-Za-z0-9]+|\d+)|[?&]story_fbid=(pfbid[A-Za-z0-9]+|\d+)"
)

PLAYABLE_KEYS = (
    "browser_native_hd_url",
    "playable_url_quality_hd",
    "browser_native_sd_url",
    "playable_url",
    "progressive_url",
)
_PLAYABLE_BYTES = tuple(k.encode() for k in PLAYABLE_KEYS)


def _fb_stop_for_video(video_id: str):
    vid_bytes = video_id.encode()

    def _stop(buf: bytes | bytearray) -> bool:
        pos = 0
        while True:
            idx = buf.find(vid_bytes, pos)
            if idx < 0:
                return False
            end = buf.find(b"</script>", idx)
            if end < 0:
                return False
            start = buf.rfind(b"data-sjs>", max(0, idx - 50000), idx)
            if start >= 0:
                chunk = buf[start:end]
                if b"ScheduledServerJS" in chunk and any(k in chunk for k in _PLAYABLE_BYTES):
                    return True
            pos = end + 9

    return _stop


def _no_stop(_buf: bytes | bytearray) -> bool:
    return False


_GENERAL_STOP_NEEDLES = (*_PLAYABLE_BYTES, b"photo_image")


class FacebookResolver(Resolver):
    name = "relay-data"
    platforms = frozenset({Platform.FACEBOOK})
    min_tier = AuthTier.NONE

    async def _fetch_page(self, ctx: ResolveContext, pre_vid: str, *, anon: bool) -> tuple[bytes, str]:
        headers = ctx.cookies.headers_for(Platform.FACEBOOK)
        if hasattr(ctx.client, "stream_until"):
            if pre_vid:
                stop = _fb_stop_for_video(pre_vid)
            elif anon:
                stop = make_script_stop(*_GENERAL_STOP_NEEDLES)
            else:
                # Logged-in SSR omits og:image and emits unrelated photo_image/playable
                # blocks before the target post; stream the full response (up to max_bytes).
                stop = _no_stop
            return await ctx.client.stream_until(ctx.url, stop, headers=headers, anon=anon)
        response = await ctx.client.get(ctx.url, headers=headers)
        return response.content, str(response.url)

    async def resolve(self, ctx: ResolveContext) -> MediaResult | None:
        pre_match = _VIDEO_ID_RE.search(ctx.url)
        pre_vid = next((g for g in (pre_match.groups() if pre_match else ()) if g), "")

        # Anonymous SSR is ~4x smaller (900KB vs 4MB) and ~3x faster; fall back to cookies if gated.
        attempts = [True, False] if (ctx.client.cookies and ctx.request.auth_tier is AuthTier.AUTO) else [False]
        last_exc: Exception | None = None
        for anon in attempts:
            try:
                page_bytes, final_url = await self._fetch_page(ctx, pre_vid, anon=anon)
                res = await self._extract(ctx, page_bytes, final_url)
                if res is not None:
                    return res
            except ResolverFailed as exc:
                last_exc = exc
        if last_exc is not None:
            raise last_exc
        raise ResolverFailed(self.name, "no playable URL and no og:image")

    async def _extract(self, ctx: ResolveContext, page_bytes: bytes, final_url: str) -> MediaResult | None:

        match = _VIDEO_ID_RE.search(final_url)
        video_id = next((g for g in (match.groups() if match else ()) if g), "")
        result = MediaResult(platform=Platform.FACEBOOK, via=self.name)

        if video_id:
            blocks = list(
                iter_json_scripts(
                    page_bytes,
                    marker=b"data-sjs>",
                    contains=(video_id.encode(),),
                )
            )
            blocks = [b for b in blocks if isinstance(b, dict) and "require" in b]
            hits: list[dict] = []
            deliveries: list[dict] = []
            for obj in find_blocks(
                blocks,
                lambda o: str(o.get("id")) == video_id or str(o.get("videoId")) == video_id,
            ):
                if any(k in obj for k in PLAYABLE_KEYS):
                    hits.append(obj)
                if "progressive_urls" in obj and str(obj.get("id")) == video_id:
                    deliveries.append(obj)
            ctx.log.debug("relay candidates for {}: {}", video_id, len(hits))
            for payload in hits:
                for key in PLAYABLE_KEYS:
                    source = payload.get(key)
                    if isinstance(source, str) and source.startswith("http"):
                        result.caption = self._caption(
                            payload, page_bytes, blocks=blocks, video_id=video_id
                        )
                        await collect(
                            ctx, result, source, f"facebook_{video_id}.mp4", MediaKind.VIDEO,
                            referer="https://www.facebook.com/",
                        )
                        return result

            ctx.log.debug("delivery fragments for {}: {}", video_id, len(deliveries))
            for payload in deliveries:
                for item in payload.get("progressive_urls") or []:
                    source = item.get("progressive_url") if isinstance(item, dict) else None
                    if isinstance(source, str) and source.startswith("http"):
                        result.caption = self._caption(
                            payload, page_bytes, blocks=blocks, video_id=video_id
                        )
                        await collect(
                            ctx, result, source, f"facebook_{video_id}.mp4", MediaKind.VIDEO,
                            referer="https://www.facebook.com/",
                        )
                        return result

        post_match = _POST_TOKEN_RE.search(final_url)
        post_token = next((g for g in (post_match.groups() if post_match else ()) if g), "")
        if post_token:
            post_result = await self._resolve_post_token(ctx, page_bytes, post_token, result)
            if post_result is not None:
                return post_result

        og_image, og_desc = extract_og_meta(page_bytes)
        if not og_image:
            raise ResolverFailed(self.name, "no playable URL and no og:image")
        result.via = "og:image"
        result.caption = result.caption or og_desc
        result.warnings.append("photo post or gated video: only the cover image was available")
        await collect(
            ctx, result, og_image, "facebook_photo.jpg", MediaKind.PHOTO,
            referer="https://www.facebook.com/", image=True,
        )
        return result

    @staticmethod
    def _extract_text(payload: dict) -> str | None:
        for key in ("title", "description", "message", "text"):
            value = payload.get(key)
            if isinstance(value, dict):
                value = value.get("text")
            cleaned = clean_caption(value)
            if cleaned:
                return cleaned
        return None

    @classmethod
    def _caption(
        cls,
        payload: dict,
        page_bytes: bytes,
        *,
        blocks: list[dict] | None = None,
        video_id: str = "",
    ) -> str | None:
        direct = cls._extract_text(payload)
        if direct:
            return direct
        if blocks and video_id:
            candidates = find_blocks(
                blocks,
                lambda obj: isinstance(obj.get("message"), dict)
                and isinstance(obj["message"].get("text"), str)
                and bool(obj["message"]["text"].strip()),
            )
            for obj in reversed(candidates):
                if first_block(
                    [obj],
                    lambda node: str(node.get("id")) == video_id
                    or str(node.get("videoId")) == video_id,
                ) is not None:
                    return clean_caption(obj["message"]["text"])
        _, og_desc = extract_og_meta(page_bytes)
        return og_desc

    @classmethod
    async def _resolve_post_token(
        cls,
        ctx: ResolveContext,
        page_bytes: bytes,
        post_token: str,
        result: MediaResult,
    ) -> MediaResult | None:
        story_blocks = [
            b
            for b in iter_json_scripts(page_bytes, marker=b"data-sjs>", contains=(post_token.encode(),))
            if isinstance(b, dict)
        ]
        stories = find_blocks(
            story_blocks,
            lambda o: post_token in str(o.get("url", "")) and isinstance(o.get("attachments"), list),
        )
        if not stories:
            return None
        story = stories[0]
        _, og_desc = extract_og_meta(page_bytes)
        result.caption = cls._extract_text(story) or og_desc
        media_nodes = find_blocks(
            story["attachments"],
            lambda o: isinstance(o.get("id"), str) and o.get("__typename") in {"Photo", "Video"},
        )
        media_ids = list(dict.fromkeys(node["id"] for node in media_nodes))
        if not media_ids:
            return None

        media_id_set = set(media_ids)
        media_id_bytes = tuple(mid.encode() for mid in media_ids)
        media_blocks = [
            b
            for b in iter_json_scripts(page_bytes, marker=b"data-sjs>", contains=media_id_bytes)
            if isinstance(b, dict)
        ]

        candidates = find_blocks(media_blocks, lambda o: str(o.get("id")) in media_id_set)
        for payload in candidates:
            for key in PLAYABLE_KEYS:
                source = payload.get(key)
                if isinstance(source, str) and source.startswith("http"):
                    await collect(
                        ctx, result, source, f"facebook_{payload['id']}.mp4", MediaKind.VIDEO,
                        referer="https://www.facebook.com/",
                    )
                    return result
            for item in payload.get("progressive_urls") or []:
                source = item.get("progressive_url") if isinstance(item, dict) else None
                if isinstance(source, str) and source.startswith("http"):
                    await collect(
                        ctx, result, source, f"facebook_{payload['id']}.mp4", MediaKind.VIDEO,
                        referer="https://www.facebook.com/",
                    )
                    return result

        photos: list[tuple[str, str]] = []
        seen_ids: set[str] = set()
        for payload in candidates:
            mid = str(payload.get("id"))
            if mid in seen_ids:
                continue
            for key in ("photo_image", "image", "viewer_image"):
                img = payload.get(key)
                uri = img.get("uri") if isinstance(img, dict) else None
                if isinstance(uri, str) and uri.startswith("http"):
                    seen_ids.add(mid)
                    photos.append((mid, html.unescape(uri)))
                    break
        if not photos:
            return None

        entries = [
            (uri, f"facebook_{mid}.jpg", MediaKind.PHOTO, True)
            for mid, uri in photos[: ctx.request.limit]
        ]
        await collect_many(ctx, result, entries, referer="https://www.facebook.com/")
        return result
