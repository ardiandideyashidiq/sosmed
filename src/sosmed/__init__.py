"""sosmed — social media media-downloading library."""

from typing import TYPE_CHECKING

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

_MEDIA_EXPORTS = frozenset(__all__) - {"main"}

if TYPE_CHECKING:
    from .cli import main as main
    from .media import (
        AuthRequired as AuthRequired,
    )
    from .media import (
        AuthTier as AuthTier,
    )
    from .media import (
        FetchError as FetchError,
    )
    from .media import (
        MediaError as MediaError,
    )
    from .media import (
        MediaItem as MediaItem,
    )
    from .media import (
        MediaKind as MediaKind,
    )
    from .media import (
        MediaNotFound as MediaNotFound,
    )
    from .media import (
        MediaRequest as MediaRequest,
    )
    from .media import (
        MediaResult as MediaResult,
    )
    from .media import (
        Platform as Platform,
    )
    from .media import (
        ResolverFailed as ResolverFailed,
    )
    from .media import (
        Settings as Settings,
    )
    from .media import (
        UnsupportedPlatform as UnsupportedPlatform,
    )
    from .media import (
        configure as configure,
    )
    from .media import (
        detect_platform as detect_platform,
    )
    from .media import (
        fetch_media as fetch_media,
    )
    from .media import (
        fetch_media_async as fetch_media_async,
    )
    from .media import (
        shutdown as shutdown,
    )
    from .media import (
        warm_connections as warm_connections,
    )
    from .media import (
        warm_connections_async as warm_connections_async,
    )


def __getattr__(name: str) -> object:
    if name == "main":
        from .cli import main as cli_main

        return cli_main
    if name in _MEDIA_EXPORTS:
        from . import media

        return getattr(media, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
