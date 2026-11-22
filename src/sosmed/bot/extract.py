"""Extract supported social-media URLs from arbitrary Telegram text and entities."""

from __future__ import annotations

import re
from functools import lru_cache
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from sosmed import Platform, detect_platform

if TYPE_CHECKING:
    from aiogram.types import Message, MessageEntity

URL_RE = re.compile(r"https?://[^\s<>\"']+")
TRAILING = ".,;:!?)]}>"

PLATFORM_LABELS: dict[str, str] = {
    "youtube": "YouTube",
    "facebook": "Facebook",
    "instagram": "Instagram",
    "tiktok": "TikTok",
    "reddit": "Reddit",
    "x": "X",
}


@lru_cache(maxsize=512)
def platform_label(url: str) -> str:
    """Return a human-friendly platform label for a supported URL, or its domain."""
    try:
        platform = detect_platform(url)
        return PLATFORM_LABELS.get(platform.value, platform.value.capitalize())
    except ValueError:
        return url.split("/")[2] if "//" in url else "Media"


_X_NON_POST_PREFIXES = ("/i/trending/", "/explore", "/search", "/home", "/settings")


def _add_candidate(candidate: str, links: list[str], seen: set[str]) -> None:
    cleaned = candidate.strip().rstrip(TRAILING)
    if not cleaned or cleaned in seen:
        return
    try:
        platform = detect_platform(cleaned)
    except ValueError:
        return
    if platform is Platform.X and urlsplit(cleaned).path.lower().startswith(_X_NON_POST_PREFIXES):
        return
    seen.add(cleaned)
    links.append(cleaned)


def _entity_url(entity: MessageEntity, text: str) -> str | None:
    etype = getattr(entity, "type", None)
    if etype == "text_link":
        return getattr(entity, "url", None)
    if etype == "url":
        extract_fn = getattr(entity, "extract_from", None)
        if callable(extract_fn):
            return str(extract_fn(text))
        offset = getattr(entity, "offset", 0)
        length = getattr(entity, "length", 0)
        return text[offset : offset + length]
    return None


def extract_links(
    text: str | None,
    entities: list[MessageEntity] | tuple[MessageEntity, ...] | None = None,
) -> list[str]:
    """Extract unique supported URLs in order from text and optional Telegram entities."""
    if not text and not entities:
        return []
    links: list[str] = []
    seen: set[str] = set()
    source = text or ""
    for entity in entities or ():
        url = _entity_url(entity, source)
        if url:
            _add_candidate(url, links, seen)
    for match in URL_RE.finditer(source):
        _add_candidate(match.group(0), links, seen)
    return links


def extract_links_from_message(message: Message) -> list[str]:
    """Extract supported URLs from a Telegram message's text or caption and its entities."""
    if message.text is not None:
        return extract_links(message.text, getattr(message, "entities", None))
    if message.caption is not None:
        return extract_links(message.caption, getattr(message, "caption_entities", None))
    return []
