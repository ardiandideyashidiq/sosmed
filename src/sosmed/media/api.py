"""Public library API. No aiogram (or any bot framework) import lives here."""

from __future__ import annotations

import asyncio
import time
import uuid
from urllib.parse import urlsplit

from .auth import CookieProvider
from .cache import LinkCache, MediaCache
from .config import Settings
from .errors import FetchError, UnsupportedPlatform
from .logging import (
    get_logger,
    reset_request_id,
    set_request_id,
    setup_logging,
)
from .logging import (
    shutdown as _shutdown_logging,
)
from .models import (
    MediaKind,
    MediaRequest,
    MediaResult,
    Platform,
    ResolvedLinks,
    ResolvedMediaItem,
)
from .registry import ResolverRegistry
from .resolvers.base import ResolveContext, download_resolved
from .transport import Client, close_shared_clients, host_of

_HOST_MAP = {
    "youtube.com": Platform.YOUTUBE,
    "m.youtube.com": Platform.YOUTUBE,
    "music.youtube.com": Platform.YOUTUBE,
    "youtube-nocookie.com": Platform.YOUTUBE,
    "youtu.be": Platform.YOUTUBE,
    "facebook.com": Platform.FACEBOOK,
    "web.facebook.com": Platform.FACEBOOK,
    "m.facebook.com": Platform.FACEBOOK,
    "mbasic.facebook.com": Platform.FACEBOOK,
    "touch.facebook.com": Platform.FACEBOOK,
    "fb.com": Platform.FACEBOOK,
    "fb.watch": Platform.FACEBOOK,
    "instagram.com": Platform.INSTAGRAM,
    "m.instagram.com": Platform.INSTAGRAM,
    "ddinstagram.com": Platform.INSTAGRAM,
    "kkinstagram.com": Platform.INSTAGRAM,
    "eeinstagram.com": Platform.INSTAGRAM,
    "instagramez.com": Platform.INSTAGRAM,
    "tiktok.com": Platform.TIKTOK,
    "m.tiktok.com": Platform.TIKTOK,
    "vm.tiktok.com": Platform.TIKTOK,
    "vt.tiktok.com": Platform.TIKTOK,
    "t.tiktok.com": Platform.TIKTOK,
    "pro.tiktok.com": Platform.TIKTOK,
    "vxtiktok.com": Platform.TIKTOK,
    "tnktok.com": Platform.TIKTOK,
    "tfxktok.com": Platform.TIKTOK,
    "reddit.com": Platform.REDDIT,
    "rxddit.com": Platform.REDDIT,
    "vxreddit.com": Platform.REDDIT,
    "redd.it": Platform.REDDIT,
    "x.com": Platform.X,
    "mobile.x.com": Platform.X,
    "twitter.com": Platform.X,
    "mobile.twitter.com": Platform.X,
    "fxtwitter.com": Platform.X,
    "vxtwitter.com": Platform.X,
    "fixupx.com": Platform.X,
    "fixvx.com": Platform.X,
}

_SUFFIX_MAP: tuple[tuple[str, Platform], ...] = (
    (".reddit.com", Platform.REDDIT),
    (".ddinstagram.com", Platform.INSTAGRAM),
    (".kkinstagram.com", Platform.INSTAGRAM),
)

_settings: Settings | None = None
_registry: ResolverRegistry | None = None

_WARMUP_TARGETS: tuple[tuple[str, bool], ...] = (
    ("https://www.youtube.com/generate_204", True),
    ("https://old.reddit.com/", True),
    ("https://i.redd.it/", True),
    ("https://cdn.syndication.twimg.com/", True),
    ("https://pbs.twimg.com/", True),
    ("https://www.tikwm.com/api/", True),
)


def configure(settings: Settings | None = None) -> None:
    global _settings, _registry
    _settings = settings or Settings.from_env()
    setup_logging(_settings)
    _registry = ResolverRegistry()
    CookieProvider(_settings).preload_all()
    get_logger().debug("media library configured")


def _ensure_configured() -> tuple[Settings, ResolverRegistry]:
    if _settings is None or _registry is None:
        configure()
    assert _settings is not None and _registry is not None
    return _settings, _registry


def detect_platform(url: str) -> Platform:
    host = host_of(url)
    platform = _HOST_MAP.get(host)
    if platform is None:
        for suffix, candidate in _SUFFIX_MAP:
            if host.endswith(suffix):
                return candidate
        raise UnsupportedPlatform(f"unsupported host: {host or url!r}")
    if platform is Platform.YOUTUBE:
        path = urlsplit(url).path.lower().rstrip("/")
        if path == "/live" or path.startswith("/live/"):
            raise UnsupportedPlatform("youtube live streams are not supported")
    return platform


