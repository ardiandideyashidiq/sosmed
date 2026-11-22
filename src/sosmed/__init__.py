"""sosmed — social media media-downloading library."""

from typing import TYPE_CHECKING

from .media import (
    AuthRequired,
    AuthTier,
    FetchError,
    MediaError,
    MediaItem,
    MediaKind,
    MediaNotFound,
    MediaRequest,
    MediaResult,
    Platform,
    ResolverFailed,
    Settings,
    UnsupportedPlatform,
    configure,
    detect_platform,
    fetch_media,
    fetch_media_async,
    shutdown,
    warm_connections,
    warm_connections_async,
)

__all__ = [
    "AuthRequired",
    "AuthTier",
    "FetchError",
    "MediaError",
    "MediaItem",
    "MediaKind",
    "MediaNotFound",
    "MediaRequest",
    "MediaResult",
    "Platform",
    "ResolverFailed",
    "Settings",
    "UnsupportedPlatform",
    "configure",
    "detect_platform",
    "fetch_media",
    "fetch_media_async",
    "main",
    "shutdown",
    "warm_connections",
    "warm_connections_async",
]

if TYPE_CHECKING:
    from .cli import main as main


def __getattr__(name: str) -> object:
    if name == "main":
        from .cli import main as cli_main

        return cli_main
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
