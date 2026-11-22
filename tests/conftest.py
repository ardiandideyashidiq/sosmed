"""Deterministic protocol fakes — no network, no shared mutable state."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from sosmed.media.auth import CookieProvider
from sosmed.media.config import Settings
from sosmed.media.logging import get_logger
from sosmed.media.models import MediaRequest, Platform
from sosmed.media.resolvers.base import ResolveContext


@dataclass
class FakeResponse:
    text: str = ""
    url: str = ""
    status_code: int = 200
    content: bytes = b""
    headers: dict[str, str] | None = None

    def __post_init__(self) -> None:
        if not self.content:
            self.content = self.text.encode()
        if self.headers is None:
            self.headers = {}


class FakeClient:
    """Implements the exact slice of Client that resolvers consume."""

    def __init__(
        self,
        *,
        get: dict[str, FakeResponse] | None = None,
        post: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        bearer: str | None = None,
    ) -> None:
        self.get_map = get or {}
        self.post_map = post or {}
        self.json_map = json or {}
        self.bearer = bearer
        self.cookies = None
        self.downloads: list[str] = []

    async def get(self, url: str, **kwargs: Any) -> FakeResponse:
        for key, response in self.get_map.items():
            if key in url:
                return response
        raise AssertionError(f"unexpected GET: {url}")

    async def post_json(self, url: str, payload: dict[str, Any], **kwargs: Any) -> Any:
        for key, value in self.post_map.items():
            if key in url:
                return value
        raise AssertionError(f"unexpected POST: {url}")

    async def json(self, url: str, **kwargs: Any) -> Any:
        for key, value in self.json_map.items():
            if key in url:
                return value
        raise AssertionError(f"unexpected JSON GET: {url}")

    async def download(self, url: str, destination: Path, **kwargs: Any) -> Path:
        self.downloads.append(url)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"media")
        return destination


def sjs_block(obj: dict) -> str:
    payload = {
        "ScheduledServerJS": True,
        "require": [[[{"__bbox": {"result": {"data": obj}}}]]],
        "s": 1,
    }
    return f'<script data-sjs>{json.dumps(payload)}</script>'


def json_script(data: dict) -> str:
    return f'<script type="application/json">{json.dumps(data)}</script>'


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        out_dir=tmp_path / "out", cache_dir=tmp_path / "cache", verbose=False
    )


@pytest.fixture
def provider(settings: Settings) -> CookieProvider:
    return CookieProvider(settings)


def make_ctx(
    settings: Settings,
    provider: CookieProvider,
    platform: Platform,
    url: str,
    client: FakeClient,
    **request_kwargs: Any,
) -> ResolveContext:
    if not isinstance(platform, Platform):
        platform = Platform(platform)
    return ResolveContext(
        request=MediaRequest(url=url, **request_kwargs),
        settings=settings,
        client=client,  # type: ignore[arg-type]
        cookies=provider,
        platform=platform,
        log=get_logger(platform.value, "test"),
    )
