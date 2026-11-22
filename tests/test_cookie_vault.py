"""Tests for password-protected cookie vault (Scrypt + Fernet)."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from sosmed import cli
from sosmed.media.auth import CookieProvider, clear_memory_cookies
from sosmed.media.config import Settings
from sosmed.media.cookie_vault import (
    lock_cookies,
    unlock_cookies,
    unlock_cookies_to_memory,
)
from sosmed.media.models import Platform


def test_lock_and_unlock_cookies_roundtrip(tmp_path: Path) -> None:
    src_dir = tmp_path / "cookies_src"
    src_dir.mkdir()
    (src_dir / "tiktok.txt").write_text("# Netscape HTTP Cookie File\n.tiktok.com\tTRUE\t/\tTRUE\t0\ta\tb\n")
    (src_dir / "facebook.txt").write_text("fb-cookie")
    vault = tmp_path / "cookies.enc"

    locked = lock_cookies(src_dir, vault, "strong-pass")
    assert locked == 2
    assert vault.is_file()
    raw = vault.read_bytes()
    assert b"fb-cookie" not in raw
    assert b"tiktok.com" not in raw

    dst_dir = tmp_path / "cookies_dst"
    unlocked = unlock_cookies(vault, dst_dir, "strong-pass")
    assert unlocked == 2
    assert (dst_dir / "facebook.txt").read_text() == "fb-cookie"
    assert "tiktok.com" in (dst_dir / "tiktok.txt").read_text()


def test_unlock_cookies_rejects_wrong_password(tmp_path: Path) -> None:
    src_dir = tmp_path / "cookies_src"
    src_dir.mkdir()
    (src_dir / "x.txt").write_text("secret")
    vault = tmp_path / "cookies.enc"
    lock_cookies(src_dir, vault, "right-pass")

    with pytest.raises(ValueError, match="wrong password"):
        unlock_cookies(vault, tmp_path / "out", "wrong-pass")


def test_cli_lock_and_unlock_cookies(monkeypatch, tmp_path: Path) -> None:
    cookie_dir = tmp_path / "cookies"
    cookie_dir.mkdir()
    (cookie_dir / "reddit.txt").write_text("reddit-token")
    vault = tmp_path / "cookies.enc"
    monkeypatch.setenv("SOSMED_COOKIE_DIR", str(cookie_dir))

    lock_res = CliRunner().invoke(
        cli.main,
        ["--lock-cookies", "--vault", str(vault)],
        input="pw123\npw123\n",
    )
    assert lock_res.exit_code == 0, lock_res.output
    assert "Encrypted 1 cookie file(s)" in lock_res.output

    (cookie_dir / "reddit.txt").unlink()
    unlock_res = CliRunner().invoke(
        cli.main,
        ["--unlock-cookies", "--vault", str(vault)],
        input="pw123\n",
    )
    assert unlock_res.exit_code == 0, unlock_res.output
    assert (cookie_dir / "reddit.txt").read_text() == "reddit-token"


def test_unlock_cookies_to_memory_never_writes_disk(tmp_path: Path) -> None:
    clear_memory_cookies()
    src_dir = tmp_path / "cookies_src"
    src_dir.mkdir()
    (src_dir / "tiktok.txt").write_text(
        "# Netscape HTTP Cookie File\n.tiktok.com\tTRUE\t/\tTRUE\t0\ttt_csrf_token\tsecret123\n"
    )
    vault = tmp_path / "cookies.enc"
    lock_cookies(src_dir, vault, "mem-pass")

    files = unlock_cookies_to_memory(vault, "mem-pass")
    assert "tiktok.txt" in files

    empty_disk_dir = tmp_path / "empty_cookies"
    provider = CookieProvider(Settings(cookie_dir=empty_disk_dir, verbose=False))
    loaded = provider.load_vault_in_memory(vault, "mem-pass")
    assert loaded == 1
    assert not empty_disk_dir.exists()

    jar, fp = provider.load_with_fingerprint(Platform.TIKTOK)
    assert jar is not None
    assert fp != "anon"
    assert any(c.name == "tt_csrf_token" and c.value == "secret123" for c in jar)
    clear_memory_cookies()
