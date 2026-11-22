"""Instagram resolver — early-abort embedded GraphQL bytes scanner (reels, carousels, photos)."""

from __future__ import annotations

import re

import orjson

from ..errors import ResolverFailed
from ..extractors import clean_caption
from ..models import AuthTier, MediaKind, MediaResult, Platform
from ..transport import embedded_query_data, find_blocks
from .base import ResolveContext, Resolver, best_by_area, collect, collect_many

_SCRIPT_MARKER = b'<script type="application/json"'
_IG_MIRROR_RE = re.compile(
    r"^(https?://)(?:[a-z0-9-]+\.)*(?:ddinstagram|kkinstagram|eeinstagram|instagramez)\.com/",
    re.IGNORECASE,
)
_IG_NEEDLES = (b"video_versions", b"image_versions2", b"carousel_media", b"xig_user_by_username")


def _ig_stop(buf: bytes) -> bool:
    for needle in _IG_NEEDLES:
        pos = buf.find(needle)
        if pos >= 0 and buf.find(b"</script>", pos) >= 0:
            return True
    return False


class InstagramResolver(Resolver):
    name = "embedded-graphql"
    platforms = frozenset({Platform.INSTAGRAM})
    min_tier = AuthTier.NONE

    async def resolve(self, ctx: ResolveContext) -> MediaResult | None:
        headers = ctx.cookies.headers_for(Platform.INSTAGRAM)
        url = _IG_MIRROR_RE.sub(r"\1www.instagram.com/", ctx.url)
        if hasattr(ctx.client, "stream_until"):
            page_bytes, _ = await ctx.client.stream_until(url, _ig_stop, headers=headers)
        else:
            page_bytes = (await ctx.client.get(url, headers=headers)).content

        blocks: list[dict] = []
        pos = 0
        while True:
            idx = page_bytes.find(_SCRIPT_MARKER, pos)
            if idx < 0:
                break
            gt = page_bytes.find(b">", idx + len(_SCRIPT_MARKER))
            if gt < 0:
                break
            end = page_bytes.find(b"</script>", gt + 1)
            if end < 0:
                break
            pos = end + 9
            raw = page_bytes[gt + 1 : end]
            if not any(n in raw for n in _IG_NEEDLES):
                continue
            try:
                blocks.extend(embedded_query_data(orjson.loads(raw)))
            except orjson.JSONDecodeError:
                continue

        result = MediaResult(platform=Platform.INSTAGRAM, via=self.name)

        # 1. Carousel post (photos and/or videos)
        carousel_nodes = find_blocks(blocks, lambda o: bool(o.get("carousel_media")))
        if carousel_nodes:
            node = carousel_nodes[0]
            entries: list[tuple[str, str, MediaKind, bool]] = []
            for idx, slide in enumerate((node.get("carousel_media") or [])[: ctx.request.limit]):
                if not isinstance(slide, dict):
                    continue
                v_url = best_by_area(slide.get("video_versions") or [])
                if v_url:
                    entries.append((v_url, f"instagram_{idx:02d}.mp4", MediaKind.VIDEO, False))
                    continue
                candidates = (slide.get("image_versions2") or {}).get("candidates") or []
                p_url = best_by_area(candidates) or slide.get("display_uri")
                if isinstance(p_url, str) and p_url.startswith("http"):
                    entries.append((p_url, f"instagram_{idx:02d}.jpg", MediaKind.PHOTO, True))
            if entries:
                result.caption = self._caption(node)
                await collect_many(ctx, result, entries, referer="https://www.instagram.com/")
                return result

        # 2. Single video / reel
        video_nodes = find_blocks(blocks, lambda o: bool(o.get("video_versions")))
        if video_nodes:
            node = video_nodes[0]
            source = best_by_area(node.get("video_versions") or [])
            if source:
                result.caption = self._caption(node)
                await collect(
                    ctx, result, source, "instagram_reel.mp4", MediaKind.VIDEO,
                    referer="https://www.instagram.com/",
                )
                return result

        # 3. Single photo post
        photo_nodes = find_blocks(
            blocks,
            lambda o: bool((o.get("image_versions2") or {}).get("candidates"))
            if isinstance(o.get("image_versions2"), dict)
            else False,
        )
        if photo_nodes:
            node = photo_nodes[0]
            candidates = (node.get("image_versions2") or {}).get("candidates") or []
            source = best_by_area(candidates)
            if source:
                result.caption = self._caption(node)
                await collect(
                    ctx, result, source, "instagram_photo.jpg", MediaKind.PHOTO,
                    referer="https://www.instagram.com/", image=True,
                )
                return result

        # 4. Profile preview fallback
        users = find_blocks(blocks, lambda o: "xig_user_by_username" in o)
        if not users:
            raise ResolverFailed(self.name, "no media nodes or xig_user_by_username in page")
        user: dict = {}
        for obj in users:
            user.update(obj.get("xig_user_by_username") or {})
        edges = (user.get("polaris_ordered_timeline_connection") or {}).get("edges") or []
        if not edges:
            raise ResolverFailed(self.name, "empty embedded timeline")
        node = edges[0]["node"]
        source = node.get("display_uri")
        if not source:
            raise ResolverFailed(self.name, "no display_uri in first timeline post")
        result.caption = self._caption(node)
        result.via = "profile-preview"
        result.warnings.append("embedded preview only; full video needs a GraphQL doc_id query")
        await collect(
            ctx, result, source, "instagram_preview.jpg", MediaKind.PHOTO,
            referer="https://www.instagram.com/", image=True,
        )
        return result

    @staticmethod
    def _caption(node: dict) -> str | None:
        caption = node.get("caption")
        if isinstance(caption, dict) and caption.get("text"):
            return clean_caption(str(caption["text"]))
        edges = (node.get("edge_media_to_caption") or {}).get("edges") or []
        if edges:
            text = edges[0].get("node", {}).get("text")
            if isinstance(text, str) and text.strip():
                return clean_caption(text)
        return clean_caption(node.get("description"))