_PLATFORM_REFERER: dict[Platform, str] = {
    Platform.YOUTUBE: "https://www.youtube.com/",
    Platform.FACEBOOK: "https://www.facebook.com/",
    Platform.INSTAGRAM: "https://www.instagram.com/",
    Platform.TIKTOK: "https://www.tiktok.com/",
    Platform.REDDIT: "https://www.reddit.com/",
    Platform.X: "https://twitter.com/",
}


def _to_resolved_links(result: MediaResult, resolve_ms: float) -> ResolvedLinks:
    referer = _PLATFORM_REFERER.get(result.platform)
    items: list[ResolvedMediaItem] = []
    if result.items:
        for idx, item in enumerate(result.items):
            items.append(
                ResolvedMediaItem(
                    url=item.source_url,
                    filename=item.path.name,
                    kind=item.kind,
                    referer=referer,
                    image=item.kind is MediaKind.PHOTO,
                )
            )
    else:
        for idx, url in enumerate(result.urls):
            is_img = any(ext in url.lower() for ext in (".jpg", ".jpeg", ".png", ".webp", ".gif"))
            items.append(
                ResolvedMediaItem(
                    url=url,
                    filename=f"{result.platform.value}_{idx:02d}{'.jpg' if is_img else '.mp4'}",
                    kind=MediaKind.PHOTO if is_img else MediaKind.VIDEO,
                    referer=referer,
                    image=is_img,
                )
            )
    return ResolvedLinks(
        platform=result.platform,
        via=result.via,
        items=items,
        caption=result.caption,
        warnings=list(result.warnings),
        resolve_ms=resolve_ms,
    )


async def fetch_media_async(request: MediaRequest) -> MediaResult:
    """Resolve and download media natively on the active asyncio/uvloop event loop."""
    settings, registry = _ensure_configured()
    platform = detect_platform(request.url)
    log = get_logger(platform.value)
    log.info("fetch start url={} want={} third_party={}", request.url, request.want, request.allow_third_party)

    provider = CookieProvider(settings)
    jar, fingerprint = provider.load_with_fingerprint(platform)
    cache = MediaCache(settings)
    link_cache = LinkCache(settings)
    key = cache.make_key(request, fingerprint)

    if settings.cache_enabled and not request.dry_run:
        hit = cache.get(key)
        if hit:
            log.info("cache hit for {}", request.url)
            return hit

    token = set_request_id(uuid.uuid4().hex[:8])
    try:
        async with Client(settings, jar) as client:
            ctx = ResolveContext(
                request=request,
                settings=settings,
                client=client,
                cookies=provider,
                platform=platform,
                log=log,
            )
            if settings.cache_enabled:
                cached_links = link_cache.get(key)
                if cached_links is not None and (
                    request.dry_run or cached_links.via != "yt-dlp"
                ):
                    log.info("link cache hit for {}", request.url)
                    try:
                        result = await download_resolved(ctx, cached_links)
                    except FetchError as exc:
                        log.warning("cached link download failed ({}), re-resolving", exc)
                        link_cache.delete(key)
                    else:
                        result.source_url = request.url
                        if not request.dry_run and result.items:
                            await asyncio.to_thread(cache.put, key, result)
                        return result

            started = time.monotonic()
            result = await registry.resolve(ctx)
            elapsed_ms = (time.monotonic() - started) * 1000
            result.source_url = request.url
            if settings.cache_enabled and result:
                link_cache.put(key, _to_resolved_links(result, elapsed_ms))
            if settings.cache_enabled and not request.dry_run:
                await asyncio.to_thread(cache.put, key, result)
            return result
    finally:
        reset_request_id(token)


def fetch_media(request: MediaRequest) -> MediaResult:
    """Sync wrapper for CLI and synchronous callers."""
    return asyncio.run(fetch_media_async(request))


async def _warm_one_async(settings: Settings, url: str, fast: bool) -> None:
    try:
        async with Client(settings) as client:
            await client.head(url, fast=fast, timeout=2.5)
    except Exception as exc:  # noqa: BLE001 - warmup is best-effort
        get_logger().debug("warmup skipped for {}: {}", url, exc)


async def warm_connections_async() -> None:
    """Non-blocking startup connection warmup over the shared httpx HTTP/2 pool."""
    settings, _ = _ensure_configured()
    await asyncio.gather(
        *(_warm_one_async(settings, url, fast) for url, fast in _WARMUP_TARGETS),
        return_exceptions=True,
    )
    get_logger().debug("connection warmup finished for {} targets", len(_WARMUP_TARGETS))


def warm_connections() -> None:
    """Sync wrapper for connection warmup."""
    asyncio.run(warm_connections_async())


async def shutdown() -> None:
    """Flush Loguru background queue and close shared HTTP pools before process exit."""
    await close_shared_clients()
    await _shutdown_logging()
