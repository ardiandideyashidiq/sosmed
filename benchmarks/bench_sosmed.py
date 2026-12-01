"""Self-contained offline benchmark suite for sosmed.

Measures 5 workloads without making any live network requests:
1. bench_startup        - Cold subprocess imports, configure(), cookie preload, CLI --help
2. bench_parsers        - Multi-MB HTML/JSON extractors and resolver dry-runs
3. bench_download_cache - 16 MiB single & 8x1 MiB carousel via 127.0.0.1 HTTP + MediaCache
4. bench_bot_queue      - DownloadQueueManager under uvloop with deterministic async stubs
5. bench_formatting     - Telegram caption, text message, and queue status rendering
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import orjson
import uvloop
from loguru import logger

from sosmed.bot.config import BotConfig
from sosmed.bot.messages import JobOutcome, build_queue_status_message
from sosmed.bot.queue import DownloadQueueManager
from sosmed.bot.sender import caption_kwargs, text_message_kwargs
from sosmed.media.api import configure, shutdown
from sosmed.media.auth import CookieProvider
from sosmed.media.cache import MediaCache
from sosmed.media.config import Settings
from sosmed.media.extractors import iter_json_scripts
from sosmed.media.models import (
    MediaItem,
    MediaKind,
    MediaRequest,
    MediaResult,
    Platform,
)
from sosmed.media.resolvers.base import ResolveContext
from sosmed.media.resolvers.facebook import FacebookResolver
from sosmed.media.resolvers.instagram import InstagramResolver
from sosmed.media.resolvers.tiktok import TikTokResolver
from sosmed.media.resolvers.youtube import YouTubeResolver
from sosmed.media.transport import (
    balanced_object,
    close_shared_clients,
    embedded_query_data,
    find_blocks,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKLOAD_NAMES = (
    "bench_startup",
    "bench_parsers",
    "bench_download_cache",
    "bench_bot_queue",
    "bench_formatting",
)


# ---------------------------------------------------------------------------
# Statistical & Formatting Helpers
# ---------------------------------------------------------------------------


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    idx = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = int(idx)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = idx - lo
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac


def _summarize_ms(
    samples_ms: list[float],
    *,
    payload_bytes: int | None = None,
    include_ops: bool = False,
) -> dict[str, Any]:
    ordered = sorted(samples_ms)
    median_ms = statistics.median(ordered)
    mean_ms = statistics.fmean(ordered)
    p95_ms = _percentile(ordered, 95.0)
    total_sec = sum(ordered) / 1000.0
    entry: dict[str, Any] = {
        "iterations": len(ordered),
        "median_ms": round(median_ms, 3),
        "p95_ms": round(p95_ms, 3),
        "mean_ms": round(mean_ms, 3),
        "min_ms": round(ordered[0], 3),
        "max_ms": round(ordered[-1], 3),
    }
    if include_ops:
        ops_per_sec = len(ordered) / total_sec if total_sec > 0 else 0.0
        entry["ops_per_sec"] = round(ops_per_sec, 2)
    if payload_bytes is not None:
        entry["payload_bytes"] = payload_bytes
        mib = payload_bytes / (1024 * 1024)
        median_sec = median_ms / 1000.0
        entry["mb_per_sec"] = round(mib / median_sec, 2) if median_sec > 0 else 0.0
    return entry


# ---------------------------------------------------------------------------
# Self-Contained Offline Fakes (zero imports from tests/)
# ---------------------------------------------------------------------------


@dataclass
class _FakeResponse:
    text: str = ""
    url: str = ""
    status_code: int = 200
    content: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.content and self.text:
            self.content = self.text.encode("utf-8")


class _FakeClient:
    def __init__(
        self,
        *,
        get: dict[str, _FakeResponse] | None = None,
        post: dict[str, Any] | None = None,
    ) -> None:
        self._get = get or {}
        self._post = post or {}
        self.cookies = None
        self.downloads: list[str] = []

    async def get(self, url: str, **_kwargs: Any) -> _FakeResponse:
        for pattern, resp in self._get.items():
            if pattern in url:
                return resp
        raise AssertionError(f"unexpected GET {url}")

    async def post_json(
        self, url: str, data: Any = None, **_kwargs: Any
    ) -> Any:
        for pattern, payload in self._post.items():
            if pattern in url:
                return payload
        raise AssertionError(f"unexpected POST {url}")

    async def download(self, url: str, destination: Path, **_kwargs: Any) -> Path:
        self.downloads.append(url)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"media")
        return destination


class _NullLogger:
    def debug(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    def info(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    def warning(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    def error(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    def exception(self, *_args: Any, **_kwargs: Any) -> None:
        pass


def _make_ctx(
    settings: Settings,
    provider: CookieProvider,
    platform_val: Platform,
    url: str,
    client: Any,
    **request_kwargs: Any,
) -> ResolveContext:
    return ResolveContext(
        request=MediaRequest(url=url, **request_kwargs),
        settings=settings,
        client=client,
        cookies=provider,
        platform=platform_val,
        log=_NullLogger(),
    )


class _FakeBot:
    def __init__(self) -> None:
        self._next_id = 0
        self.sends = 0
        self.edits = 0
        self.deletes = 0

    async def send_message(self, **_kwargs: Any) -> SimpleNamespace:
        self._next_id += 1
        self.sends += 1
        return SimpleNamespace(message_id=self._next_id)

    async def edit_message_text(self, **_kwargs: Any) -> None:
        self.edits += 1

    async def delete_message(self, **_kwargs: Any) -> None:
        self.deletes += 1


# ---------------------------------------------------------------------------
# Workload 1: bench_startup
# ---------------------------------------------------------------------------


def _write_netscape_cookies(cookie_dir: Path, lines_per_file: int = 25) -> None:
    cookie_dir.mkdir(parents=True, exist_ok=True)
    domains = {
        Platform.YOUTUBE: "youtube.com",
        Platform.FACEBOOK: "facebook.com",
        Platform.INSTAGRAM: "instagram.com",
        Platform.TIKTOK: "tiktok.com",
        Platform.REDDIT: "reddit.com",
        Platform.X: "x.com",
    }
    for plat in Platform:
        domain = domains[plat]
        rows = ["# Netscape HTTP Cookie File"]
        for idx in range(lines_per_file):
            rows.append(
                f".{domain}\tTRUE\t/\tTRUE\t1893456000\t"
                f"bench_ck_{idx:02d}\tval_{plat.value}_{idx:02d}"
            )
        (cookie_dir / f"{plat.value}.txt").write_text("\n".join(rows) + "\n")


def _time_subprocess(cmd: list[str], env: dict[str, str]) -> float:
    t0 = time.perf_counter()
    subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        check=True,
    )
    return (time.perf_counter() - t0) * 1000.0


def bench_startup(
    iterations: int | None = None,
    *,
    smoke: bool = False,
    tmp_dir: Path | None = None,
) -> dict[str, Any]:
    iters = iterations if iterations is not None else (1 if smoke else 5)
    with tempfile.TemporaryDirectory(
        prefix="sosmed-bench-startup-",
        dir=str(tmp_dir) if tmp_dir is not None else None,
    ) as raw_tmp:
        root = Path(raw_tmp)
        empty_dir = root / "empty"
        full_dir = root / "full"
        for base in (empty_dir, full_dir):
            for sub in ("cookies", "logs", "cache", "out"):
                (base / sub).mkdir(parents=True, exist_ok=True)
        _write_netscape_cookies(full_dir / "cookies", lines_per_file=25)

        sub_env = os.environ.copy()
        src_path = str(REPO_ROOT / "src")
        existing_pp = sub_env.get("PYTHONPATH", "")
        sub_env["PYTHONPATH"] = (
            f"{src_path}{os.pathsep}{existing_pp}" if existing_pp else src_path
        )
        sub_env["XDG_CACHE_HOME"] = str(root / "xdg_cache")
        sub_env["XDG_CONFIG_HOME"] = str(root / "xdg_config")

        # Warm OS page cache for Python binary itself before timing probes.
        subprocess.run(
            [sys.executable, "-c", "pass"],
            cwd=str(REPO_ROOT),
            env=sub_env,
            capture_output=True,
            check=True,
        )

        def _configure_cmd(base: Path) -> list[str]:
            code = (
                "import asyncio; from pathlib import Path; "
                "from sosmed import Settings, configure, shutdown; "
                f"configure(Settings("
                f"cookie_dir=Path({str(base / 'cookies')!r}), "
                f"log_dir=Path({str(base / 'logs')!r}), "
                f"cache_dir=Path({str(base / 'cache')!r}), "
                f"out_dir=Path({str(base / 'out')!r}), "
                f"verbose=False)); "
                "asyncio.run(shutdown())"
            )
            return [sys.executable, "-c", code]

        probes: dict[str, list[str]] = {
            "import_sosmed": [sys.executable, "-c", "import sosmed"],
            "import_sosmed_media": [sys.executable, "-c", "import sosmed.media"],
            "configure_empty_cookies": _configure_cmd(empty_dir),
            "configure_6_cookie_files": _configure_cmd(full_dir),
            "cli_help": [sys.executable, "-m", "sosmed.cli", "--help"],
        }

        timings: dict[str, list[float]] = {name: [] for name in probes}
        for _ in range(iters):
            for name, cmd in probes.items():
                timings[name].append(_time_subprocess(cmd, sub_env))

        results: dict[str, Any] = {
            name: _summarize_ms(samples) for name, samples in timings.items()
        }
        overhead = (
            results["configure_6_cookie_files"]["median_ms"]
            - results["configure_empty_cookies"]["median_ms"]
        )
        results["cookie_preload_overhead_ms"] = round(overhead, 3)
        return results


# ---------------------------------------------------------------------------
# Workload 2: bench_parsers
# ---------------------------------------------------------------------------


def _build_fb_payload() -> bytes:
    decoy_nodes = [
        {"node": {"id": f"decoy_{i}", "story": {"text": "x" * 160}}}
        for i in range(550)
    ]
    decoy_obj = {
        "ScheduledServerJS": True,
        "require": [[{"__bbox": {"result": {"data": {"edges": decoy_nodes}}}}]],
        "s": 1,
    }
    decoy_script = b"<script data-sjs>" + orjson.dumps(decoy_obj) + b"</script>"
    target_obj = {
        "ScheduledServerJS": True,
        "require": [
            [
                "RelayPrefetchedStreamCache",
                "next",
                [],
                [
                    {
                        "__bbox": {
                            "result": {
                                "data": {
                                    "video": {
                                        "creation_story": {
                                            "short_form_video_context": {
                                                "playback_video": {
                                                    "id": "123456789",
                                                    "browser_native_hd_url": (
                                                        "https://cdn.example.com/fb_123456789.mp4"
                                                    ),
                                                }
                                            },
                                            "message": {"text": "FB bench"},
                                        }
                                    }
                                }
                            }
                        }
                    }
                ],
            ]
        ],
    }
    target_script = b"<script data-sjs>" + orjson.dumps(target_obj) + b"</script>"
    return b"<html><body>" + (decoy_script * 36) + target_script + b"</body></html>"


def _build_ig_payload() -> bytes:
    decoy_nodes = [
        {"node": {"pk": f"ig_{i}", "caption": {"text": "y" * 160}}}
        for i in range(510)
    ]
    decoy_obj = {"__bbox": {"result": {"data": {"edges": decoy_nodes}}}}
    decoy_script = (
        b'<script type="application/json">' + orjson.dumps(decoy_obj) + b"</script>"
    )
    target_obj = {
        "__bbox": {
            "result": {
                "data": {
                    "xig_polaris_media": {
                        "if_not_gated_logged_out": {
                            "video_versions": [
                                {
                                    "url": "https://cdn.example.com/ig_small.mp4",
                                    "width": 540,
                                    "height": 960,
                                },
                                {
                                    "url": "https://cdn.example.com/ig_large.mp4",
                                    "width": 1080,
                                    "height": 1920,
                                },
                            ],
                            "caption": {"text": "IG bench"},
                        }
                    }
                }
            }
        }
    }
    target_script = (
        b'<script type="application/json">' + orjson.dumps(target_obj) + b"</script>"
    )
    return b"<html><body>" + (decoy_script * 15) + target_script + b"</body></html>"


def _build_tt_payload() -> str:
    bloat = [{"id": f"u_{i}", "bio": "t" * 1000} for i in range(1500)]
    sigi = {
        "ItemModule": {
            "123456789": {
                "desc": "TT bench",
                "video": {"playAddr": "https://cdn.example.com/tt.mp4"},
            }
        },
        "UserModule": {"users": bloat},
        "SEOState": {"padding": "z" * 100_000},
    }
    raw = orjson.dumps(sigi).decode("utf-8")
    return f'<html><body><script id="SIGI_STATE">{raw}</script></body></html>'


def _build_yt_payload() -> str:
    bloat = [{"itag": 100 + i, "note": "w" * 1000} for i in range(1450)]
    player = {
        "videoDetails": {"videoId": "dQw4w9WgXcQ"},
        "streamingData": {"adaptiveFormats": bloat},
    }
    raw = orjson.dumps(player).decode("utf-8")
    return (
        '<html><head><script>ytcfg.set({"INNERTUBE_API_KEY":"BENCH_YT_KEY"});'
        "</script></head><body>"
        f"<script>var ytInitialPlayerResponse = {raw};</script>"
        "</body></html>"
    )


def _time_sync(fn: Callable[[], Any], iterations: int) -> list[float]:
    samples: list[float] = []
    for _ in range(iterations):
        t0 = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - t0) * 1000.0)
    return samples


def bench_parsers(
    iterations: int | None = None,
    *,
    smoke: bool = False,
    tmp_dir: Path | None = None,
) -> dict[str, Any]:
    iters = iterations if iterations is not None else (1 if smoke else 20)

    fb_bytes = _build_fb_payload()
    ig_bytes = _build_ig_payload()
    tt_html = _build_tt_payload()
    yt_html = _build_yt_payload()
    tt_bytes_len = len(tt_html.encode("utf-8"))
    yt_bytes_len = len(yt_html.encode("utf-8"))

    # Pre-parsed structures for tree traversal microbenchmarks
    fb_all_blocks = [
        b
        for b in iter_json_scripts(fb_bytes, marker=b"data-sjs>")
        if isinstance(b, dict)
    ]
    ig_parsed_dict = {
        "roots": list(
            iter_json_scripts(ig_bytes, marker=b'<script type="application/json">')
        )
    }

    # Verify direct extractor expectations before timing
    fb_hits = list(
        iter_json_scripts(fb_bytes, marker=b"data-sjs>", contains=(b"123456789",))
    )
    assert len(fb_hits) == 1
    found_fb = find_blocks(
        fb_all_blocks,
        lambda o: str(o.get("id")) == "123456789" or str(o.get("videoId")) == "123456789",
    )
    assert len(found_fb) == 1
    ig_data = embedded_query_data(ig_parsed_dict)
    assert len(ig_data) == 16
    assert "ItemModule" in balanced_object(tt_html, "SIGI_STATE")
    assert "videoDetails" in balanced_object(yt_html, "ytInitialPlayerResponse =")

    extractors: dict[str, Any] = {
        "iter_json_scripts_fb": _summarize_ms(
            _time_sync(
                lambda: list(
                    iter_json_scripts(
                        fb_bytes, marker=b"data-sjs>", contains=(b"123456789",)
                    )
                ),
                iters,
            ),
            payload_bytes=len(fb_bytes),
            include_ops=True,
        ),
        "find_blocks_fb": _summarize_ms(
            _time_sync(
                lambda: find_blocks(
                    fb_all_blocks,
                    lambda o: (
                        str(o.get("id")) == "123456789"
                        or str(o.get("videoId")) == "123456789"
                    ),
                ),
                iters,
            ),
            payload_bytes=len(fb_bytes),
            include_ops=True,
        ),
        "embedded_query_data_ig": _summarize_ms(
            _time_sync(lambda: embedded_query_data(ig_parsed_dict), iters),
            payload_bytes=len(ig_bytes),
            include_ops=True,
        ),
        "balanced_object_tiktok_sigi": _summarize_ms(
            _time_sync(lambda: balanced_object(tt_html, "SIGI_STATE"), iters),
            payload_bytes=tt_bytes_len,
            include_ops=True,
        ),
        "balanced_object_yt_trailing_semicolon": _summarize_ms(
            _time_sync(
                lambda: balanced_object(yt_html, "ytInitialPlayerResponse ="),
                iters,
            ),
            payload_bytes=yt_bytes_len,
            include_ops=True,
        ),
    }

    with tempfile.TemporaryDirectory(
        prefix="sosmed-bench-parsers-",
        dir=str(tmp_dir) if tmp_dir is not None else None,
    ) as raw_tmp:
        root = Path(raw_tmp)
        settings = Settings(
            cookie_dir=root / "cookies",
            log_dir=root / "logs",
            cache_dir=root / "cache",
            out_dir=root / "out",
            cache_enabled=False,
            verbose=False,
        )
        provider = CookieProvider(settings)

        fb_client = _FakeClient(
            get={
                "facebook.com/reel/123456789": _FakeResponse(
                    content=fb_bytes,
                    url="https://www.facebook.com/reel/123456789/",
                )
            }
        )
        ig_client = _FakeClient(
            get={
                "instagram.com/reel/": _FakeResponse(
                    content=ig_bytes,
                    url="https://www.instagram.com/reel/abc/",
                )
            }
        )
        tt_client = _FakeClient(
            get={
                "tiktok.com/@u/video/": _FakeResponse(
                    text=tt_html,
                    url="https://www.tiktok.com/@u/video/123456789",
                )
            }
        )
        yt_client = _FakeClient(
            get={"youtube.com/watch": _FakeResponse(text=yt_html)},
            post={
                "youtubei/v1/player": {
                    "playabilityStatus": {"status": "OK"},
                    "videoDetails": {"title": "YT bench", "isLive": False},
                    "streamingData": {
                        "formats": [
                            {
                                "itag": 18,
                                "mimeType": "video/mp4",
                                "url": "https://cdn.example.com/yt.mp4",
                            }
                        ]
                    },
                }
            },
        )

        fb_ctx = _make_ctx(
            settings,
            provider,
            Platform.FACEBOOK,
            "https://www.facebook.com/reel/123456789/",
            fb_client,
            dry_run=True,
        )
        ig_ctx = _make_ctx(
            settings,
            provider,
            Platform.INSTAGRAM,
            "https://www.instagram.com/reel/abc/",
            ig_client,
            dry_run=True,
        )
        tt_ctx = _make_ctx(
            settings,
            provider,
            Platform.TIKTOK,
            "https://www.tiktok.com/@u/video/123456789",
            tt_client,
            dry_run=True,
        )
        yt_ctx = _make_ctx(
            settings,
            provider,
            Platform.YOUTUBE,
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            yt_client,
            dry_run=True,
        )

        async def _run_resolvers() -> dict[str, Any]:
            class _BenchYdl:
                def __init__(self, opts: dict[str, Any]) -> None:
                    self.opts = opts

                def __enter__(self):
                    return self

                def __exit__(self, *args: object) -> None:
                    return None

                def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
                    return {
                        "title": "Bench Video",
                        "url": "https://cdn.example.com/yt.mp4",
                    }

            fb_res_inst = FacebookResolver()
            ig_res_inst = InstagramResolver()
            tt_res_inst = TikTokResolver()
            yt_res_inst = YouTubeResolver(ydl_factory=_BenchYdl)

            async def _bench_one(
                coro_factory: Callable[[], Any],
                expected_url: str,
                payload_size: int,
            ) -> dict[str, Any]:
                samples: list[float] = []
                for _ in range(iters):
                    t0 = time.perf_counter()
                    res = await coro_factory()
                    samples.append((time.perf_counter() - t0) * 1000.0)
                    assert res is not None
                    assert res.urls == [expected_url], f"unexpected urls: {res.urls}"
                return _summarize_ms(
                    samples, payload_bytes=payload_size, include_ops=True
                )

            def _yt_call() -> Any:
                return yt_res_inst.resolve(yt_ctx)

            return {
                "resolver_facebook": await _bench_one(
                    lambda: fb_res_inst.resolve(fb_ctx),
                    "https://cdn.example.com/fb_123456789.mp4",
                    len(fb_bytes),
                ),
                "resolver_instagram": await _bench_one(
                    lambda: ig_res_inst.resolve(ig_ctx),
                    "https://cdn.example.com/ig_large.mp4",
                    len(ig_bytes),
                ),
                "resolver_tiktok": await _bench_one(
                    lambda: tt_res_inst.resolve(tt_ctx),
                    "https://cdn.example.com/tt.mp4",
                    tt_bytes_len,
                ),
                "resolver_youtube": await _bench_one(
                    _yt_call,
                    "https://cdn.example.com/yt.mp4",
                    yt_bytes_len,
                ),
            }

        resolvers = asyncio.run(_run_resolvers())

    return {"extractors": extractors, "resolvers": resolvers}


# ---------------------------------------------------------------------------
# Workload 3: bench_download_cache
# ---------------------------------------------------------------------------


def bench_download_cache(
    iterations: int | None = None,
    *,
    smoke: bool = False,
    tmp_dir: Path | None = None,
) -> dict[str, Any]:
    iters = iterations if iterations is not None else (1 if smoke else 5)
    single_size = 16 * 1024 * 1024
    item_size = 1024 * 1024
    carousel_count = 8
    carousel_total_size = item_size * carousel_count

    single_payload = b"A" * single_size
    item_payload = b"B" * item_size

    async def _handle_client(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            while True:
                raw_head = await reader.readuntil(b"\r\n\r\n")
                lines = raw_head.decode("ascii", "replace").split("\r\n")
                req_line = lines[0].split(" ")
                target = req_line[1] if len(req_line) >= 2 else "/"
                path_only = target.split("?", 1)[0]

                conn_close = any(
                    line.lower().startswith("connection:")
                    and "close" in line.lower()
                    for line in lines[1:]
                )

                if path_only == "/single.mp4":
                    body = single_payload
                    ctype = "video/mp4"
                elif path_only.startswith("/item_") and path_only.endswith(".jpg"):
                    body = item_payload
                    ctype = "image/jpeg"
                else:
                    writer.write(
                        b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    )
                    await writer.drain()
                    break

                header = (
                    f"HTTP/1.1 200 OK\r\n"
                    f"Content-Type: {ctype}\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    f"Connection: {'close' if conn_close else 'keep-alive'}\r\n\r\n"
                ).encode("ascii")
                writer.write(header)
                writer.write(body)
                await writer.drain()
                if conn_close:
                    break
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    with tempfile.TemporaryDirectory(
        prefix="sosmed-bench-dl-",
        dir=str(tmp_dir) if tmp_dir is not None else None,
    ) as raw_tmp:
        root = Path(raw_tmp)
        settings = Settings(
            out_dir=root / "out",
            cache_dir=root / "cache",
            log_dir=root / "logs",
            cookie_dir=root / "cookies",
            cache_enabled=True,
            verbose=False,
        )

        async def _runner() -> dict[str, Any]:
            from sosmed.media.transport import Client

            configure(settings)
            logger.remove()
            server = await asyncio.start_server(
                _handle_client, host="127.0.0.1", port=0
            )
            try:
                sock = server.sockets[0]
                port = int(sock.getsockname()[1])
                client = Client(settings)
                cache = MediaCache(settings)

                # Warm httpx pool once in full mode
                if not smoke:
                    warm_url = f"http://127.0.0.1:{port}/item_0.jpg?warm=1"
                    warm_path = await client.download(
                        warm_url, settings.out_dir / "warm.jpg", image=True
                    )
                    warm_path.unlink(missing_ok=True)

                single_dl_ms: list[float] = []
                single_put_ms: list[float] = []
                single_get_ms: list[float] = []

                for i in range(iters):
                    url = f"http://127.0.0.1:{port}/single.mp4?iter={i}"
                    dest = settings.out_dir / f"single_{i}.mp4"
                    t0 = time.perf_counter()
                    path = await client.download(url, dest)
                    single_dl_ms.append((time.perf_counter() - t0) * 1000.0)

                    res = MediaResult(
                        platform=Platform.YOUTUBE,
                        via="bench",
                        source_url=url,
                        items=[
                            MediaItem(
                                kind=MediaKind.VIDEO,
                                path=path,
                                source_url=url,
                                mime="video/mp4",
                                size=path.stat().st_size,
                            )
                        ],
                    )
                    key = cache.make_key(MediaRequest(url=url), "anon")

                    t1 = time.perf_counter()
                    cache.put(key, res)
                    single_put_ms.append((time.perf_counter() - t1) * 1000.0)

                    t2 = time.perf_counter()
                    cached = cache.get(key)
                    single_get_ms.append((time.perf_counter() - t2) * 1000.0)

                    assert cached is not None
                    assert len(cached.items) == 1
                    assert cached.items[0].size == single_size

                carousel_dl_ms: list[float] = []
                carousel_put_ms: list[float] = []
                carousel_get_ms: list[float] = []

                async def _dl_item(
                    iter_idx: int,
                    idx: int,
                    item_url: str,
                    sem: asyncio.Semaphore,
                ) -> MediaItem:
                    dest = settings.out_dir / f"carousel_{iter_idx}_{idx:02d}.jpg"
                    async with sem:
                        p = await client.download(item_url, dest, image=True)
                    return MediaItem(
                        kind=MediaKind.PHOTO,
                        path=p,
                        source_url=item_url,
                        mime="image/jpeg",
                        size=p.stat().st_size,
                    )

                for i in range(iters):
                    sem = asyncio.Semaphore(4)
                    urls = [
                        f"http://127.0.0.1:{port}/item_{j}.jpg?iter={i}"
                        for j in range(carousel_count)
                    ]

                    t0 = time.perf_counter()
                    items = list(
                        await asyncio.gather(
                            *(_dl_item(i, j, u, sem) for j, u in enumerate(urls))
                        )
                    )
                    carousel_dl_ms.append((time.perf_counter() - t0) * 1000.0)

                    carousel_url = f"https://instagram.com/p/bench_{i}/"
                    res = MediaResult(
                        platform=Platform.INSTAGRAM,
                        via="bench",
                        source_url=carousel_url,
                        items=items,
                    )
                    key = cache.make_key(MediaRequest(url=carousel_url), "anon")

                    t1 = time.perf_counter()
                    cache.put(key, res)
                    carousel_put_ms.append((time.perf_counter() - t1) * 1000.0)

                    t2 = time.perf_counter()
                    cached = cache.get(key)
                    carousel_get_ms.append((time.perf_counter() - t2) * 1000.0)

                    assert cached is not None
                    assert len(cached.items) == carousel_count
                    assert sum(it.size for it in cached.items) == carousel_total_size

                def _pack_dl_cache(
                    size_bytes: int,
                    dl_ms: list[float],
                    put_ms: list[float],
                    get_ms: list[float],
                ) -> dict[str, Any]:
                    dl = _summarize_ms(dl_ms, payload_bytes=size_bytes)
                    put = _summarize_ms(put_ms, payload_bytes=size_bytes)
                    get = _summarize_ms(get_ms, payload_bytes=size_bytes)
                    return {
                        "payload_bytes": size_bytes,
                        "iterations": len(dl_ms),
                        "download_median_ms": dl["median_ms"],
                        "download_p95_ms": dl["p95_ms"],
                        "download_mb_per_sec": dl["mb_per_sec"],
                        "cache_put_median_ms": put["median_ms"],
                        "cache_put_p95_ms": put["p95_ms"],
                        "cache_put_mb_per_sec": put["mb_per_sec"],
                        "cache_get_median_ms": get["median_ms"],
                        "cache_get_p95_ms": get["p95_ms"],
                        "cache_get_mb_per_sec": get["mb_per_sec"],
                    }

                return {
                    "single_16mib": _pack_dl_cache(
                        single_size, single_dl_ms, single_put_ms, single_get_ms
                    ),
                    "carousel_8x1mib": _pack_dl_cache(
                        carousel_total_size,
                        carousel_dl_ms,
                        carousel_put_ms,
                        carousel_get_ms,
                    ),
                }
            finally:
                await close_shared_clients()
                server.close()
                await server.wait_closed()
                await shutdown()

        return asyncio.run(_runner())


# ---------------------------------------------------------------------------
# Workload 4: bench_bot_queue
# ---------------------------------------------------------------------------


def bench_bot_queue(
    iterations: int | None = None,
    *,
    fetch_sleep: float | None = None,
    send_sleep: float | None = None,
    smoke: bool = False,
    tmp_dir: Path | None = None,
) -> dict[str, Any]:
    iters = iterations if iterations is not None else (1 if smoke else 3)
    f_sleep = fetch_sleep if fetch_sleep is not None else (0.001 if smoke else 0.025)
    s_sleep = send_sleep if send_sleep is not None else (0.001 if smoke else 0.060)

    logger.remove()

    with tempfile.TemporaryDirectory(
        prefix="sosmed-bench-queue-",
        dir=str(tmp_dir) if tmp_dir is not None else None,
    ) as raw_tmp:
        config = BotConfig(
            token="123:bench",
            admin_ids=frozenset(),
            env_allowed_chat_ids=frozenset(),
            config_home=Path(raw_tmp),
        )

        async def _run_single_chat() -> tuple[float, int, int, int]:
            fetched = 0
            sent = 0
            bot = _FakeBot()

            async def fake_fetch(req: MediaRequest) -> MediaResult:
                nonlocal fetched
                await asyncio.sleep(f_sleep)
                fetched += 1
                return MediaResult(
                    platform=Platform.X, via="bench", source_url=req.url
                )

            async def fake_send(*_args: Any, **_kwargs: Any) -> tuple[int, int]:
                nonlocal sent
                await asyncio.sleep(s_sleep)
                sent += 1
                return (1, 0)

            queue = DownloadQueueManager(config, fetcher=fake_fetch, sender=fake_send)
            links = [f"https://x.com/user/status/{1000 + idx}" for idx in range(8)]
            t0 = time.perf_counter()
            enq = await queue.enqueue(bot, -100, links)
            await queue.wait_chat(-100)
            wall_ms = (time.perf_counter() - t0) * 1000.0
            await queue.close()

            assert enq.added == 8
            assert enq.dropped == 0
            assert fetched == 8
            assert sent == 8
            return wall_ms, bot.sends, bot.edits, bot.deletes

        async def _run_concurrent_4x4() -> tuple[float, int, int, int]:
            fetched = 0
            sent = 0
            bot = _FakeBot()

            async def fake_fetch(req: MediaRequest) -> MediaResult:
                nonlocal fetched
                await asyncio.sleep(f_sleep)
                fetched += 1
                return MediaResult(
                    platform=Platform.X, via="bench", source_url=req.url
                )

            async def fake_send(*_args: Any, **_kwargs: Any) -> tuple[int, int]:
                nonlocal sent
                await asyncio.sleep(s_sleep)
                sent += 1
                return (1, 0)

            queue = DownloadQueueManager(config, fetcher=fake_fetch, sender=fake_send)
            chats = [-200 - c for c in range(4)]
            per_chat_links = {
                cid: [f"https://x.com/user/status/{abs(cid)}_{j}" for j in range(4)]
                for cid in chats
            }
            t0 = time.perf_counter()
            enq_results = await asyncio.gather(
                *(queue.enqueue(bot, cid, per_chat_links[cid]) for cid in chats)
            )
            await asyncio.gather(*(queue.wait_chat(cid) for cid in chats))
            wall_ms = (time.perf_counter() - t0) * 1000.0
            await queue.close()

            assert sum(r.added for r in enq_results) == 16
            assert sum(r.dropped for r in enq_results) == 0
            assert fetched == 16
            assert sent == 16
            return wall_ms, bot.sends, bot.edits, bot.deletes

        async def _runner() -> dict[str, Any]:
            single_ms: list[float] = []
            single_bot = (0, 0, 0)
            for _ in range(iters):
                w, s, e, d = await _run_single_chat()
                single_ms.append(w)
                single_bot = (s, e, d)

            conc_ms: list[float] = []
            conc_bot = (0, 0, 0)
            for _ in range(iters):
                w, s, e, d = await _run_concurrent_4x4()
                conc_ms.append(w)
                conc_bot = (s, e, d)

            s_stats = _summarize_ms(single_ms)
            c_stats = _summarize_ms(conc_ms)
            return {
                "loop_runner": "uvloop",
                "fetch_sleep_ms": round(f_sleep * 1000.0, 2),
                "send_sleep_ms": round(s_sleep * 1000.0, 2),
                "single_chat_8_links": {
                    "links": 8,
                    "iterations": s_stats["iterations"],
                    "wall_median_ms": s_stats["median_ms"],
                    "wall_p95_ms": s_stats["p95_ms"],
                    "links_per_sec": round(
                        8.0 / (s_stats["median_ms"] / 1000.0), 2
                    ),
                    "bot_sends": single_bot[0],
                    "bot_edits": single_bot[1],
                    "bot_deletes": single_bot[2],
                },
                "concurrent_4x4_chats": {
                    "links": 16,
                    "chats": 4,
                    "iterations": c_stats["iterations"],
                    "wall_median_ms": c_stats["median_ms"],
                    "wall_p95_ms": c_stats["p95_ms"],
                    "links_per_sec": round(
                        16.0 / (c_stats["median_ms"] / 1000.0), 2
                    ),
                    "bot_sends": conc_bot[0],
                    "bot_edits": conc_bot[1],
                    "bot_deletes": conc_bot[2],
                },
            }

        return uvloop.run(_runner())


# ---------------------------------------------------------------------------
# Workload 5: bench_formatting
# ---------------------------------------------------------------------------


def bench_formatting(
    iterations: int | None = None,
    *,
    smoke: bool = False,
) -> dict[str, Any]:
    iters = iterations if iterations is not None else (10 if smoke else 500)

    para = (
        "Release notes 🚀🔥✨ with **bold emphasis**, `inline_code_snippet`, "
        "[valid docs](https://example.com/docs/v2?item=42), "
        "[local link](http://127.0.0.1:8080/internal), and "
        "[unsafe](javascript:alert(1)) plus emojis 🎉🚀✨ for UTF-16 length checks. "
    )
    long_body = para * 24  # > 4,100 chars
    long_caption = f"Benchmark Post Title 🚀🔥\n\n{long_body}"
    long_result = MediaResult(
        platform=Platform.REDDIT,
        via="reddit-json",
        source_url="https://www.reddit.com/r/python/comments/1abc23/benchmark_post/",
        caption=long_caption,
    )

    statuses: tuple[str, ...] = ("ok", "empty", "skipped", "error")
    outcomes = [
        JobOutcome(
            url=f"https://www.instagram.com/reel/bench_{i}/",
            status=statuses[i % len(statuses)],  # type: ignore[arg-type]
            sent=1 if i % 4 == 0 else 0,
            skipped=1 if i % 4 == 2 else 0,
            detail="sample detail" if i % 4 == 3 else None,
        )
        for i in range(10)
    ]
    sample_hosts = (
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://www.tiktok.com/@creator/video/7345678901234567890",
        "https://www.facebook.com/reel/123456789/",
        "https://x.com/user/status/1234567890123456789",
        "https://www.reddit.com/r/python/comments/1abc23/post/",
    )
    pending_urls = [f"{sample_hosts[i % len(sample_hosts)]}?i={i}" for i in range(9)]
    current_url = "https://www.tiktok.com/@creator/video/7345678901234567890"

    # Sanity assertions once before timing
    cap_sample = caption_kwargs(long_result)
    assert cap_sample.get("caption") and cap_sample.get("caption_entities")
    txt_sample = text_message_kwargs(long_result)
    assert txt_sample.get("text") and txt_sample.get("entities")
    q_sample = build_queue_status_message(
        current_url=current_url,
        bar="████░░░░░░",
        progress_label="42%",
        done_count=10,
        total_count=20,
        pending_urls=pending_urls,
        outcomes=outcomes,
    ).as_kwargs()
    assert q_sample.get("text") and q_sample.get("entities")

    return {
        "caption_chars": len(long_caption),
        "queue_history_items": len(outcomes) + len(pending_urls),
        "caption_kwargs": _summarize_ms(
            _time_sync(lambda: caption_kwargs(long_result), iters),
            include_ops=True,
        ),
        "text_message_kwargs": _summarize_ms(
            _time_sync(lambda: text_message_kwargs(long_result), iters),
            include_ops=True,
        ),
        "build_queue_status_message": _summarize_ms(
            _time_sync(
                lambda: build_queue_status_message(
                    current_url=current_url,
                    bar="████░░░░░░",
                    progress_label="42%",
                    done_count=10,
                    total_count=20,
                    pending_urls=pending_urls,
                    outcomes=outcomes,
                ).as_kwargs(),
                iters,
            ),
            include_ops=True,
        ),
    }


# ---------------------------------------------------------------------------
# Runner, Metadata & CLI
# ---------------------------------------------------------------------------


def _git_metadata() -> tuple[str, bool]:
    try:
        commit = (
            subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=str(REPO_ROOT), text=True
            ).strip()
        )
        dirty_out = subprocess.check_output(
            ["git", "status", "--porcelain"], cwd=str(REPO_ROOT), text=True
        ).strip()
        return commit, bool(dirty_out)
    except (subprocess.SubprocessError, OSError):
        return "unknown", False


def run_suite(
    *,
    smoke: bool = False,
    only: Sequence[str] | None = None,
    tmp_dir: Path | None = None,
) -> dict[str, Any]:
    selected = list(only) if only else list(WORKLOAD_NAMES)
    unknown = [name for name in selected if name not in WORKLOAD_NAMES]
    if unknown:
        raise ValueError(f"unknown workload(s): {', '.join(unknown)}")

    commit, dirty = _git_metadata()
    workloads: dict[str, Any] = {}

    runners: dict[str, Callable[[], dict[str, Any]]] = {
        "bench_startup": lambda: bench_startup(smoke=smoke, tmp_dir=tmp_dir),
        "bench_parsers": lambda: bench_parsers(smoke=smoke, tmp_dir=tmp_dir),
        "bench_download_cache": lambda: bench_download_cache(
            smoke=smoke, tmp_dir=tmp_dir
        ),
        "bench_bot_queue": lambda: bench_bot_queue(smoke=smoke, tmp_dir=tmp_dir),
        "bench_formatting": lambda: bench_formatting(smoke=smoke),
    }
    for name in selected:
        workloads[name] = runners[name]()

    return {
        "metadata": {
            "git_commit": commit,
            "git_dirty": dirty,
            "python_version": platform.python_version(),
            "platform": platform.platform(),
            "timestamp_utc": datetime.now(UTC).isoformat(),
            "mode": "smoke" if smoke else "full",
            "uvloop_version": getattr(uvloop, "__version__", "unknown"),
        },
        "workloads": workloads,
    }


def _print_summary(report: dict[str, Any]) -> None:
    meta = report["metadata"]
    workloads = report["workloads"]
    print(
        f"sosmed offline benchmark ({meta['mode']}) | "
        f"commit={meta['git_commit'][:7]} | python={meta['python_version']}"
    )
    print("-" * 76)
    if "bench_startup" in workloads:
        s = workloads["bench_startup"]
        print(
            "[startup] "
            f"import sosmed={s['import_sosmed']['median_ms']:.1f}ms | "
            f"media={s['import_sosmed_media']['median_ms']:.1f}ms | "
            f"cfg_empty={s['configure_empty_cookies']['median_ms']:.1f}ms | "
            f"cfg_6={s['configure_6_cookie_files']['median_ms']:.1f}ms "
            f"(+{s['cookie_preload_overhead_ms']:.1f}ms) | "
            f"cli_help={s['cli_help']['median_ms']:.1f}ms"
        )
    if "bench_parsers" in workloads:
        p = workloads["bench_parsers"]
        for label, group in (("extractor", p["extractors"]), ("resolver", p["resolvers"])):
            for k, v in group.items():
                print(
                    f"[parsers:{label}] {k:<38} "
                    f"med={v['median_ms']:>6.2f}ms  p95={v['p95_ms']:>6.2f}ms  "
                    f"{v['ops_per_sec']:>7.1f} ops/s  {v['mb_per_sec']:>7.1f} MB/s"
                )
    if "bench_download_cache" in workloads:
        dc = workloads["bench_download_cache"]
        for k, v in dc.items():
            print(
                f"[dl_cache] {k:<16} "
                f"dl={v['download_median_ms']:>6.2f}ms ({v['download_mb_per_sec']:>6.1f} MB/s) | "
                f"put={v['cache_put_median_ms']:>5.2f}ms | "
                f"get={v['cache_get_median_ms']:>5.2f}ms"
            )
    if "bench_bot_queue" in workloads:
        bq = workloads["bench_bot_queue"]
        for k in ("single_chat_8_links", "concurrent_4x4_chats"):
            v = bq[k]
            print(
                f"[bot_queue] {k:<21} "
                f"wall={v['wall_median_ms']:>6.1f}ms  p95={v['wall_p95_ms']:>6.1f}ms  "
                f"{v['links_per_sec']:>5.2f} links/s"
            )
    if "bench_formatting" in workloads:
        bf = workloads["bench_formatting"]
        for k in (
            "caption_kwargs",
            "text_message_kwargs",
            "build_queue_status_message",
        ):
            v = bf[k]
            print(
                f"[formatting] {k:<27} "
                f"med={v['median_ms']:>6.3f}ms  p95={v['p95_ms']:>6.3f}ms  "
                f"{v['ops_per_sec']:>8.1f} ops/s"
            )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline sosmed benchmark suite")
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Write machine-readable JSON results to this path.",
    )
    parser.add_argument(
        "--smoke",
        action="store_true",
        help="Run fast deterministic smoke iterations.",
    )
    parser.add_argument(
        "--only",
        type=str,
        default=None,
        help=f"Comma-separated subset of workloads ({', '.join(WORKLOAD_NAMES)}).",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    only_list = (
        [item.strip() for item in args.only.split(",") if item.strip()]
        if args.only
        else None
    )
    report = run_suite(smoke=args.smoke, only=only_list)
    _print_summary(report)

    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2) + "\n")
        print(f"wrote benchmark report to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
