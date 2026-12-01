"""YouTube resolver — yt-dlp engine with proxy, cookie vault, and timeout support."""

from __future__ import annotations

import asyncio
import contextlib
import re
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any

import yt_dlp
from yt_dlp.utils import DownloadError

from ..errors import AuthRequired, FetchError, ResolverFailed
from ..models import AuthTier, MediaItem, MediaKind, MediaResult, Platform
from ..transport import host_of
from .base import ResolveContext, Resolver, _mime_for

_VIDEO_ID_RE = re.compile(r"(?:v=|youtu\.be/|shorts/|embed/|watch/|/v/)([\w-]{11})")
_AUTH_ERROR_MARKERS = (
    "sign in",
    "cookies",
    "not a bot",
    "confirm you",
    "age-restricted",
    "confirm your age",
    "inappropriate for some users",
    "members-only",
    "private video",
    "login",
)
_VIDEO_FORMAT = (
    "bv*[ext=mp4][vcodec^=avc1]+ba[ext=m4a]/"
    "bv*[ext=mp4]+ba[ext=m4a]/"
    "bv*+ba/b[ext=mp4]/b"
)


class _YtdlpLogger:
    """Route yt-dlp messages into sosmed's Loguru logger."""

    def __init__(self, log: Any) -> None:
        self._log = log

    def debug(self, msg: str) -> None:
        if msg.startswith("[debug] "):
            self._log.trace("yt-dlp: {}", msg[8:])
        else:
            self._log.debug("yt-dlp: {}", msg)

    def info(self, msg: str) -> None:
        self._log.debug("yt-dlp: {}", msg)

    def warning(self, msg: str) -> None:
        self._log.warning("yt-dlp: {}", msg)

    def error(self, msg: str) -> None:
        self._log.error("yt-dlp: {}", msg)


def _format_caption(info: dict[str, Any]) -> str | None:
    title = (info.get("title") or "").strip()
    description = (info.get("description") or "").strip()
    if title and description:
        return f"{title}\n\n{description[:400]}"
    return title or (description[:400] if description else None)


def _is_live(info: dict[str, Any]) -> bool:
    return bool(info.get("is_live")) or info.get("live_status") in ("is_live", "is_upcoming")


def _extract_urls(info: dict[str, Any]) -> list[str]:
    requested = info.get("requested_formats")
    if isinstance(requested, list):
        urls = [str(f["url"]) for f in requested if isinstance(f, dict) and f.get("url")]
        if urls:
            return urls
    direct = info.get("url")
    return [str(direct)] if direct else []


def _find_downloaded_file(info: dict[str, Any], work_dir: Path) -> Path | None:
    for entry in info.get("requested_downloads") or ():
        if isinstance(entry, dict) and entry.get("filepath"):
            candidate = Path(entry["filepath"])
            if candidate.is_file():
                return candidate
    if info.get("_filename"):
        candidate = Path(info["_filename"])
        if candidate.is_file():
            return candidate
    files = [
        p
        for p in work_dir.iterdir()
        if p.is_file() and p.suffix not in (".part", ".ytdl", ".temp")
    ]
    if not files:
        return None
    return max(files, key=lambda p: p.stat().st_size)


