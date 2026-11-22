"""Upload MediaResult items to Telegram, honouring the Bot API size limit."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import FSInputFile
from aiogram.utils.formatting import Bold, Italic, Text, TextLink
from aiogram.utils.media_group import MediaGroupBuilder
from loguru import logger

from sosmed import MediaKind, MediaResult

from .messages import build_oversized_item_message

CAPTION_LIMIT = 1000  # Max body length returned by build_caption()
TELEGRAM_CAPTION_LIMIT = 1024  # Telegram Bot API limit in UTF-16 code units
UPLOAD_CHUNK_SIZE = 512 * 1024  # 8x aiogram's 64 KB default; fewer aiofiles round-trips


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _truncate_utf16(text: str, limit: int) -> str:
    if _utf16_len(text) <= limit:
        return text
    trimmed = text[:limit]
    while trimmed and _utf16_len(trimmed) > limit - 1:
        trimmed = trimmed[:-1]
    return trimmed + "…"


def build_caption(result: MediaResult) -> str | None:
    text = (result.caption or "").strip()
    if not text:
        return None
    return _truncate_utf16(text, CAPTION_LIMIT)


def caption_kwargs(result: MediaResult) -> dict[str, object]:
    """Caption text + a real Telegram TEXT_LINK entity to the original post."""
    text = build_caption(result)
    platform_tag = Italic(result.platform.value.upper())
    link = TextLink("Buka post asli", url=result.source_url) if result.source_url else None
    if text and link:
        footer = f"\n\nBuka post asli • {result.platform.value.upper()}"
        text = _truncate_utf16(text, TELEGRAM_CAPTION_LIMIT - _utf16_len(footer))
        node = Text(text, "\n\n", link, " • ", platform_tag)
    elif link:
        node = Text(link, " • ", platform_tag)
    elif text:
        footer = f"\n\n{result.platform.value.upper()}"
        text = _truncate_utf16(text, TELEGRAM_CAPTION_LIMIT - _utf16_len(footer))
        node = Text(text, "\n\n", platform_tag)
    else:
        return {}
    return node.as_caption_kwargs()  # type: ignore[return-value]


async def _with_retry_after(call: Callable[[], Awaitable[Any]], retries: int = 2) -> Any:
    for attempt in range(retries + 1):
        try:
            return await call()
        except TelegramRetryAfter as exc:
            if attempt >= retries:
                raise
            delay = min(float(exc.retry_after) + 0.5, 35.0)
            logger.warning("telegram flood control, retrying in {:.1f}s", delay)
            await asyncio.sleep(delay)
    return None


async def send_result(
    bot: Any,
    chat_id: int,
    result: MediaResult,
    max_upload_bytes: int,
    *,
    reply_to: int | None = None,
    message_thread_id: int | None = None,
) -> tuple[int, int]:
    """Return (sent_count, skipped_count)."""
    sendable = [item for item in result.items if item.size <= max_upload_bytes]
    skipped = [item for item in result.items if item.size > max_upload_bytes]
    base: dict[str, Any] = {"chat_id": chat_id}
    if reply_to:
        base["reply_to_message_id"] = reply_to
    if message_thread_id:
        base["message_thread_id"] = message_thread_id

    for item in skipped:
        warning = build_oversized_item_message(item.path.name, item.size, max_upload_bytes)
        await bot.send_message(**base, **warning.as_kwargs())

    if not sendable:
        return 0, len(skipped)

    cap = caption_kwargs(result)
    logger.debug("telegram caption: {}", str(cap.get("caption") or "<none>")[:160])
    if len(sendable) == 1:
        item = sendable[0]
        if item.kind is MediaKind.PHOTO:
            method, key, extra = bot.send_photo, "photo", {}
        elif item.kind is MediaKind.AUDIO:
            method, key, extra = bot.send_audio, "audio", {}
        else:
            method, key, extra = bot.send_video, "video", {"supports_streaming": True}
        msg = await _with_retry_after(
            lambda: method(
                **base,
                **{key: FSInputFile(item.path, chunk_size=UPLOAD_CHUNK_SIZE)},
                **extra,
                **cap,
            )
        )
        logger.info(
            "sent {} message_id={} ({} bytes)",
            key,
            getattr(msg, "message_id", None),
            item.size,
        )
        return 1, len(skipped)

    sent = 0
    for offset in range(0, len(sendable), 10):
        chunk = sendable[offset : offset + 10]
        first = offset == 0
        fallback_cap = (
            Text("📦 ", Bold(result.platform.value.upper()), f": {len(sendable)} file").as_caption_kwargs()
            if first and not cap
            else {}
        )
        effective_cap = cap if cap else fallback_cap
        group = MediaGroupBuilder(
            caption=str(effective_cap["caption"]) if first and "caption" in effective_cap else None
        )
        for index, item in enumerate(chunk):
            add_kwargs: dict[str, object] = {
                "type": item.kind.value,
                "media": FSInputFile(item.path, chunk_size=UPLOAD_CHUNK_SIZE),
            }
            if first and index == 0 and effective_cap:
                add_kwargs["caption_entities"] = effective_cap.get("caption_entities")
                add_kwargs["parse_mode"] = effective_cap.get("parse_mode")
            group.add(**add_kwargs)
        media = group.build()
        await _with_retry_after(lambda m=media: bot.send_media_group(**base, media=m))
        sent += len(chunk)
        logger.info("sent media group with {} items", len(chunk))
    return sent, len(skipped)
