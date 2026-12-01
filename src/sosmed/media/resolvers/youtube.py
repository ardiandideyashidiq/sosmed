"""YouTube resolver — InnerTube player API with persisted API key and httpx HTTP/2."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

from ..errors import AuthRequired, ResolverFailed
from ..models import AuthTier, MediaItem, MediaKind, MediaResult, Platform
from ..transport import FetchError, host_of
from .base import ResolveContext, Resolver, collect

_INNERTUBE_API_KEY: str | None = None
_API_KEY_RE = re.compile(r'"INNERTUBE_API_KEY":"([^"]+)"')
_VIDEO_ID_RE = re.compile(r"(?:v=|youtu\.be/|shorts/|embed/|watch/|/v/)([\w-]{11})")

_PLAYER_CLIENTS: tuple[tuple[str, dict], ...] = (
    (
        "3",
        {
            "clientName": "ANDROID",
            "clientVersion": "21.26.364",
            "androidSdkVersion": 30,
            "userAgent": "com.google.android.youtube/21.26.364 (Linux; U; Android 11) gzip",
            "osName": "Android",
            "osVersion": "11",
            "hl": "en",
        },
    ),
    (
        "92",
        {
            "clientName": "IOS_PRODUCER",
            "clientVersion": "0.147.945",
            "deviceMake": "Apple",
            "deviceModel": "iPhone16,2",
            "userAgent": (
                "com.google.ios.youtubeproducer/0.147.945 "
                "(iPhone16,2; U; CPU iOS 18_3_2 like Mac OS X;)"
            ),
            "osName": "iPhone",
            "osVersion": "18.3.2.22D82",
            "hl": "en",
        },
    ),
    (
        "5",
        {
            "clientName": "IOS",
            "clientVersion": "21.26.4",
            "deviceMake": "Apple",
            "deviceModel": "iPhone16,2",
            "userAgent": (
                "com.google.ios.youtube/21.26.4 "
                "(iPhone16,2; U; CPU iOS 18_3_2 like Mac OS X;)"
            ),
            "osName": "iPhone",
            "osVersion": "18.3.2.22D82",
            "hl": "en",
        },
    ),
)

PLAYER_CLIENT = _PLAYER_CLIENTS[0][1]


def _key_cache_path(cache_dir: Path) -> Path:
    return cache_dir / "yt_innertube_key.txt"


def _load_cached_key(ctx: ResolveContext) -> str | None:
    global _INNERTUBE_API_KEY
    if _INNERTUBE_API_KEY:
        return _INNERTUBE_API_KEY
    if not ctx.settings.cache_enabled:
        return None
    path = _key_cache_path(ctx.settings.cache_dir)
    if path.is_file():
        try:
            key = path.read_text().strip()
            if key:
                _INNERTUBE_API_KEY = key
                return key
        except OSError:
            pass
    return None


def _save_cached_key(ctx: ResolveContext, key: str) -> None:
    global _INNERTUBE_API_KEY
    _INNERTUBE_API_KEY = key
    if not ctx.settings.cache_enabled:
        return
    path = _key_cache_path(ctx.settings.cache_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(key)
    except OSError:
        pass


def _pick_best_video(adaptive: list[dict]) -> dict | None:
    videos = [f for f in adaptive if "video" in f.get("mimeType", "").lower()]
    if not videos:
        return None
    return max(
        videos,
        key=lambda f: (
            f.get("height") or 0,
            "mp4" in f.get("mimeType", "").lower(),
            "avc1" in f.get("mimeType", "").lower(),
            f.get("bitrate") or 0,
        ),
    )


def _pick_best_audio(adaptive: list[dict], *, prefer_mp4: bool) -> dict | None:
    audios = [f for f in adaptive if "audio" in f.get("mimeType", "").lower()]
    if not audios:
        return None
    preferred = "mp4" if prefer_mp4 else "opus"
    pool = [f for f in audios if preferred in f.get("mimeType", "").lower()] or audios
    return max(pool, key=lambda f: f.get("bitrate") or 0)


def _pick_best_progressive(formats: list[dict]) -> dict:
    return max(
        formats,
        key=lambda f: (
            f.get("height") or 0,
            f.get("bitrate") or 0,
            f.get("itag") == 18,
        ),
    )


class YouTubeResolver(Resolver):
    name = "innertube-android"
    platforms = frozenset({Platform.YOUTUBE})
    min_tier = AuthTier.NONE

    async def _api_key(self, ctx: ResolveContext, *, force_refresh: bool = False) -> str:
        if not force_refresh:
            cached = _load_cached_key(ctx)
            if cached:
                return cached
        response = await ctx.client.get(ctx.url, fast=True)
        api_key = _API_KEY_RE.search(response.text)
        if not api_key:
            raise ResolverFailed(self.name, "INNERTUBE_API_KEY not found")
        key = api_key.group(1)
        _save_cached_key(ctx, key)
        return key

    async def _fetch_player(
        self, ctx: ResolveContext, video_id: str, client_id: str, client_ctx: dict
    ) -> dict:
        global _INNERTUBE_API_KEY
        key = await self._api_key(ctx)
        payload = {"context": {"client": client_ctx}, "videoId": video_id}
        headers = {
            "User-Agent": client_ctx["userAgent"],
            "X-YouTube-Client-Name": client_id,
            "X-YouTube-Client-Version": client_ctx["clientVersion"],
        }
        try:
            return await ctx.client.post_json(
                f"https://www.youtube.com/youtubei/v1/player?key={key}",
                payload,
                headers=headers,
                fast=True,
            )
        except FetchError:
            _INNERTUBE_API_KEY = None
            key = await self._api_key(ctx, force_refresh=True)
            return await ctx.client.post_json(
                f"https://www.youtube.com/youtubei/v1/player?key={key}",
                payload,
                headers=headers,
                fast=True,
            )

    async def resolve(self, ctx: ResolveContext) -> MediaResult | None:
        match = _VIDEO_ID_RE.search(ctx.url)
        if not match:
            return None
        video_id = match.group(1)

        data: dict | None = None
        last_status = "UNKNOWN"
        last_reason = ""
        for client_id, client_ctx in _PLAYER_CLIENTS:
            candidate = await self._fetch_player(ctx, video_id, client_id, client_ctx)
            ps = candidate.get("playabilityStatus", {})
            status = ps.get("status")
            if status != "OK":
                last_status = str(status or "UNKNOWN")
                last_reason = ps.get("reason", "")
                ctx.log.debug(
                    "youtube client {} returned status={} ({})",
                    client_ctx["clientName"],
                    last_status,
                    last_reason,
                )
                continue
            streaming = candidate.get("streamingData", {})
            has_urls = any(
                f.get("url")
                for f in (*streaming.get("formats", []), *streaming.get("adaptiveFormats", []))
            )
            if has_urls or (candidate.get("videoDetails") or {}).get("isLive"):
                data = candidate
                break
            last_status = "NO_DIRECT_URLS"
            last_reason = f"{client_ctx['clientName']} returned no direct stream URLs"

        if data is None:
            raise AuthRequired("cookies", f"playabilityStatus={last_status}: {last_reason}")
        details = data.get("videoDetails") or {}
        if details.get("isLive"):
            raise ResolverFailed(self.name, "live streams are not supported")
        streaming = data.get("streamingData", {})
        formats = [f for f in streaming.get("formats", []) if f.get("url")]

        title = details.get("title") or ""
        description = details.get("shortDescription") or ""
        caption = f"{title}\n\n{description[:400]}" if description else title
        result = MediaResult(
            platform=Platform.YOUTUBE, via=self.name, caption=caption.strip() or None
        )
        adaptive = [f for f in streaming.get("adaptiveFormats", []) if f.get("url")]
        want_audio = ctx.request.want == "audio" or host_of(ctx.url) == "music.youtube.com"
        if want_audio:
            audio_res = await self._resolve_audio(ctx, result, adaptive, formats, video_id)
            if audio_res is not None:
                return audio_res

        video = _pick_best_video(adaptive)
        audio = _pick_best_audio(adaptive, prefer_mp4=True)
        if video and audio:
            result.warnings.append("adaptive DASH: merged with ffmpeg")
            if ctx.request.dry_run:
                result.urls.extend([video["url"], audio["url"]])
                return result

            vpath, apath = await asyncio.gather(
                ctx.client.download(
                    video["url"],
                    ctx.out_dir / f"youtube_{video_id}.video.mp4",
                    referer="https://www.youtube.com/",
                ),
                ctx.client.download(
                    audio["url"],
                    ctx.out_dir / f"youtube_{video_id}.audio.m4a",
                    referer="https://www.youtube.com/",
                ),
            )
            merged = ctx.out_dir / f"youtube_{video_id}.mp4"
            try:
                proc = await asyncio.create_subprocess_exec(
                    "ffmpeg", "-y", "-loglevel", "error", "-i", str(vpath), "-i", str(apath),
                    "-c", "copy", str(merged),
                )
                rc = await proc.wait()
                if rc == 0 and merged.is_file():
                    result.urls.append(video["url"])
                    result.items.append(
                        MediaItem(
                            kind=MediaKind.VIDEO,
                            path=merged,
                            source_url=video["url"],
                            mime="video/mp4",
                            size=merged.stat().st_size,
                        )
                    )
                    return result
                if not formats:
                    raise ResolverFailed(self.name, f"ffmpeg exited with {rc}")
                ctx.log.warning("ffmpeg exited with {}, falling back to progressive format", rc)
            except OSError as exc:
                if not formats:
                    raise ResolverFailed(self.name, "ffmpeg merge failed", exc) from exc
                ctx.log.warning("ffmpeg merge failed ({}), falling back to progressive format", exc)
            finally:
                vpath.unlink(missing_ok=True)
                apath.unlink(missing_ok=True)

        if formats:
            chosen = _pick_best_progressive(formats)
            await collect(
                ctx, result, chosen["url"], f"youtube_{video_id}.mp4", MediaKind.VIDEO,
                referer="https://www.youtube.com/",
            )
            return result

        raise ResolverFailed(self.name, "no direct video/audio formats")

    async def _resolve_audio(
        self,
        ctx: ResolveContext,
        result: MediaResult,
        adaptive: list[dict],
        formats: list[dict],
        video_id: str,
    ) -> MediaResult | None:
        best = _pick_best_audio(adaptive, prefer_mp4=False)
        if best is None and not formats:
            return None

        if ctx.request.dry_run:
            chosen_url = best["url"] if best else formats[0]["url"]
            result.urls.append(chosen_url)
            return result

        if best is not None:
            is_opus = "opus" in best.get("mimeType", "").lower()
            raw_ext = ".webm" if is_opus else ".m4a"
            try:
                raw_path = await ctx.client.download(
                    best["url"],
                    ctx.out_dir / f"youtube_{video_id}{raw_ext}",
                    referer="https://www.youtube.com/",
                )
                final_path, mime = await self._to_opus_or_keep(
                    raw_path, ctx.out_dir / f"youtube_{video_id}.opus", copy_only=is_opus
                )
                result.urls.append(best["url"])
                result.items.append(
                    MediaItem(
                        kind=MediaKind.AUDIO,
                        path=final_path,
                        source_url=best["url"],
                        mime=mime,
                        size=final_path.stat().st_size,
                    )
                )
                return result
            except FetchError as exc:
                if not formats:
                    raise
                ctx.log.debug("adaptive audio failed ({}), falling back to progressive audio", exc)

        prog = next((f for f in formats if f.get("itag") == 18), formats[0])
        prog_path = await ctx.client.download(
            prog["url"],
            ctx.out_dir / f"youtube_{video_id}.tmp.mp4",
            referer="https://www.youtube.com/",
        )
        final_path = prog_path
        try:
            opus_path = ctx.out_dir / f"youtube_{video_id}.opus"
            final_path, mime = await self._to_opus_or_keep(prog_path, opus_path, copy_only=False)
        finally:
            if prog_path.exists() and prog_path != final_path:
                prog_path.unlink(missing_ok=True)
        result.urls.append(prog["url"])
        result.items.append(
            MediaItem(
                kind=MediaKind.AUDIO,
                path=final_path,
                source_url=prog["url"],
                mime=mime,
                size=final_path.stat().st_size,
            )
        )
        return result

    @staticmethod
    async def _to_opus_or_keep(
        src_path: Path, opus_path: Path, *, copy_only: bool
    ) -> tuple[Path, str]:
        codec_args = ["-c:a", "copy"] if copy_only else ["-c:a", "libopus", "-b:a", "128k"]
        try:
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-y", "-loglevel", "error", "-i", str(src_path),
                "-vn", *codec_args, str(opus_path),
            )
            if await proc.wait() == 0 and opus_path.is_file():
                src_path.unlink(missing_ok=True)
                return opus_path, "audio/opus"
        except OSError:
            pass
        return src_path, ("audio/webm" if src_path.suffix == ".webm" else "audio/mp4")