class YouTubeResolver(Resolver):
    name = "yt-dlp"
    platforms = frozenset({Platform.YOUTUBE})
    min_tier = AuthTier.NONE

    def __init__(self, ydl_factory: type[yt_dlp.YoutubeDL] | Any = yt_dlp.YoutubeDL) -> None:
        self._ydl_factory = ydl_factory

    async def resolve(self, ctx: ResolveContext) -> MediaResult | None:
        match = _VIDEO_ID_RE.search(ctx.url)
        if not match:
            return None
        video_id = match.group(1)
        want_audio = ctx.request.want == "audio" or host_of(ctx.url) == "music.youtube.com"
        dry_run = ctx.request.dry_run
        max_bytes = ctx.settings.max_bytes
        proxy_url = getattr(ctx.client, "proxy_url", None)
        jar = ctx.cookies.load(Platform.YOUTUBE)
        loop = asyncio.get_running_loop()
        on_progress = ctx.request.on_progress
        cancel_event = threading.Event()
        overall_timeout = (
            max(ctx.settings.timeout, 30) if dry_run else max(ctx.settings.timeout * 15, 600)
        )

        def _progress_hook(d: dict[str, Any]) -> None:
            if cancel_event.is_set():
                raise FetchError("youtube download timed out")
            if d.get("status") != "downloading":
                return
            total = int(d.get("total_bytes") or d.get("total_bytes_estimate") or 0)
            done = int(d.get("downloaded_bytes") or 0)
            if done > max_bytes or (total and total > max_bytes):
                raise FetchError(f"refusing to write more than {max_bytes} bytes")
            if on_progress is not None:
                url_hint = str((d.get("info_dict") or {}).get("url") or ctx.url)
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(on_progress, url_hint, done, total)

        def _postprocessor_hook(d: dict[str, Any]) -> None:
            if cancel_event.is_set():
                raise FetchError("youtube download timed out")

        def _run() -> MediaResult:
            with tempfile.TemporaryDirectory(prefix="sosmed-yt-") as tmp_str:
                tmp_dir = Path(tmp_str)
                work_dir = tmp_dir / "work"
                work_dir.mkdir(parents=True, exist_ok=True)

                opts: dict[str, Any] = {
                    "quiet": True,
                    "no_warnings": True,
                    "noprogress": True,
                    "no_color": True,
                    "noplaylist": True,
                    "overwrites": True,
                    "socket_timeout": float(max(ctx.settings.timeout, 30)),
                    "retries": 5,
                    "fragment_retries": 5,
                    "extractor_retries": 3,
                    "file_access_retries": 3,
                    "concurrent_fragment_downloads": 4,
                    "remote_components": ["ejs:github"],
                    "logger": _YtdlpLogger(ctx.log),
                    "outtmpl": str(work_dir / f"youtube_{video_id}.%(ext)s"),
                    "progress_hooks": [_progress_hook],
                    "postprocessor_hooks": [_postprocessor_hook],
                }
                if proxy_url:
                    opts["proxy"] = proxy_url
                if jar is not None:
                    cookie_path = tmp_dir / "cookies.txt"
                    jar.save(str(cookie_path), ignore_discard=True, ignore_expires=True)
                    opts["cookiefile"] = str(cookie_path)

                if want_audio:
                    opts["format"] = "bestaudio/best"
                    opts["postprocessors"] = [
                        {
                            "key": "FFmpegExtractAudio",
                            "preferredcodec": "opus",
                            "preferredquality": "128",
                        }
                    ]
                else:
                    opts["format"] = _VIDEO_FORMAT
                    opts["merge_output_format"] = "mp4"

                def _reject_live(info_dict: dict[str, Any], *, incomplete: bool = False) -> None:
                    if _is_live(info_dict):
                        raise ResolverFailed(self.name, "live streams are not supported")

                opts["match_filter"] = _reject_live

                try:
                    with self._ydl_factory(opts) as ydl:
                        info = ydl.extract_info(ctx.url, download=not dry_run)
                except (FetchError, ResolverFailed, AuthRequired):
                    raise
                except DownloadError as exc:
                    msg = str(exc)
                    lowered = msg.lower()
                    if any(marker in lowered for marker in _AUTH_ERROR_MARKERS):
                        raise AuthRequired("cookies", msg) from exc
                    raise ResolverFailed(self.name, msg, exc) from exc
                except Exception as exc:
                    raise ResolverFailed(self.name, str(exc), exc) from exc

                if not isinstance(info, dict):
                    raise ResolverFailed(self.name, "yt-dlp returned no metadata")
                if "entries" in info and isinstance(info["entries"], list) and info["entries"]:
                    first_entry = next((e for e in info["entries"] if isinstance(e, dict)), None)
                    if first_entry is not None:
                        info = first_entry
                if _is_live(info):
                    raise ResolverFailed(self.name, "live streams are not supported")

                caption = _format_caption(info)
                urls = _extract_urls(info)
                result = MediaResult(
                    platform=Platform.YOUTUBE,
                    via=self.name,
                    caption=caption,
                    urls=urls,
                )
                if dry_run:
                    if not result.urls:
                        raise ResolverFailed(self.name, "no direct video/audio formats")
                    return result

                downloaded = _find_downloaded_file(info, work_dir)
                if downloaded is None:
                    raise ResolverFailed(self.name, "yt-dlp produced no output file")
                size = downloaded.stat().st_size
                if size == 0:
                    raise FetchError(f"empty response from {ctx.url}")
                if size > max_bytes:
                    raise FetchError(f"refusing to write more than {max_bytes} bytes")

                ctx.out_dir.mkdir(parents=True, exist_ok=True)
                dest = ctx.out_dir / f"youtube_{video_id}{downloaded.suffix}"
                shutil.move(str(downloaded), str(dest))

                kind = MediaKind.AUDIO if want_audio else MediaKind.VIDEO
                mime = "audio/opus" if dest.suffix.lower() == ".opus" else _mime_for(dest, kind)
                source_url = result.urls[0] if result.urls else ctx.url
                if not result.urls:
                    result.urls.append(source_url)
                result.items.append(
                    MediaItem(
                        kind=kind,
                        path=dest,
                        source_url=source_url,
                        mime=mime,
                        size=size,
                    )
                )
                return result

        try:
            return await asyncio.wait_for(asyncio.to_thread(_run), timeout=overall_timeout)
        except TimeoutError as exc:
            cancel_event.set()
            raise ResolverFailed(
                self.name, f"yt-dlp timed out after {overall_timeout}s", exc
            ) from exc
