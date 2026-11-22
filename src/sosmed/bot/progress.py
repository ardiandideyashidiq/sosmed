"""Throttled Telegram progress bar, bridgeable from a worker thread."""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

from aiogram.exceptions import TelegramAPIError
from aiogram.utils.formatting import Bold, Code, Text, TextLink, as_list
from loguru import logger

from .config import BotConfig
from .extract import platform_label


def render_bar(done: int, total: int, width: int = 18) -> tuple[str, int | None]:
    if total <= 0:
        return "░" * width, None
    ratio = min(max(done / total, 0.0), 1.0)
    filled = int(width * ratio)
    return "█" * filled + "░" * (width - filled), int(ratio * 100)


def format_progress_label(done: int, total: int) -> tuple[str, int | None, str]:
    bar, percent = render_bar(done, total)
    shown = f"{percent}%" if percent is not None else f"{done} B"
    return bar, percent, shown


def log_progress(url: str, bar: str, shown: str, done: int, total: int) -> None:
    """Log a throttled download progress bar."""
    if total > 0:
        logger.info("download [{}] {} ({}/{} B) {}", bar, shown, done, total, url)
    else:
        logger.info("download [{}] {} {}", bar, shown, url)


class ProgressReporter:
    """One status message, edited at coarse intervals to avoid 429s."""

    def __init__(
        self,
        bot: Any,
        chat_id: int,
        config: BotConfig,
        *,
        message_thread_id: int | None = None,
    ) -> None:
        self.bot = bot
        self.chat_id = chat_id
        self.config = config
        self.message_thread_id = message_thread_id
        self.message_id: int | None = None
        self._lock = asyncio.Lock()
        self._last_time = 0.0
        self._last_percent = -1
        self._closed = False

    def is_throttled(self, done: int, total: int, percent: int | None, now: float) -> bool:
        return (
            done < total
            and now - self._last_time < self.config.progress_min_seconds
            and (percent or 0) - self._last_percent < self.config.progress_min_percent
        )

    def mark_updated(self, percent: int | None, now: float) -> None:
        self._last_time = now
        self._last_percent = percent if percent is not None else -1

    async def start(self, label: str) -> None:
        node = as_list(
            Text("⬇️ ", Bold(label)),
            Text(Code(f"[{'░' * 18}]"), " ", Bold("0%")),
            sep="\n",
        )
        kwargs: dict[str, Any] = {"chat_id": self.chat_id, **node.as_kwargs()}
        if self.message_thread_id:
            kwargs["message_thread_id"] = self.message_thread_id
        message = await self.bot.send_message(**kwargs)
        self.message_id = message.message_id
        self._last_time = time.monotonic()

    async def update(self, url: str, done: int, total: int) -> None:
        if self._closed or self.message_id is None:
            return
        bar, percent, shown = format_progress_label(done, total)
        now = time.monotonic()
        async with self._lock:
            if self.is_throttled(done, total, percent, now):
                return
            self.mark_updated(percent, now)
            log_progress(url, bar, shown, done, total)
            node = as_list(
                Text("⬇️ ", Bold(platform_label(url)), " — ", TextLink("Buka link", url=url)),
                Text(Code(f"[{bar}]"), " ", Bold(shown)),
                sep="\n",
            )
            await self.bot.edit_message_text(
                chat_id=self.chat_id,
                message_id=self.message_id,
                **node.as_kwargs(),
            )

    async def finish(self) -> None:
        if self.message_id is None:
            return
        await self._delete()
        self._closed = True

    async def fail(self, reason: str) -> None:
        self._closed = True
        if self.message_id is None:
            return
        try:
            node = Text("❌ ", reason[:500])
            await self.bot.edit_message_text(
                chat_id=self.chat_id, message_id=self.message_id, **node.as_kwargs()
            )
        except TelegramAPIError as exc:  # must not mask the original download error
            logger.debug("could not edit status message: {}", exc)

    async def _delete(self) -> None:
        try:
            await self.bot.delete_message(chat_id=self.chat_id, message_id=self.message_id)
        except TelegramAPIError as exc:
            logger.debug("could not delete status message: {}", exc)


class ProgressBridge:
    """curl-cffi calls this from a worker thread; aiogram runs on the loop."""

    def __init__(
        self,
        reporter: Any,
        loop: asyncio.AbstractEventLoop,
        *,
        min_seconds: float = 0.0,
        min_percent: int = 0,
    ) -> None:
        self.reporter = reporter
        self.loop = loop
        self._min_seconds = min_seconds
        self._min_percent = min_percent
        self._gate_lock = threading.Lock()
        self._has_emitted = False
        self._last_time = 0.0
        self._last_percent = -1
        self._latest: tuple[str, int, int] | None = None
        self._task: asyncio.Task[None] | None = None

    def __call__(self, url: str, done: int, total: int) -> None:
        now = time.monotonic()
        percent = min(max(int((done / total) * 100), 0), 100) if total > 0 else None
        is_final = total > 0 and done >= total
        with self._gate_lock:
            if not is_final and self._has_emitted:
                time_ok = now - self._last_time >= self._min_seconds
                pct_ok = (
                    percent is not None
                    and self._last_percent >= 0
                    and (percent - self._last_percent) >= self._min_percent
                )
                if not time_ok and not pct_ok:
                    return
            self._has_emitted = True
            self._last_time = now
            self._last_percent = percent if percent is not None else -1
        self.loop.call_soon_threadsafe(self._enqueue, url, done, total)

    def _enqueue(self, url: str, done: int, total: int) -> None:
        self._latest = (url, done, total)
        if self._task is None or self._task.done():
            self._task = self.loop.create_task(self._drain())

    async def _drain(self) -> None:
        while self._latest is not None:
            args = self._latest
            self._latest = None
            await self.reporter.update(*args)

    async def flush(self) -> None:
        """Wait for any in-flight progress edit before transitioning to upload/done."""
        if self._task is not None and not self._task.done():
            await self._task
