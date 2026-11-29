"""Public data types for the media library."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Literal


class Platform(str, Enum):
    YOUTUBE = "youtube"
    FACEBOOK = "facebook"
    INSTAGRAM = "instagram"
    TIKTOK = "tiktok"
    REDDIT = "reddit"
    X = "x"


class MediaKind(str, Enum):
    PHOTO = "photo"
    VIDEO = "video"
    AUDIO = "audio"


class AuthTier(str, Enum):
    AUTO = "auto"
    NONE = "none"
    COOKIES = "cookies"
    OAUTH = "oauth"


@dataclass(frozen=True)
class MediaRequest:
    """One download request. Nothing here depends on aiogram or any bot framework."""

    url: str
    want: Literal["photo", "video", "audio", "all"] = "all"
    limit: int = 10
    allow_third_party: bool = False
    auth_tier: AuthTier = AuthTier.AUTO
    out_dir: Path | None = None
    dry_run: bool = False
    # Called from the worker thread: (source_url, bytes_done, bytes_total).
    on_progress: Callable[[str, int, int], None] | None = None


@dataclass
class MediaItem:
    kind: MediaKind
    path: Path
    source_url: str
    mime: str
    size: int


@dataclass(frozen=True)
class ResolvedMediaItem:
    """A resolved CDN media URL ready for download or dry-run return."""

    url: str
    filename: str
    kind: MediaKind = MediaKind.VIDEO
    referer: str | None = None
    image: bool = False


@dataclass
class ResolvedLinks:
    """Cached output of Phase A (input URL -> download URLs)."""

    platform: Platform
    via: str
    items: list[ResolvedMediaItem] = field(default_factory=list)
    caption: str | None = None
    warnings: list[str] = field(default_factory=list)
    resolve_ms: float = 0.0


@dataclass
class MediaResult:
    platform: Platform
    via: str
    source_url: str | None = None
    caption: str | None = None
    items: list[MediaItem] = field(default_factory=list)
    urls: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    resolve_ms: float = 0.0

    def __bool__(self) -> bool:
        return bool(self.items or self.urls or (self.caption and self.caption.strip()))
