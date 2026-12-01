"""Bot entry point: bot token from env, media library configured once."""

from __future__ import annotations

import asyncio
import getpass
import os
import sys
from typing import Any

import orjson
import uvloop
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode

from sosmed import Settings, configure, shutdown, warm_connections_async
from sosmed.env import load_env
from sosmed.media.auth import CookieProvider

from .config import BotConfig
from .handlers import router
from .queue import DownloadQueueManager
from .storage import AllowedChatsStore


def build_dispatcher(
    config: BotConfig,
    chats: AllowedChatsStore,
    queue: DownloadQueueManager | None = None,
) -> Dispatcher:
    dispatcher = Dispatcher()
    dispatcher["config"] = config
    dispatcher["chats"] = chats
    dispatcher["queue"] = queue or DownloadQueueManager(config)
    dispatcher.include_router(router)
    return dispatcher


def _orjson_dumps(obj: Any) -> str:
    return orjson.dumps(obj).decode()


async def run_bot() -> None:
    load_env()
    config = BotConfig.from_env()
    configure(Settings(allow_third_party=config.allow_third_party, verbose=True))
    chats = AllowedChatsStore(config.allowed_chats_path)
    queue = DownloadQueueManager(config)

    session_kwargs: dict[str, Any] = {
        "json_loads": orjson.loads,
        "json_dumps": _orjson_dumps,
    }
    if config.api_url:
        session_kwargs["api"] = TelegramAPIServer.from_base(config.api_url, is_local=True)
    session = AiohttpSession(**session_kwargs)
    bot = Bot(
        token=config.token,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dispatcher = build_dispatcher(config, chats, queue)
    warmup_task = asyncio.create_task(warm_connections_async())
    try:
        await dispatcher.start_polling(
            bot,
            allowed_updates=dispatcher.resolve_used_update_types(),
            tasks_shutdown_timeout=10.0,
        )
    finally:
        if not warmup_task.done():
            warmup_task.cancel()
        await queue.close()
        await shutdown()


def _unlock_vault_if_needed(settings: Settings) -> None:
    if not settings.cookie_vault.is_file():
        return
    has_disk = settings.cookie_dir.is_dir() and any(settings.cookie_dir.glob("*.txt"))
    password = os.environ.get("SOSMED_VAULT_PASSWORD")
    if not password and not has_disk and sys.stdin.isatty():
        password = getpass.getpass(f"Cookie vault password ({settings.cookie_vault}): ")
    if password:
        CookieProvider(settings).load_vault_in_memory(settings.cookie_vault, password)


def main() -> None:
    load_env()
    _unlock_vault_if_needed(Settings.from_env())
    uvloop.run(run_bot())


if __name__ == "__main__":  # pragma: no cover
    main()
