"""Persistent allowed-chat store: JSON under the XDG config directory."""

from __future__ import annotations

import os
from pathlib import Path

import orjson
from loguru import logger

from .config import BotConfig


class AllowedChatsStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._ids: set[int] = self._load()

    def _load(self) -> set[int]:
        if not self.path.is_file():
            return set()
        try:
            data = orjson.loads(self.path.read_bytes())
            return {int(chat_id) for chat_id in data.get("allowed_chat_ids", [])}
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("could not read {}: {}", self.path, exc)
            return set()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".json.tmp")
        temp.write_bytes(
            orjson.dumps({"allowed_chat_ids": sorted(self._ids)}, option=orjson.OPT_INDENT_2)
        )
        os.replace(temp, self.path)

    def contains(self, chat_id: int) -> bool:
        return chat_id in self._ids

    def add(self, chat_id: int) -> bool:
        if chat_id in self._ids:
            return False
        self._ids.add(chat_id)
        self._save()
        return True

    def remove(self, chat_id: int) -> bool:
        if chat_id not in self._ids:
            return False
        self._ids.remove(chat_id)
        self._save()
        return True

    def ids(self) -> tuple[int, ...]:
        return tuple(sorted(self._ids))

    def allowed(self, chat_id: int, config: BotConfig) -> bool:
        return chat_id in config.env_allowed_chat_ids or self.contains(chat_id)
