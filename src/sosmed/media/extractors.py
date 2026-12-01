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


async def _probe_once(
    client: Any,
    url: str,
    headers: dict[str, str] | None,
    timeout: float | None,
) -> str | None:
    """One probe_redirect attempt; TypeError-tolerant for minimal test fakes."""
    try:
        return await client.probe_redirect(url, headers=headers, timeout=timeout)
    except TypeError:
        try:
            return await client.probe_redirect(url, headers=headers)
        except Exception:  # noqa: BLE001
            return None
    except Exception:  # noqa: BLE001 - a failed probe is a retryable miss, not fatal
        return None


async def _get_location(
    client: Any,
    url: str,
    headers: dict[str, str] | None,
    timeout: float | None,
    *,
    fast: bool,
) -> str | None:
    """Resolve one redirect hop via a no-follow GET (Location header or final URL)."""
    get = getattr(client, "get", None)
    if get is None:
        return None
    try:
        response = await get(url, headers=headers, follow=False, fast=fast, timeout=timeout)
    except TypeError:
        try:
            response = await get(url, headers=headers, follow=False, fast=fast)
        except Exception:  # noqa: BLE001
            return None
    except Exception:  # noqa: BLE001
        return None
    try:
        location = response.headers.get("location") or str(response.url)
    except Exception:  # noqa: BLE001
        return None
    if not location:
        return None
    from urllib.parse import urljoin

    return urljoin(url, location)


async def expand_shortlink(
    client: Any,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    stop_pattern: re.Pattern[str] | None = None,
    max_hops: int = 4,
    timeout: float | None = None,
    retries: int = 2,
) -> str:
    """Follow redirects without downloading response bodies until stop_pattern matches or 200.

    Each hop is retried when the probe misses (proxied HEAD requests can time
    out transiently), and falls back to no-follow GET hops, httpx first and
    then the TLS-impersonated engine, before giving up on that hop.
    """
    import asyncio

    current = url
    for _ in range(max_hops):
        if stop_pattern and stop_pattern.search(current):
            return current
        next_url: str | None = None
        for attempt in range(retries + 1):
            probed = await _probe_once(client, current, headers, timeout)
            if probed is not None:
                # A non-None probe is definitive, including "same URL" (a 200
                # terminal response); only None means the probe missed.
                next_url = probed
                break
            if attempt < retries:
                await asyncio.sleep(0.4 * (attempt + 1))
        if next_url is None:
            for fast in (True, False):
                candidate = await _get_location(client, current, headers, timeout, fast=fast)
                if candidate and candidate != current:
                    next_url = candidate
                    break
        if not next_url or next_url == current:
            return current
        current = next_url
    return current
