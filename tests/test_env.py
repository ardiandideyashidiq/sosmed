"""Env loader prefers real environment variables over .env values."""

from __future__ import annotations

import os
from pathlib import Path

from sosmed.env import load_env


def test_load_env_reads_dotenv_from_cwd(monkeypatch, tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("SOSMED_TEST_FLAG=from-dotenv\n")
    monkeypatch.chdir(tmp_path)
    os.environ.pop("SOSMED_TEST_FLAG", None)
    try:
        load_env()
        assert os.environ["SOSMED_TEST_FLAG"] == "from-dotenv"
    finally:
        os.environ.pop("SOSMED_TEST_FLAG", None)


def test_real_env_wins(monkeypatch, tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("SOSMED_TEST_FLAG=from-dotenv\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SOSMED_TEST_FLAG", "from-shell")
    load_env()
    assert os.environ["SOSMED_TEST_FLAG"] == "from-shell"
