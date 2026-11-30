"""Loguru-based observability. Verbose by default, structured, secret-safe."""

from __future__ import annotations

import logging
from contextvars import ContextVar
from typing import Any

from loguru import logger
from rich.console import Console
from rich.logging import RichHandler

from .config import Settings

_request_id: ContextVar[str] = ContextVar("sosmed_request_id", default="-")


def set_request_id(value: str) -> Any:
    """Set the request id for the current context; returns a reset token."""
    return _request_id.set(value)


def reset_request_id(token: Any) -> None:
    _request_id.reset(token)


def _patcher(record: dict[str, Any]) -> None:
    extra = record.setdefault("extra", {})
    extra.setdefault("request_id", _request_id.get())
    extra.setdefault("platform", "-")
    extra.setdefault("resolver", "-")


class InterceptHandler(logging.Handler):
    """Route standard-library logging (aiogram, curl_cffi, ...) into Loguru."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            level = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno
        logger.opt(depth=2, exception=record.exc_info).log(level, record.getMessage())


def setup_logging(settings: Settings | None = None) -> None:
    settings = settings or Settings()
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    level = "DEBUG" if settings.verbose else "INFO"

    logger.configure(
        handlers=[
            {
                "sink": RichHandler(
                    console=Console(stderr=True),
                    show_time=True,
                    show_path=False,
                    markup=False,  # URLs may contain '[' which is Rich markup
                    rich_tracebacks=False,
                ),
                "level": level,
                "format": (
                    "{extra[platform]} {extra[resolver]} "
                    "{extra[request_id]} {message}"
                ),
                "backtrace": False,
                "diagnose": False,  # never print local variables: cookies/tokens live there
            },
            {
                "sink": str(settings.log_dir / "sosmed_{time}.log"),
                "level": level,
                "rotation": "50 MB",
                "retention": "10 days",
                "compression": "zip",
                "serialize": True,
                "enqueue": True,
                "backtrace": True,
                "diagnose": False,
            },
        ],
        extra={"platform": "-", "resolver": "-", "request_id": "-"},
        patcher=_patcher,
    )
    stdlib_level = logging.DEBUG if settings.verbose else logging.INFO
    logging.basicConfig(handlers=[InterceptHandler()], level=stdlib_level, force=True)
    for noisy in ("httpcore", "hpack", "httpx", "aiogram.event"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logger.debug("logging configured", level=level, log_dir=str(settings.log_dir))


def get_logger(platform: str = "-", resolver: str = "-"):
    """A logger bound with the current request context."""
    return logger.bind(
        platform=platform,
        resolver=resolver,
        request_id=_request_id.get(),
    )


async def shutdown() -> None:
    """Flush enqueued/async log records before the bot exits."""
    await logger.complete()
