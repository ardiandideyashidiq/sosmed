"""Resolver protocol and shared async helpers."""

from __future__ import annotations

import asyncio
import mimetypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from ..auth import CookieProvider
from ..config import Settings
from ..models import (
    AuthTier,
    MediaItem,
    MediaKind,
    MediaRequest,
    MediaResult,
    Platform,
    ResolvedLinks,
    ResolvedMediaItem,
)
from ..transport import Client


@dataclass
class ResolveContext:
    request: MediaRequest
    settings: Settings
    client: Client
    cookies: CookieProvider
    platform: Platform
    log: Any

    @property
    def out_dir(self) -> Path:
        return self.request.out_dir or self.settings.out_dir

    @property
    def url(self) -> str:
        return self.request.url


class Resolver(Protocol):
    name: str
    platforms: frozenset[Platform]
    min_tier: AuthTier

    async def resolve(self, ctx: ResolveContext) -> MediaResult | None:
        ...


def _mime_for(path: Path, kind: MediaKind) -> str:
    guessed = mimetypes.guess_type(path.name)[0]
    if guessed:
        return guessed
    if kind is MediaKind.AUDIO:
        return "audio/opus" if path.suffix.lower() == ".opus" else "audio/mp4"
    return "video/mp4" if kind is MediaKind.VIDEO else "image/jpeg"


async def collect(
    ctx: ResolveContext,
    result: MediaResult,
    source: str,
    filename: str,
    kind: MediaKind = MediaKind.VIDEO,
    *,
    referer: str | None = None,
    image: bool = False,
) -> None:
    """Record a media URL and download it unless this is a dry run."""
    result.urls.append(source)
    if ctx.request.dry_run:
        return
    callback = ctx.request.on_progress

    def progress(done: int, total: int) -> None:
        if callback:
            callback(source, done, total)

    path = await ctx.client.download(
        source, ctx.out_dir / filename, referer=referer, image=image, progress=progress
    )
    result.items.append(
        MediaItem(
            kind=kind,
            path=path,
            source_url=source,
            mime=_mime_for(path, kind),
            size=path.stat().st_size,
        )
    )


async def collect_many(
    ctx: ResolveContext,
    result: MediaResult,
    entries: list[tuple[str, str, MediaKind, bool]],
    *,
    referer: str | None = None,
    max_workers: int = 4,
) -> None:
    """Download multiple (source, filename, kind, image) entries concurrently, preserving order."""
    if len(entries) <= 1 or ctx.request.dry_run:
        for source, filename, kind, image in entries:
            await collect(ctx, result, source, filename, kind, referer=referer, image=image)
        return

    callback = ctx.request.on_progress
    sem = asyncio.Semaphore(max_workers)

    async def download_one(entry: tuple[str, str, MediaKind, bool]) -> tuple[str, MediaKind, Path]:
        source, filename, kind, image = entry

        def progress(done: int, total: int) -> None:
            if callback:
                callback(source, done, total)

        async with sem:
            path = await ctx.client.download(
                source, ctx.out_dir / filename, referer=referer, image=image, progress=progress
            )
        return source, kind, path

    downloaded = await asyncio.gather(*(download_one(entry) for entry in entries))
    for source, kind, path in downloaded:
        result.urls.append(source)
        result.items.append(
            MediaItem(
                kind=kind,
                path=path,
                source_url=source,
                mime=_mime_for(path, kind),
                size=path.stat().st_size,
            )
        )


async def download_resolved(ctx: ResolveContext, links: ResolvedLinks) -> MediaResult:
    """Materialize a cached ResolvedLinks into a MediaResult (Phase B)."""
    result = MediaResult(
        platform=links.platform,
        via=links.via,
        caption=links.caption,
        warnings=list(links.warnings),
        resolve_ms=links.resolve_ms,
    )
    if ctx.request.dry_run:
        result.urls.extend(item.url for item in links.items)
        return result

    callback = ctx.request.on_progress
    sem = asyncio.Semaphore(4)

    async def download_one(item: ResolvedMediaItem) -> tuple[ResolvedMediaItem, Path]:
        def progress(done: int, total: int) -> None:
            if callback:
                callback(item.url, done, total)

        async with sem:
            path = await ctx.client.download(
                item.url,
                ctx.out_dir / item.filename,
                referer=item.referer,
                image=item.image,
                progress=progress,
            )
        return item, path

    downloaded = await asyncio.gather(*(download_one(item) for item in links.items))
    for item, path in downloaded:
        result.urls.append(item.url)
        result.items.append(
            MediaItem(
                kind=item.kind,
                path=path,
                source_url=item.url,
                mime=_mime_for(path, item.kind),
                size=path.stat().st_size,
            )
        )
    return result


def best_by_area(nodes: list[dict[str, Any]], key: str = "url") -> str | None:
    candidates = []
    for node in nodes:
        if isinstance(node, dict) and node.get(key):
            candidates.append(((node.get("width") or 0) * (node.get("height") or 0), node[key]))
    return max(candidates)[1] if candidates else None
