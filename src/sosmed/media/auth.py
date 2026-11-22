"""Credential lookup. Secrets stay in memory or encrypted vault, never in source or logs."""

from __future__ import annotations

import io
import os
from http.cookiejar import MozillaCookieJar
from pathlib import Path

from .cache import auth_fingerprint
from .config import Settings
from .cookie_vault import unlock_cookies_to_memory
from .logging import get_logger
from .models import Platform

_COOKIE_CACHE: dict[Path, tuple[int, MozillaCookieJar, str]] = {}
_MEMORY_COOKIES: dict[Platform, tuple[MozillaCookieJar, str]] = {}


def clear_memory_cookies() -> None:
    _MEMORY_COOKIES.clear()


class CookieProvider:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.log = get_logger()

    def path_for(self, platform: Platform) -> Path:
        return self.settings.cookie_dir / f"{platform.value}.txt"

    def load_vault_in_memory(self, vault_path: Path, password: str) -> int:
        """Decrypt vault_path directly into in-memory MozillaCookieJars (zero disk plaintext)."""
        files = unlock_cookies_to_memory(vault_path, password)
        loaded = 0
        for platform in Platform:
            text = files.get(f"{platform.value}.txt")
            if not text:
                continue
            jar = MozillaCookieJar()
            jar._really_load(io.StringIO(text), f"<vault:{platform.value}>", True, True)
            fp = auth_fingerprint(jar)
            _MEMORY_COOKIES[platform] = (jar, fp)
            loaded += 1
            self.log.debug("loaded {} cookies from vault into memory for {}", len(jar), platform.value)
        return loaded

    def load_with_fingerprint(self, platform: Platform) -> tuple[MozillaCookieJar | None, str]:
        mem = _MEMORY_COOKIES.get(platform)
        if mem is not None:
            return mem
        path = self.path_for(platform)
        if not path.is_file():
            self.log.debug("no cookie file for {}", platform.value)
            return None, "anon"
        mtime_ns = path.stat().st_mtime_ns
        cached = _COOKIE_CACHE.get(path)
        if cached is not None and cached[0] == mtime_ns:
            return cached[1], cached[2]
        jar = MozillaCookieJar(str(path))
        jar.load(ignore_discard=True, ignore_expires=True)
        fp = auth_fingerprint(jar)
        _COOKIE_CACHE[path] = (mtime_ns, jar, fp)
        self.log.debug("loaded {} cookies from {}", len(jar), path.name)
        return jar, fp

    def load(self, platform: Platform) -> MozillaCookieJar | None:
        jar, _ = self.load_with_fingerprint(platform)
        return jar

    def preload_all(self) -> None:
        for platform in Platform:
            self.load(platform)

    @staticmethod
    def bearer(jar: MozillaCookieJar | None) -> str | None:
        return next((c.value for c in jar if c.name == "token_v2"), None) if jar else None

    def headers_for(self, platform: Platform) -> dict[str, str]:
        if platform is Platform.INSTAGRAM:
            return {
                "x-ig-app-id": os.environ.get("SOSMED_IG_APP_ID", "936619743392459"),
                "Referer": "https://www.instagram.com/",
            }
        if platform is Platform.TIKTOK:
            return {"Referer": "https://www.tiktok.com/"}
        if platform is Platform.REDDIT:
            return {"User-Agent": "python:sosmed:0.1 (by /u/anonymous)"}
        if platform is Platform.FACEBOOK:
            return {"Referer": "https://www.facebook.com/"}
        if platform is Platform.X:
            return {"Referer": "https://twitter.com/"}
        return {}
