"""aiogram handlers: /start, admin group allowlist, and passive link capture."""

from __future__ import annotations

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import Message
from loguru import logger

from .config import BotConfig
from .extract import extract_links_from_message
from .messages import (
    build_group_only_message,
    build_group_updated_message,
    build_groups_list_message,
    build_help_message,
    build_queue_full_message,
)
from .queue import DownloadQueueManager
from .storage import AllowedChatsStore

router = Router()


def _is_admin(message: Message, config: BotConfig) -> bool:
    return bool(message.from_user and message.from_user.id in config.admin_ids)


def _require_admin(message: Message, config: BotConfig, command: str) -> bool:
    if _is_admin(message, config):
        return True
    logger.debug(
        "ignoring /{} from non-admin user_id={} chat_id={}",
        command,
        message.from_user.id if message.from_user else None,
        message.chat.id,
    )
    return False


@router.message(CommandStart())
async def start(message: Message, config: BotConfig) -> None:
    msg = build_help_message(_is_admin(message, config))
    await message.reply(**msg.as_kwargs(), allow_sending_without_reply=True)


@router.message(Command("allowgroup"))
async def allowgroup(message: Message, config: BotConfig, chats: AllowedChatsStore) -> None:
    if not _require_admin(message, config, "allowgroup"):
        return
    if message.chat.type not in {"group", "supergroup"}:
        await message.reply(**build_group_only_message().as_kwargs(), allow_sending_without_reply=True)
        return
    added = chats.add(message.chat.id)
    action = "ditambahkan ke daftar" if added else "sudah ada di daftar"
    await message.reply(
        **build_group_updated_message(message.chat.id, action).as_kwargs(),
        allow_sending_without_reply=True,
    )


@router.message(Command("denygroup"))
async def denygroup(message: Message, config: BotConfig, chats: AllowedChatsStore) -> None:
    if not _require_admin(message, config, "denygroup"):
        return
    if message.chat.type not in {"group", "supergroup"}:
        await message.reply(**build_group_only_message().as_kwargs(), allow_sending_without_reply=True)
        return
    removed = chats.remove(message.chat.id)
    action = "dihapus dari daftar" if removed else "tidak ada di daftar"
    await message.reply(
        **build_group_updated_message(message.chat.id, action).as_kwargs(),
        allow_sending_without_reply=True,
    )


@router.message(Command("groups"))
async def list_groups(message: Message, config: BotConfig, chats: AllowedChatsStore) -> None:
    if not _require_admin(message, config, "groups"):
        return
    env_ids = sorted(config.env_allowed_chat_ids)
    stored = chats.ids()
    await message.reply(
        **build_groups_list_message(env_ids, stored).as_kwargs(),
        allow_sending_without_reply=True,
    )


@router.message(F.text | F.caption)
async def handle_links(
    message: Message,
    bot: Bot,
    config: BotConfig,
    chats: AllowedChatsStore,
    queue: DownloadQueueManager,
) -> None:
    if message.from_user and message.from_user.is_bot:
        logger.debug(
            "ignoring bot message chat_id={} user_id={}",
            message.chat.id,
            message.from_user.id,
        )
        return
    text = message.text or message.caption or ""
    if text.startswith("/"):
        return
    if message.chat.type in {"group", "supergroup"} and not chats.allowed(message.chat.id, config):
        logger.debug("ignoring unallowed {} chat_id={}", message.chat.type, message.chat.id)
        return

    links = extract_links_from_message(message)
    logger.debug("incoming text={!r} links={}", text[:300], links)
    if not links:
        return

    links = links[: config.max_links_per_message]
    thread_id = getattr(message, "message_thread_id", None)
    enqueued = await queue.enqueue(
        bot,
        message.chat.id,
        links,
        reply_to=message.message_id,
        message_thread_id=thread_id,
    )
    if enqueued.dropped > 0:
        await message.reply(
            **build_queue_full_message(config.max_queue_per_chat, enqueued.dropped).as_kwargs(),
            allow_sending_without_reply=True,
        )
