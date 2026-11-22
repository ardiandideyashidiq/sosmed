"""Load a local .env file at application entry points (not inside the library)."""

from __future__ import annotations

from pathlib import Path

from dotenv import load_dotenv


def load_env() -> None:
    """Load .env from the current working directory if it exists.

    Real environment variables always win (override=False), so deployment
    secrets injected by the platform are not replaced by a stale local file.
    """
    candidate = Path.cwd() / ".env"
    load_dotenv(candidate if candidate.is_file() else None)
