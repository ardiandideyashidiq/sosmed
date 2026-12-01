"""Environment-driven settings. No secrets are stored here, only paths."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env_path(name: str, default: str) -> Path:
    return Path(os.environ.get(name) or default).expanduser()


def _cache_default() -> Path:
    base = os.environ.get("XDG_CACHE_HOME")
    root = Path(base).expanduser() if base else Path.home() / ".cache"
    return root / "sosmed"


_TWO_GIB = 2 * 1024 * 1024 * 1024


def _default_max_bytes() -> int:
    raw = (os.environ.get("SOSMED_MAX_BYTES") or "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else _TWO_GIB


def _default_proxy() -> str | None:
    if explicit := os.environ.get("SOSMED_PROXY"):
        return explicit.strip() or None
    for key in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        val = (os.environ.get(key) or "").strip()
        if val.lower().startswith(("trojan://", "vless://")):
            return val
    return None


@dataclass(frozen=True)
class Settings:
    cookie_dir: Path = field(default_factory=lambda: _env_path("SOSMED_COOKIE_DIR", "cookies"))
    cookie_vault: Path = field(default_factory=lambda: _env_path("SOSMED_COOKIE_VAULT", "cookies.enc"))
    out_dir: Path = field(default_factory=lambda: _env_path("SOSMED_OUT_DIR", "out"))
    log_dir: Path = field(default_factory=lambda: _env_path("SOSMED_LOG_DIR", "logs"))
    cache_dir: Path = field(
        default_factory=lambda: _env_path("SOSMED_CACHE_DIR", str(_cache_default()))
    )
    cache_enabled: bool = True
    cache_ttl: int = 3600
    link_cache_ttl: int = 900
    impersonate: str = "firefox"
    timeout: int = 40
    connect_timeout: float = 2.0
    resolve_timeout: float = 5.0
    max_bytes: int = field(default_factory=_default_max_bytes)
    allow_third_party: bool = False
    verbose: bool = True
    proxy: str | None = field(default_factory=_default_proxy)

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            allow_third_party=os.environ.get("SOSMED_ALLOW_THIRD_PARTY", "0").lower()
            in {"1", "true", "yes"},
            verbose=os.environ.get("SOSMED_VERBOSE", "1").lower() not in {"0", "false", "no"},
            timeout=int(os.environ.get("SOSMED_TIMEOUT", "40")),
            connect_timeout=float(os.environ.get("SOSMED_CONNECT_TIMEOUT", "2.0")),
            resolve_timeout=float(os.environ.get("SOSMED_RESOLVE_TIMEOUT", "5.0")),
            cache_enabled=os.environ.get("SOSMED_CACHE", "1").lower() not in {"0", "false", "no"},
            cache_ttl=int(os.environ.get("SOSMED_CACHE_TTL", "3600")),
            link_cache_ttl=int(os.environ.get("SOSMED_LINK_CACHE_TTL", "900")),
            max_bytes=_default_max_bytes(),
            proxy=_default_proxy(),
        )
