"""Facebook Marketplace item resolver — early-abort bytes scanner."""

from __future__ import annotations

import re

from ..errors import ResolverFailed
from ..extractors import iter_json_scripts
from ..models import AuthTier, MediaKind, MediaResult, Platform
from .base import ResolveContext, Resolver, collect_many

_ITEM_RE = re.compile(r"/marketplace/item/(\d+)")


def _marketplace_stop(buf: bytes) -> bool:
    last_pos = -1
    for needle in (b"listing_photos", b"marketplace_listing_title", b"redacted_description"):
        pos = buf.find(needle)
        if pos < 0:
            return False
        last_pos = max(last_pos, pos)
    return buf.find(b"</script>", last_pos) >= 0


class FacebookMarketplaceResolver(Resolver):
    name = "marketplace-relay"
    platforms = frozenset({Platform.FACEBOOK})
    min_tier = AuthTier.NONE

    async def resolve(self, ctx: ResolveContext) -> MediaResult | None:
        match = _ITEM_RE.search(ctx.url)
        if not match:
            return None
        item_id = match.group(1)
        headers = ctx.cookies.headers_for(Platform.FACEBOOK)
        if hasattr(ctx.client, "stream_until"):
            page_bytes, _ = await ctx.client.stream_until(
                ctx.url, _marketplace_stop, headers=headers
            )
        else:
            page_bytes = (await ctx.client.get(ctx.url, headers=headers)).content

        blocks = list(
            iter_json_scripts(
                page_bytes,
                marker=b"data-sjs>",
                contains=(item_id.encode(), b"marketplace_listing_title", b"redacted_description"),
            )
        )

        target: dict | None = None
        title: str | None = None
        description: str | None = None
        stack: list[object] = list(reversed(blocks))
        while stack:
            cur = stack.pop()
            if isinstance(cur, dict):
                if target is None and str(cur.get("id")) == item_id and "listing_photos" in cur:
                    target = cur
                if title is None and isinstance(cur.get("marketplace_listing_title"), str):
                    title = cur["marketplace_listing_title"].strip()
                if description is None and isinstance(cur.get("redacted_description"), dict):
                    text = cur["redacted_description"].get("text")
                    if isinstance(text, str) and text.strip():
                        description = text.strip()
                if target is not None and title is not None and description is not None:
                    break
                for value in reversed(list(cur.values())):
                    if isinstance(value, (dict, list)):
                        stack.append(value)
            elif isinstance(cur, list):
                for value in reversed(cur):
                    if isinstance(value, (dict, list)):
                        stack.append(value)

        if target is None:
            raise ResolverFailed(self.name, "no marketplace listing photos in page")

        photos: list[str] = []
        for entry in target.get("listing_photos") or []:
            uri = (entry.get("image") or {}).get("uri")
            if isinstance(uri, str) and uri.startswith("http"):
                photos.append(uri.replace("\\/", "/"))
        if not photos:
            raise ResolverFailed(self.name, "no photo URLs in listing_photos")

        caption = title or ""
        if description:
            caption = f"{caption}\n\n{description}" if caption else description

        result = MediaResult(
            platform=Platform.FACEBOOK,
            via=self.name,
            caption=caption[:1000] or None,
        )
        entries = [
            (source, f"marketplace_{item_id}_{index:02d}.jpg", MediaKind.PHOTO, True)
            for index, source in enumerate(photos[: ctx.request.limit])
        ]
        await collect_many(ctx, result, entries, referer="https://www.facebook.com/")
        return result
