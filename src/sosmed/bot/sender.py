"""Upload MediaResult items to Telegram, honouring the Bot API size limit."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import FSInputFile, LinkPreviewOptions
from aiogram.utils.formatting import Bold, ExpandableBlockQuote, Italic, Text, TextLink
from aiogram.utils.media_group import MediaGroupBuilder
from loguru import logger

from sosmed import MediaKind, MediaResult

from .messages import (
    build_media_group_fallback_caption,
    build_oversized_item_message,
    truncate_utf16,
    utf16_len,
)

CAPTION_LIMIT = 1000  # Max body length returned by build_caption()
TELEGRAM_CAPTION_LIMIT = 1024  # Telegram Bot API limit in UTF-16 code units
TELEGRAM_MESSAGE_LIMIT = 4096  # Telegram Bot API text message limit in UTF-16 code units
UPLOAD_CHUNK_SIZE = 512 * 1024  # 8x aiogram's 64 KB default; fewer aiofiles round-trips


def build_caption(result: MediaResult) -> str | None:
    text = (result.caption or "").strip()
    if not text:
        return None
    return truncate_utf16(text, CAPTION_LIMIT)


def _format_body_parts(text: str, *, expand_long_body: bool) -> list[object]:
    if not expand_long_body or "\n\n" not in text:
        return [text]
    title, rest = text.split("\n\n", 1)
    title = title.strip()
    rest = rest.strip()
    if not title or not rest:
        return [text]
    body_node: object = ExpandableBlockQuote(rest) if utf16_len(rest) > 400 else rest
    return [Bold(title), "\n\n", body_node]


def _build_text_node(
    result: MediaResult,
    *,
    body: str | None,
    limit: int,
    expand_long_body: bool = False,
) -> Text | None:
    text = (body or "").strip()
    platform_tag = Italic(result.platform.value.upper())
    link = TextLink("Buka post asli", url=result.source_url) if result.source_url else None
    if text and link:
        footer = f"\n\nBuka post asli • {result.platform.value.upper()}"
        text = truncate_utf16(text, limit - utf16_len(footer))
        return Text(*_format_body_parts(text, expand_long_body=expand_long_body), "\n\n", link, " • ", platform_tag)
    if link:
        return Text(link, " • ", platform_tag)
    if text:
        footer = f"\n\n{result.platform.value.upper()}"
        text = truncate_utf16(text, limit - utf16_len(footer))
        return Text(*_format_body_parts(text, expand_long_body=expand_long_body), "\n\n", platform_tag)
    return None


def caption_kwargs(result: MediaResult) -> dict[str, object]:
    """Caption text + a real Telegram TEXT_LINK entity to the original post."""
    node = _build_text_node(result, body=build_caption(result), limit=TELEGRAM_CAPTION_LIMIT)
    return node.as_caption_kwargs() if node else {}  # type: ignore[return-value]


def text_message_kwargs(result: MediaResult) -> dict[str, object]:
    """Text message payload + TEXT_LINK entity for text-only posts."""
    text = (result.caption or "").strip()
    if not text:
        return {}
    node = _build_text_node(
        result,
        body=text,
        limit=TELEGRAM_MESSAGE_LIMIT,
        expand_long_body=True,
    )
    if not node:
        return {}
    kwargs: dict[str, object] = node.as_kwargs()  # type: ignore[assignment]
    kwargs["link_preview_options"] = LinkPreviewOptions(is_disabled=True)
    return kwargs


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
        if not skipped:
            msg_kwargs = text_message_kwargs(result)
            if msg_kwargs:
                msg = await _with_retry_after(lambda: bot.send_message(**base, **msg_kwargs))
                logger.info("sent text message_id={}", getattr(msg, "message_id", None))
                return 1, 0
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
            build_media_group_fallback_caption(
                result.platform.value.upper(), len(sendable)
            ).as_caption_kwargs()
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
