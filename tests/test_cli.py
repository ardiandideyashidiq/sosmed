"""CLI tests — rich rendering and option wiring, no network."""

from __future__ import annotations

from pathlib import Path

from click.testing import CliRunner

from sosmed import cli
from sosmed.media import (
    MediaError,
    MediaItem,
    MediaKind,
    MediaRequest,
    MediaResult,
    Platform,
)


def _result(tmp_path: Path, dry_run: bool) -> MediaResult:
    item_path = tmp_path / "video.mp4"
    return MediaResult(
        platform=Platform.YOUTUBE,
        via="innertube-android",
        urls=["https://cdn.example/video.mp4"],
        items=[] if dry_run else [
            MediaItem(
                kind=MediaKind.VIDEO,
                path=item_path,
                source_url="https://cdn.example/video.mp4",
                mime="video/mp4",
                size=1024,
            )
        ],
        warnings=["a warning"] if dry_run else [],
    )


def test_cli_dry_run_shows_urls_and_platform(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(cli, "configure", lambda settings: None)
    monkeypatch.setattr(cli, "fetch_media", lambda request: _result(tmp_path, dry_run=True))

    output = CliRunner().invoke(cli.main, ["https://youtu.be/abc", "--list"])

    assert output.exit_code == 0, output.output
    assert "youtube" in output.output
    assert "https://cdn.example/video.mp4" in output.output
    assert "a warning" in output.output


def test_cli_download_shows_file_table(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(cli, "configure", lambda settings: None)
    monkeypatch.setattr(cli, "fetch_media", lambda request: _result(tmp_path, dry_run=False))

    output = CliRunner().invoke(cli.main, ["https://youtu.be/abc"])

    assert output.exit_code == 0, output.output
    assert "Downloaded media" in output.output
    assert "video.mp4" in output.output
    assert "1.0 KB" in output.output or "1.0 kB" in output.output


def test_cli_options_are_forwarded_to_request(monkeypatch, tmp_path: Path) -> None:
    seen: dict[str, object] = {}
    monkeypatch.setattr(cli, "configure", lambda settings: seen.update(settings=settings))

    def fake_fetch(request: MediaRequest) -> MediaResult:
        seen.update(request=request)
        return _result(tmp_path, dry_run=False)

    monkeypatch.setattr(cli, "fetch_media", fake_fetch)

    output = CliRunner().invoke(
        cli.main,
        ["https://youtu.be/abc", "-o", str(tmp_path), "--third-party", "--quiet"],
    )

    assert output.exit_code == 0, output.output
    request = seen["request"]
    assert isinstance(request, MediaRequest)
    assert request.out_dir == tmp_path
    assert request.allow_third_party is True
    assert seen["settings"].verbose is False  # type: ignore[attr-defined]


def test_cli_reports_failures_with_exit_code_one(monkeypatch) -> None:
    monkeypatch.setattr(cli, "configure", lambda settings: None)

    def fail(request: MediaRequest) -> MediaResult:
        raise MediaError("boom")

    monkeypatch.setattr(cli, "fetch_media", fail)

    output = CliRunner().invoke(cli.main, ["https://youtu.be/abc"])

    assert output.exit_code == 1
    assert "download failed" in output.output
    assert "boom" in output.output
