"""Per-chat sequential download queue with a single live rich-text status message."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from loguru import logger

from sosmed import MediaError, MediaRequest, MediaResult, fetch_media_async

from .config import BotConfig
from .messages import (
    JobOutcome,
    build_batch_summary_message,
    build_queue_status_message,
)
from .progress import ProgressBridge, format_progress_label, log_progress
from .sender import send_result

FetcherFn = Callable[[MediaRequest], Awaitable[MediaResult]]
SenderFn = Callable[..., Awaitable[tuple[int, int]]]


@dataclass(frozen=True)
class QueueJob:
    chat_id: int
    url: str
    reply_to: int | None = None
    message_thread_id: int | None = None


@dataclass(frozen=True)
class EnqueueResult:
    added: int
    dropped: int
    total_in_batch: int


@dataclass
class _ChatQueue:
    chat_id: int
    queue: asyncio.Queue[QueueJob] = field(default_factory=asyncio.Queue)
    worker: asyncio.Task[None] | None = None
    status_message_id: int | None = None
    message_thread_id: int | None = None
    total_count: int = 0
    done_count: int = 0
    current_url: str | None = None
    pending_urls: deque[str] = field(default_factory=deque)
    outcomes: list[JobOutcome] = field(default_factory=list)
    status_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_edit_time: float = 0.0
    last_percent: int = -1
    last_status_text: str | None = None
    edit_blocked_until: float = 0.0


class _BatchProgressAdapter:
    """Adapts ProgressBridge updates into the chat's single live queue status message."""

    def __init__(self, manager: DownloadQueueManager, state: _ChatQueue, bot: Any, job_url: str) -> None:
        self._manager = manager
        self._state = state
        self._bot = bot
        self._job_url = job_url

    async def update(self, url: str, done: int, total: int) -> None:
        await self._manager._update_progress(self._state, self._bot, self._job_url, done, total)


