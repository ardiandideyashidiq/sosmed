"""Small disk cache for resolved media: JSON manifest + copied files."""

from __future__ import annotations

import hashlib
import os
import shutil
import time
from collections import OrderedDict
from pathlib import Path
from typing import ClassVar
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import orjson

from .config import Settings
from .logging import get_logger
from .models import (
    MediaItem,
    MediaKind,
    MediaRequest,
    MediaResult,
    Platform,
    ResolvedLinks,
    ResolvedMediaItem,
)

TRACKING_PARAMS = {
    "ref", "referral_code", "referral_story_type", "fbclid", "gclid",
    "igshid", "si", "spm", "feature", "share_id", "rdid", "lqvp",
}


def canonical_url(url: str) -> str:
    parts = urlsplit(url)
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in TRACKING_PARAMS
    ]
    return urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/") or "/",
         urlencode(sorted(query)), "")
    )


def auth_fingerprint(jar) -> str:  # type: ignore[no-untyped-def]
    if not jar:
        return "anon"
    joined = "|".join(
        f"{cookie.domain}.{cookie.name}={cookie.value}"
        for cookie in sorted(jar, key=lambda c: (c.domain, c.name))
    )
    return hashlib.sha256(joined.encode()).hexdigest()[:12]


class MediaCache:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.dir = settings.cache_dir
        self.log = get_logger()

    def make_key(self, request: MediaRequest, auth: str) -> str:
        raw = "|".join(
            [
                canonical_url(request.url),
                request.want,
                str(request.limit),
                str(request.allow_third_party),
                auth,
            ]
        )
        return hashlib.sha256(raw.encode()).hexdigest()[:16]

    def _manifest_path(self, key: str) -> Path:
        return self.dir / f"{key}.json"

    def get(self, key: str) -> MediaResult | None:
        if not self.settings.cache_enabled:
            return None
        path = self._manifest_path(key)
        if not path.is_file():
            return None
        try:
            entry = orjson.loads(path.read_bytes())
        except (OSError, ValueError):
            return None
        if time.time() - float(entry.get("created_at", 0)) > self.settings.cache_ttl:
            self.log.debug("cache entry {} expired", key)
            return None
        items: list[MediaItem] = []
        for record in entry.get("items", []):
            media_path = self.dir / record["file"]
            if not media_path.is_file():
                return None  # partial cache: treat as miss
            items.append(
                MediaItem(
                    kind=MediaKind(record["kind"]),
                    path=media_path,
                    source_url=record["source_url"],
                    mime=record["mime"],
                    size=int(record["size"]),
                )
            )
        warnings = list(entry.get("warnings") or [])
        warnings.append("served from cache")
        return MediaResult(
            platform=Platform(entry["platform"]),
            via=entry["via"],
            source_url=entry.get("source_url"),
            caption=entry.get("caption"),
            items=items,
            warnings=warnings,
        )

    def put(self, key: str, result: MediaResult) -> None:
        if not self.settings.cache_enabled or not result.items:
            return
        self.dir.mkdir(parents=True, exist_ok=True)
        records = []
        for index, item in enumerate(result.items):
            suffix = item.path.suffix or ".bin"
            filename = f"{key}_{index:02d}{suffix}"
            target = self.dir / filename
            if item.path.resolve() != target.resolve():
                try:
                    if target.exists():
                        target.unlink()
                    os.link(item.path, target)
                except OSError:
                    shutil.copyfile(item.path, target)
            records.append(
                {
                    "kind": item.kind.value,
                    "source_url": item.source_url,
                    "mime": item.mime,
                    "size": item.size,
                    "file": filename,
                }
            )
        entry = {
            "platform": result.platform.value,
            "via": result.via,
            "source_url": result.source_url,
            "caption": result.caption,
            "warnings": result.warnings,
            "items": records,
            "created_at": time.time(),
        }
        temp = self.dir / f"{key}.json.tmp"
        temp.write_bytes(orjson.dumps(entry))
        temp.replace(self._manifest_path(key))
        self.log.debug("cached {} items under {}", len(records), key)


class LinkCache:
    """In-memory LRU + disk cache for Phase A (input URL -> resolved CDN URLs)."""

    _mem: ClassVar[OrderedDict[tuple[str, str], tuple[float, ResolvedLinks]]] = OrderedDict()
    _MAX_MEM = 512

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.dir = settings.cache_dir / "links"

    def _mem_key(self, key: str) -> tuple[str, str]:
        return (str(self.dir), key)

    def get(self, key: str) -> ResolvedLinks | None:
        if not self.settings.cache_enabled:
            return None
        now = time.time()
        mkey = self._mem_key(key)
        hit = self._mem.get(mkey)
        if hit is not None:
            expires_at, links = hit
            if expires_at > now:
                self._mem.move_to_end(mkey)
                return links
            self._mem.pop(mkey, None)

        path = self.dir / f"{key}.json"
        if not path.is_file():
            return None
        try:
            entry = orjson.loads(path.read_bytes())
        except (OSError, ValueError):
            return None
        if now - float(entry.get("created_at", 0)) > self.settings.link_cache_ttl:
            return None
        items = [
            ResolvedMediaItem(
                url=rec["url"],
                filename=rec["filename"],
                kind=MediaKind(rec["kind"]),
                referer=rec.get("referer"),
                image=bool(rec.get("image", False)),
            )
            for rec in entry.get("items", [])
        ]
        if not items:
            return None
        links = ResolvedLinks(
            platform=Platform(entry["platform"]),
            via=entry["via"],
            items=items,
            caption=entry.get("caption"),
            warnings=list(entry.get("warnings") or []),
            resolve_ms=0.0,
        )
        self._put_mem(mkey, now + self.settings.link_cache_ttl, links)
        return links

    def put(self, key: str, links: ResolvedLinks) -> None:
        if not self.settings.cache_enabled or not links.items:
            return
        expires_at = time.time() + self.settings.link_cache_ttl
        self._put_mem(self._mem_key(key), expires_at, links)
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            entry = {
                "platform": links.platform.value,
                "via": links.via,
                "caption": links.caption,
                "warnings": links.warnings,
                "created_at": time.time(),
                "items": [
                    {
                        "url": item.url,
                        "filename": item.filename,
                        "kind": item.kind.value,
                        "referer": item.referer,
                        "image": item.image,
                    }
                    for item in links.items
                ],
            }
            temp = self.dir / f"{key}.json.tmp"
            temp.write_bytes(orjson.dumps(entry))
            temp.replace(self.dir / f"{key}.json")
        except OSError:
            pass

    @classmethod
    def _put_mem(cls, key: tuple[str, str], expires_at: float, links: ResolvedLinks) -> None:
        cls._mem[key] = (expires_at, links)
        cls._mem.move_to_end(key)
        while len(cls._mem) > cls._MAX_MEM:
            cls._mem.popitem(last=False)

    def delete(self, key: str) -> None:
        self._mem.pop(self._mem_key(key), None)
        try:
            (self.dir / f"{key}.json").unlink(missing_ok=True)
        except OSError:
            pass
