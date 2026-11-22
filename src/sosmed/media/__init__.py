"""Public media-downloading library for sosmed."""

from .api import (
    configure,
    detect_platform,
    fetch_media,
    fetch_media_async,
    shutdown,
    warm_connections,
    warm_connections_async,
)
from .config import Settings
from .errors import (
    AuthRequired,
    FetchError,
    MediaError,
    MediaNotFound,
    ResolverFailed,
    UnsupportedPlatform,
)
from .models import AuthTier, MediaItem, MediaKind, MediaRequest, MediaResult, Platform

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
    "shutdown",
    "warm_connections",
    "warm_connections_async",
]