class DownloadQueueManager:
    """Manages per-chat asyncio.Queue workers so 10+ links in a row run cleanly in order."""

    def __init__(
        self,
        config: BotConfig,
        *,
        fetcher: FetcherFn | None = None,
        sender: SenderFn | None = None,
    ) -> None:
        self.config = config
        self._fetcher = fetcher or fetch_media_async
        self._sender = sender or send_result
        self._chats: dict[int, _ChatQueue] = {}

    def _get_chat(self, chat_id: int) -> _ChatQueue:
        state = self._chats.get(chat_id)
        if state is None:
            state = _ChatQueue(chat_id=chat_id)
            self._chats[chat_id] = state
        return state

    async def enqueue(
        self,
        bot: Any,
        chat_id: int,
        links: list[str],
        *,
        reply_to: int | None = None,
        message_thread_id: int | None = None,
    ) -> EnqueueResult:
        """Add links to the chat's queue and start its worker if idle."""
        state = self._get_chat(chat_id)
        if message_thread_id and not state.message_thread_id:
            state.message_thread_id = message_thread_id

        available = max(0, self.config.max_queue_per_chat - state.queue.qsize())
        accepted = links[:available]
        dropped = len(links) - len(accepted)

        for url in accepted:
            await state.queue.put(
                QueueJob(
                    chat_id=chat_id,
                    url=url,
                    reply_to=reply_to,
                    message_thread_id=message_thread_id,
                )
            )
            state.pending_urls.append(url)
            state.total_count += 1

        if accepted:
            if state.worker is None or state.worker.done():
                state.worker = asyncio.create_task(self._run_worker(state, bot))
            else:
                await self._sync_status_message(state, bot, force=True)

        return EnqueueResult(added=len(accepted), dropped=dropped, total_in_batch=state.total_count)

    async def wait_chat(self, chat_id: int) -> None:
        """Wait until all queued jobs for a chat finish (useful in tests)."""
        state = self._chats.get(chat_id)
        if state and state.worker is not None:
            await state.worker

    async def close(self) -> None:
        """Cancel all active chat workers on shutdown."""
        workers = [
            state.worker
            for state in self._chats.values()
            if state.worker is not None and not state.worker.done()
        ]
        for worker in workers:
            worker.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)

    async def _run_worker(self, state: _ChatQueue, bot: Any) -> None:
        loop = asyncio.get_running_loop()
        try:
            while not state.queue.empty():
                job = await state.queue.get()
                state.current_url = job.url
                if state.pending_urls and state.pending_urls[0] == job.url:
                    state.pending_urls.popleft()
                elif job.url in state.pending_urls:
                    state.pending_urls.remove(job.url)
                state.last_percent = -1
                await self._sync_status_message(state, bot, force=True)

                outcome = await self._process_job(state, bot, job, loop)
                state.outcomes.append(outcome)
                state.done_count += 1
                state.current_url = None
                state.queue.task_done()

            await self._finalize_batch(state, bot)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - isolate chat worker so queue state resets cleanly
            logger.exception("unexpected queue worker error for chat {}", state.chat_id)
            self._reset_batch(state)

    async def _process_job(
        self,
        state: _ChatQueue,
        bot: Any,
        job: QueueJob,
        loop: asyncio.AbstractEventLoop,
    ) -> JobOutcome:
        adapter = _BatchProgressAdapter(self, state, bot, job.url)
        bridge = ProgressBridge(
            adapter,
            loop,
            min_seconds=self.config.progress_min_seconds,
            min_percent=self.config.progress_min_percent,
        )
        tmp = TemporaryDirectory(prefix="sosmed-")
        try:
            try:
                result = await self._fetcher(
                    MediaRequest(
                        url=job.url,
                        out_dir=Path(tmp.name),
                        allow_third_party=self.config.allow_third_party,
                        on_progress=bridge,
                    )
                )
                await bridge.flush()
                _, (sent, skipped) = await asyncio.gather(
                    self._mark_uploading(state, bot, job.url),
                    self._sender(
                        bot,
                        job.chat_id,
                        result,
                        self.config.max_upload_bytes,
                        reply_to=job.reply_to,
                        message_thread_id=job.message_thread_id,
                    ),
                )
                if not sent and not skipped:
                    return JobOutcome(
                        url=job.url,
                        status="empty",
                        detail="Tidak ada media yang bisa diunduh.",
                    )
                if not sent and skipped:
                    return JobOutcome(
                        url=job.url,
                        status="skipped",
                        skipped=skipped,
                        detail=f"{skipped} file melebihi batas ukuran Bot API.",
                    )
                logger.info("link {} -> sent={} skipped={}", job.url, sent, skipped)
                return JobOutcome(url=job.url, status="ok", sent=sent, skipped=skipped)
            except MediaError as exc:
                logger.warning("failed {}: {}", job.url, exc)
                return JobOutcome(url=job.url, status="error", detail=str(exc))
            except TelegramAPIError as exc:
                logger.warning("telegram send failed {}: {}", job.url, exc)
                return JobOutcome(url=job.url, status="error", detail=str(exc))
        finally:
            await asyncio.to_thread(tmp.cleanup)

    async def _mark_uploading(self, state: _ChatQueue, bot: Any, job_url: str) -> None:
        if state.current_url != job_url or state.status_message_id is None:
            return
        logger.info("upload [{}] 100% {}", "█" * 18, job_url)
        async with state.status_lock:
            state.last_edit_time = time.monotonic()
            node = build_queue_status_message(
                current_url=state.current_url,
                bar="█" * 18,
                progress_label="100%",
                done_count=state.done_count,
                total_count=state.total_count,
                pending_urls=state.pending_urls,
                outcomes=state.outcomes,
                phase_icon="⬆️",
                phase_note="Mengunggah ke Telegram…",
            )
            await self._edit_status(state, bot, node.as_kwargs())

    async def _update_progress(
        self,
        state: _ChatQueue,
        bot: Any,
        job_url: str,
        done: int,
        total: int,
    ) -> None:
        if state.current_url != job_url or state.status_message_id is None:
            return
        bar, percent, shown = format_progress_label(done, total)
        now = time.monotonic()
        async with state.status_lock:
            if (
                state.last_percent >= 0
                and done < total
                and now - state.last_edit_time < self.config.progress_min_seconds
                and (percent or 0) - state.last_percent < self.config.progress_min_percent
            ):
                return
            state.last_edit_time = now
            state.last_percent = percent if percent is not None else -1
            log_progress(job_url, bar, shown, done, total)
            node = build_queue_status_message(
                current_url=state.current_url,
                bar=bar,
                progress_label=shown,
                done_count=state.done_count,
                total_count=state.total_count,
                pending_urls=state.pending_urls,
                outcomes=state.outcomes,
            )
            await self._edit_status(state, bot, node.as_kwargs())

    async def _sync_status_message(self, state: _ChatQueue, bot: Any, *, force: bool = False) -> None:
        async with state.status_lock:
            now = time.monotonic()
            if not force and now - state.last_edit_time < self.config.progress_min_seconds:
                return
            state.last_edit_time = now
            resolving = state.last_percent < 0
            node = build_queue_status_message(
                current_url=state.current_url,
                bar="░" * 18,
                progress_label="0%",
                done_count=state.done_count,
                total_count=state.total_count,
                pending_urls=state.pending_urls,
                outcomes=state.outcomes,
                phase_icon="🔍" if resolving else "⬇️",
                phase_note="Mengambil info media…" if resolving else None,
            )
            kwargs = node.as_kwargs()
            if state.status_message_id is None:
                send_kwargs: dict[str, Any] = {"chat_id": state.chat_id, **kwargs}
                if state.message_thread_id:
                    send_kwargs["message_thread_id"] = state.message_thread_id
                try:
                    sent = await bot.send_message(**send_kwargs)
                    state.status_message_id = sent.message_id
                    state.last_status_text = kwargs.get("text")
                except TelegramAPIError as exc:
                    logger.debug("could not send queue status message: {}", exc)
            else:
                await self._edit_status(state, bot, kwargs)

    async def _edit_status(self, state: _ChatQueue, bot: Any, kwargs: dict[str, Any]) -> None:
        if state.status_message_id is None or time.monotonic() < state.edit_blocked_until:
            return
        text = kwargs.get("text")
        if text is not None and text == state.last_status_text:
            return
        try:
            await bot.edit_message_text(
                chat_id=state.chat_id,
                message_id=state.status_message_id,
                **kwargs,
            )
            state.last_status_text = text
        except TelegramRetryAfter as exc:
            state.edit_blocked_until = time.monotonic() + float(exc.retry_after)
            logger.debug("status edit rate-limited for {}s in chat {}", exc.retry_after, state.chat_id)
        except TelegramAPIError as exc:
            logger.debug("could not edit queue status message: {}", exc)

    async def _finalize_batch(self, state: _ChatQueue, bot: Any) -> None:
        outcomes = list(state.outcomes)
        msg_id = state.status_message_id
        self._reset_batch(state)
        logger.info("queue batch finished for chat {} ({} items)", state.chat_id, len(outcomes))
        if msg_id is None:
            return
        has_issues = any(o.status != "ok" for o in outcomes)
        if len(outcomes) > 1 or has_issues:
            summary = build_batch_summary_message(outcomes)
            try:
                await bot.edit_message_text(
                    chat_id=state.chat_id,
                    message_id=msg_id,
                    **summary.as_kwargs(),
                )
            except TelegramAPIError as exc:
                logger.debug("could not edit batch summary: {}", exc)
        else:
            try:
                await bot.delete_message(chat_id=state.chat_id, message_id=msg_id)
            except TelegramAPIError as exc:
                logger.debug("could not delete status message: {}", exc)

    def _reset_batch(self, state: _ChatQueue) -> None:
        state.status_message_id = None
        state.total_count = 0
        state.done_count = 0
        state.current_url = None
        state.pending_urls.clear()
        state.outcomes.clear()
        state.last_percent = -1
        state.last_status_text = None
