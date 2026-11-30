"""Offline smoke tests for benchmarks/bench_sosmed.py."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

BENCH_PATH = Path(__file__).resolve().parents[1] / "benchmarks" / "bench_sosmed.py"


def _load_bench_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("bench_sosmed", BENCH_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["bench_sosmed"] = module
    spec.loader.exec_module(module)
    return module


def test_bench_startup_smoke(tmp_path: Path) -> None:
    bench = _load_bench_module()
    result = bench.bench_startup(iterations=1, smoke=True, tmp_dir=tmp_path)
    expected = (
        "import_sosmed",
        "import_sosmed_media",
        "configure_empty_cookies",
        "configure_6_cookie_files",
        "cli_help",
    )
    for key in expected:
        assert key in result
        assert result[key]["median_ms"] > 0
        assert result[key]["p95_ms"] > 0
    assert isinstance(result["cookie_preload_overhead_ms"], float)


def test_bench_parsers_smoke(tmp_path: Path) -> None:
    bench = _load_bench_module()
    result = bench.bench_parsers(iterations=1, smoke=True, tmp_dir=tmp_path)

    extractors = result["extractors"]
    for name in (
        "iter_json_scripts_fb",
        "find_blocks_fb",
        "embedded_query_data_ig",
        "balanced_object_tiktok_sigi",
        "balanced_object_yt_trailing_semicolon",
    ):
        assert extractors[name]["ops_per_sec"] > 0
        assert extractors[name]["mb_per_sec"] > 0
        assert extractors[name]["payload_bytes"] > 1_000_000

    resolvers = result["resolvers"]
    for name in (
        "resolver_facebook",
        "resolver_instagram",
        "resolver_tiktok",
        "resolver_youtube",
    ):
        assert resolvers[name]["ops_per_sec"] > 0
        assert resolvers[name]["mb_per_sec"] > 0


def test_bench_download_cache_smoke(tmp_path: Path) -> None:
    bench = _load_bench_module()
    result = bench.bench_download_cache(iterations=1, smoke=True, tmp_dir=tmp_path)
    assert result["single_16mib"]["payload_bytes"] == 16 * 1024 * 1024
    assert result["carousel_8x1mib"]["payload_bytes"] == 8 * 1024 * 1024
    for scenario in ("single_16mib", "carousel_8x1mib"):
        entry = result[scenario]
        assert entry["download_mb_per_sec"] > 0
        assert entry["cache_put_mb_per_sec"] > 0
        assert entry["cache_get_mb_per_sec"] > 0


def test_bench_bot_queue_smoke(tmp_path: Path) -> None:
    bench = _load_bench_module()
    result = bench.bench_bot_queue(
        iterations=1,
        fetch_sleep=0.001,
        send_sleep=0.001,
        smoke=True,
        tmp_dir=tmp_path,
    )
    single = result["single_chat_8_links"]
    assert single["links"] == 8
    assert single["wall_median_ms"] > 0
    assert single["links_per_sec"] > 0

    conc = result["concurrent_4x4_chats"]
    assert conc["links"] == 16
    assert conc["chats"] == 4
    assert conc["wall_median_ms"] > 0
    assert conc["links_per_sec"] > 0


def test_bench_formatting_smoke() -> None:
    bench = _load_bench_module()
    result = bench.bench_formatting(iterations=5, smoke=True)
    assert result["caption_chars"] > 4100
    assert result["queue_history_items"] == 19
    for key in (
        "caption_kwargs",
        "text_message_kwargs",
        "build_queue_status_message",
    ):
        assert result[key]["ops_per_sec"] > 0
        assert result[key]["median_ms"] > 0


def test_benchmark_cli_smoke_writes_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench = _load_bench_module()
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg_cache"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_config"))

    out_json = tmp_path / "bench_smoke.json"
    rc = bench.main(["--smoke", "--output", str(out_json)])
    assert rc == 0
    assert out_json.is_file()

    payload = json.loads(out_json.read_text())
    meta = payload["metadata"]
    for key in (
        "git_commit",
        "git_dirty",
        "python_version",
        "platform",
        "timestamp_utc",
        "mode",
        "uvloop_version",
    ):
        assert key in meta
    assert meta["mode"] == "smoke"

    workloads = payload["workloads"]
    assert set(workloads.keys()) == {
        "bench_startup",
        "bench_parsers",
        "bench_download_cache",
        "bench_bot_queue",
        "bench_formatting",
    }
