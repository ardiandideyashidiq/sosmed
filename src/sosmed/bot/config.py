"""Bot configuration. Secrets come from env; the group allowlist is also persisted."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _ids(value: str) -> frozenset[int]:
    result = set()
    for part in value.split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            result.add(int(part))
    return frozenset(result)


def _xdg_config_home() -> Path:
    override = os.environ.get("XDG_CONFIG_HOME")
    return Path(override).expanduser() if override else Path.home() / ".config"


_TWO_GIB = 2 * 1024 * 1024 * 1024


def _default_max_upload_bytes() -> int:
    raw = (os.environ.get("SOSMED_MAX_UPLOAD_BYTES") or "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else _TWO_GIB


@dataclass(frozen=True)
class BotConfig:
    token: str
    admin_ids: frozenset[int]
    env_allowed_chat_ids: frozenset[int]
    config_home: Path
    max_upload_bytes: int = _TWO_GIB
    progress_min_seconds: float = 6.0
    progress_min_percent: int = 25
    max_links_per_message: int = 10
    max_queue_per_chat: int = 20
    allow_third_party: bool = False
    api_url: str | None = None

    @property
    def allowed_chats_path(self) -> Path:
        return self.config_home / "sosmed" / "allowed_chats.json"

    @classmethod
    def from_env(cls) -> BotConfig:
        token = os.environ.get("BOT_TOKEN") or os.environ.get("SOSMED_BOT_TOKEN") or ""
        if not token:
            raise RuntimeError("set BOT_TOKEN (or SOSMED_BOT_TOKEN) before starting the bot")
        return cls(
            token=token,
            admin_ids=_ids(os.environ.get("SOSMED_ADMIN_IDS", "")),
            env_allowed_chat_ids=_ids(os.environ.get("SOSMED_ALLOWED_CHAT_IDS", "")),
            config_home=_xdg_config_home(),
            max_upload_bytes=_default_max_upload_bytes(),
            allow_third_party=os.environ.get("SOSMED_ALLOW_THIRD_PARTY", "0").lower()
            in {"1", "true", "yes"},
            api_url=(
                os.environ.get("SOSMED_BOT_API_URL")
                or os.environ.get("TELEGRAM_API_URL")
                or ""
            ).strip()
            or None,
        )
