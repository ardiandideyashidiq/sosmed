"""Shared, bytes-first HTML/JSON/redirect extractors for all resolvers."""

from __future__ import annotations

import html
import re
from collections.abc import Callable, Iterator
from typing import Any

import orjson

_OG_IMAGE_RE = re.compile(rb'<meta\s+property=["\']og:image["\']\s+content=["\']([^"\']+)["\']')
_OG_DESC_RE = re.compile(rb'<meta\s+property=["\']og:description["\']\s+content=["\']([^"\']+)["\']')
_SCRIPT_END = b"</script>"


def make_script_stop(*needles: bytes) -> Callable[[bytes | bytearray], bool]:
    """Return an O(N) incremental stop_check that fires once any needle's </script> arrives."""
    max_needle = max((len(n) for n in needles), default=0)
    prev_len = 0
    found_pos: int | None = None

    def _stop(buf: bytes | bytearray) -> bool:
        nonlocal prev_len, found_pos
        if found_pos is None:
            start = max(0, prev_len - max_needle)
            for needle in needles:
                pos = buf.find(needle, start)
                if pos >= 0:
                    found_pos = pos
                    break
        if found_pos is not None:
            end_start = max(found_pos, prev_len - len(_SCRIPT_END))
            if buf.find(_SCRIPT_END, end_start) >= 0:
                prev_len = len(buf)
                return True
        prev_len = len(buf)
        return False

    return _stop


def clean_caption(text: str | None, *, limit: int = 1000) -> str | None:
    """Unescape HTML entities, strip whitespace, and cap caption length."""
    if not isinstance(text, str):
        return None
    cleaned = html.unescape(text).strip()
    return cleaned[:limit] if cleaned else None


def iter_json_scripts(
    body: bytes,
    *,
    marker: bytes,
    contains: tuple[bytes, ...] = (),
) -> Iterator[Any]:
    """Scan HTML bytes for <script ...marker...>JSON</script> without regex/UTF-8 decode."""
    pos = 0
    marker_len = len(marker)
    while True:
        idx = body.find(marker, pos)
        if idx < 0:
            break
        start = idx + marker_len
        end = body.find(_SCRIPT_END, start)
        if end < 0:
            break
        pos = end + len(_SCRIPT_END)
        raw = body[start:end]
        if contains and not any(needle in raw for needle in contains):
            continue
        try:
            yield orjson.loads(raw)
        except orjson.JSONDecodeError:
            continue


def extract_og_meta(body: bytes) -> tuple[str | None, str | None]:
    """Extract (og:image, og:description) from the <head> region of HTML bytes."""
    head = body[:65536]
    img_match = _OG_IMAGE_RE.search(head)
    desc_match = _OG_DESC_RE.search(head)
    image = html.unescape(img_match.group(1).decode("utf-8", "replace")) if img_match else None
    desc = (
        clean_caption(desc_match.group(1).decode("utf-8", "replace"))
        if desc_match
        else None
    )
    return image, desc


async def expand_shortlink(
    client: Any,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    stop_pattern: re.Pattern[str] | None = None,
    max_hops: int = 4,
) -> str:
    """Follow redirects without downloading response bodies until stop_pattern matches or 200."""
    current = url
    for _ in range(max_hops):
        if stop_pattern and stop_pattern.search(current):
            return current
        next_url = await client.probe_redirect(current, headers=headers)
        if not next_url or next_url == current:
            return current
        current = next_url
    return current
