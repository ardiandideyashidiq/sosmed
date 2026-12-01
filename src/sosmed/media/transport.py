"""Dual-engine async HTTP transport: httpx[http2] for API/CDN + curl_cffi.AsyncSession for TLS-impersonated SSR."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Callable
from http.cookiejar import MozillaCookieJar
from pathlib import Path
from typing import Any, Self
from urllib.parse import urljoin, urlparse
from weakref import WeakKeyDictionary

import httpx
import orjson
from curl_cffi import CurlOpt, CurlShare
from curl_cffi.requests import AsyncSession

from .config import Settings
from .errors import FetchError
from .logging import get_logger
from .ws_proxy import WsProxyBridge, is_ws_proxy_url

_JSON_DECODER = json.JSONDecoder()
_DOWNLOAD_CHUNK_SIZE = 262144  # 256 KiB
_DOWNLOAD_BUFFER_SIZE = 1024 * 1024  # 1 MiB
_DOWNLOAD_MAX_ATTEMPTS = 4
_RETRYABLE_HTTPX_ERRORS = (
    httpx.RemoteProtocolError,
    httpx.ReadTimeout,
    httpx.ConnectTimeout,
    httpx.ConnectError,
    httpx.ReadError,
)

_SHARED_CURL = CurlShare()  # shares DNS + TLS session caches safely
_HTTPX_POOLS: WeakKeyDictionary[asyncio.AbstractEventLoop, tuple[str | None, httpx.AsyncClient]] = (
    WeakKeyDictionary()
)
_CURL_POOLS: WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[tuple[str | None, int, str | None], AsyncSession]
] = WeakKeyDictionary()
_WS_BRIDGES: WeakKeyDictionary[asyncio.AbstractEventLoop, tuple[str, WsProxyBridge, str]] = (
    WeakKeyDictionary()
)

IMAGE_HEADERS = {
    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    "Sec-Fetch-Dest": "image",
    "Sec-Fetch-Mode": "no-cors",
}

CONTENT_EXT = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "video/mp4": ".mp4",
    "audio/mp4": ".m4a",
    "audio/webm": ".webm",
    "audio/ogg": ".opus",
    "audio/opus": ".opus",
    "audio/mpeg": ".mp3",
}


async def _ensure_proxy(settings: Settings) -> str | None:
    if not settings.proxy:
        return None
    if not is_ws_proxy_url(settings.proxy):
        return settings.proxy
    loop = asyncio.get_running_loop()
    existing = _WS_BRIDGES.get(loop)
    if existing is not None and existing[0] == settings.proxy and existing[1].local_url:
        return existing[2]
    if existing is not None:
        await existing[1].aclose()
    bridge = WsProxyBridge(settings.proxy)
    local_url = await bridge.start()
    _WS_BRIDGES[loop] = (settings.proxy, bridge, local_url)
    return local_url


def _resolve_proxy_sync(settings: Settings) -> str | None:
    if not settings.proxy:
        return None
    if is_ws_proxy_url(settings.proxy):
        existing = _WS_BRIDGES.get(asyncio.get_running_loop())
        return existing[2] if existing is not None else None
    return settings.proxy


def _get_httpx_client(settings: Settings) -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    proxy = _resolve_proxy_sync(settings)
    entry = _HTTPX_POOLS.get(loop)
    if entry is not None:
        cached_proxy, client = entry
        if not client.is_closed and cached_proxy == proxy:
            return client
    kwargs: dict[str, Any] = {
        "http2": True,
        "limits": httpx.Limits(
            max_connections=100,
            max_keepalive_connections=40,
            keepalive_expiry=60.0,
        ),
        "timeout": httpx.Timeout(
            connect=settings.connect_timeout,
            read=settings.resolve_timeout,
            write=settings.resolve_timeout,
            pool=1.0,
        ),
        "follow_redirects": True,
        "headers": {"Accept-Language": "en-US,en;q=0.9"},
    }
    if proxy is not None:
        kwargs["proxy"] = proxy
        kwargs["trust_env"] = False
    client = httpx.AsyncClient(**kwargs)
    _HTTPX_POOLS[loop] = (proxy, client)
    return client


def _get_curl_session(
    impersonate: str | None, timeout: int, proxy: str | None = None
) -> AsyncSession:
    loop = asyncio.get_running_loop()
    per_loop = _CURL_POOLS.setdefault(loop, {})
    key = (impersonate, timeout, proxy)
    session = per_loop.get(key)
    if session is None:
        kwargs: dict[str, Any] = {
            "timeout": timeout,
            "max_clients": 32,
            "headers": {"Accept-Language": "en-US,en;q=0.9"},
            "curl_share": _SHARED_CURL,
            "curl_options": {CurlOpt.IPRESOLVE: 1, CurlOpt.TCP_NODELAY: 1},
        }
        if impersonate:
            kwargs["impersonate"] = impersonate
        if proxy is not None:
            kwargs["proxies"] = {"http": proxy, "https": proxy}
        session = AsyncSession(**kwargs)
        per_loop[key] = session
    return session


async def close_shared_clients() -> None:
    """Close all pooled async clients on the active event loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    entry = _HTTPX_POOLS.pop(loop, None)
    if entry is not None and not entry[1].is_closed:
        await entry[1].aclose()
    curl_sessions = _CURL_POOLS.pop(loop, None) or {}
    for session in curl_sessions.values():
        try:
            await session.close()
        except Exception as exc:  # noqa: BLE001
            get_logger().debug("curl session close failed: {}", exc)
    ws_entry = _WS_BRIDGES.pop(loop, None)
    if ws_entry is not None:
        await ws_entry[1].aclose()


class Client:
    """Unified async HTTP client backed by httpx[http2] (API/CDN) and curl_cffi (TLS-impersonated SSR)."""

    def __init__(self, settings: Settings, cookies: MozillaCookieJar | None = None) -> None:
        self.settings = settings
        self.cookies = cookies
        self.bearer = next((c.value for c in cookies if c.name == "token_v2"), None) if cookies else None
        self._cookie_entries: tuple[tuple[str, str, str], ...] = (
            tuple(
                (c.domain.lstrip(".").lower(), c.name, c.value)
                for c in cookies
                if c.value is not None
            )
            if cookies
            else ()
        )
        self._cookie_host_cache: dict[str, dict[str, str] | None] = {}
        self.log = get_logger()

    async def __aenter__(self) -> Self:
        await _ensure_proxy(self.settings)
        return self

    @property
    def proxy_url(self) -> str | None:
        return _resolve_proxy_sync(self.settings)

    def _curl_session(self, timeout: int) -> AsyncSession:
        return _get_curl_session(
            self.settings.impersonate, timeout, _resolve_proxy_sync(self.settings)
        )

    async def __aexit__(self, *exc: object) -> None:
        return None

    def _headers(self, headers: dict[str, str] | None, url: str) -> dict[str, str]:
        merged = dict(headers or {})
        if self.bearer and "oauth.reddit.com" in url:
            merged.setdefault("Authorization", f"Bearer {self.bearer}")
        return merged

    def _httpx_cookies(self, url: str) -> dict[str, str] | None:
        if not self._cookie_entries:
            return None
        host = (urlparse(url).hostname or "").lower()
        if host in self._cookie_host_cache:
            return self._cookie_host_cache[host]
        matched = {
            name: value
            for domain, name, value in self._cookie_entries
            if host.endswith(domain)
        }
        result = matched or None
        self._cookie_host_cache[host] = result
        return result

    # --- Fast API / JSON / Redirect path (httpx HTTP/2) ---

    async def api_get(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        follow: bool = True,
    ) -> httpx.Response:
        client = _get_httpx_client(self.settings)
        started = time.monotonic()
        req_timeout = (
            httpx.Timeout(
                connect=self.settings.connect_timeout,
                read=timeout,
                write=timeout,
                pool=1.0,
            )
            if timeout is not None
            else None
        )
        try:
            response = await client.get(
                url,
                params=params,
                headers=self._headers(headers, url),
                cookies=self._httpx_cookies(url),
                follow_redirects=follow,
                timeout=req_timeout if req_timeout is not None else httpx.USE_CLIENT_DEFAULT,
            )
        except Exception as exc:
            self.log.error(
                "API GET failed url={} error={}: {!r}", url, type(exc).__name__, exc
            )
            raise FetchError(f"GET {url}: {exc!r}") from exc
        elapsed = (time.monotonic() - started) * 1000
        self.log.debug(
            "HTTPX GET {} -> {} ({} bytes, {:.0f}ms)",
            url,
            response.status_code,
            len(response.content),
            elapsed,
        )
        if response.status_code >= 400:
            raise FetchError(f"GET {url} -> HTTP {response.status_code}")
        return response

    async def api_json(self, url: str, **kwargs: Any) -> Any:
        response = await self.api_get(url, **kwargs)
        return orjson.loads(response.content)

    async def api_post_json(
        self,
        url: str,
        payload: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> Any:
        client = _get_httpx_client(self.settings)
        merged = {"Content-Type": "application/json", **(headers or {})}
        started = time.monotonic()
        try:
            response = await client.post(
                url,
                content=orjson.dumps(payload),
                headers=self._headers(merged, url),
                timeout=timeout or self.settings.resolve_timeout,
            )
        except Exception as exc:
            self.log.error("API POST failed url={} error={}: {!r}", url, type(exc).__name__, exc)
            raise FetchError(f"POST {url}: {exc}") from exc
        self.log.debug(
            "HTTPX POST {} -> {} ({:.0f}ms)",
            url,
            response.status_code,
            (time.monotonic() - started) * 1000,
        )
        if response.status_code >= 400:
            raise FetchError(f"POST {url} -> HTTP {response.status_code}")
        return orjson.loads(response.content)

    async def probe_redirect(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> str | None:
        """Resolve one redirect hop via httpx HEAD (falling back to stream GET) without body transfer."""
        client = _get_httpx_client(self.settings)
        merged = self._headers(headers, url)
        cookies = self._httpx_cookies(url)
        req_timeout = timeout or self.settings.resolve_timeout
        started = time.monotonic()
        try:
            resp = await client.head(
                url,
                headers=merged,
                cookies=cookies,
                follow_redirects=False,
                timeout=req_timeout,
            )
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location")
                self.log.debug(
                    "HEAD redirect {} -> {} ({:.0f}ms)",
                    url,
                    resp.status_code,
                    (time.monotonic() - started) * 1000,
                )
                return urljoin(str(resp.url), loc) if loc else None
            if resp.status_code in (405, 403, 429) or resp.status_code >= 400:
                # Some hosts refuse HEAD or anonymous probes; a streamed GET
                # with session cookies often still exposes the Location.
                async with client.stream(
                    "GET",
                    url,
                    headers=merged,
                    cookies=cookies,
                    follow_redirects=False,
                    timeout=req_timeout,
                ) as sresp:
                    loc = sresp.headers.get("location")
                    if loc:
                        return urljoin(str(sresp.url), loc)
                    if sresp.status_code >= 400:
                        return None
                    return str(sresp.url)
            return str(resp.url)
        except Exception as exc:  # noqa: BLE001
            self.log.debug(
                "probe_redirect failed url={} error={}: {!r}",
                url,
                type(exc).__name__,
                exc,
            )
            return None

    async def head(self, url: str, *, fast: bool = False, timeout: float = 2.5) -> int:
        if fast:
            client = _get_httpx_client(self.settings)
            resp = await client.head(url, follow_redirects=False, timeout=timeout)
            return resp.status_code
        session = self._curl_session(self.settings.timeout)
        resp = await session.head(url, timeout=timeout, allow_redirects=False)
        return resp.status_code

    # --- TLS-impersonated SSR path (curl_cffi AsyncSession) ---

    async def get(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        follow: bool = True,
        fast: bool = False,
        anon: bool = False,
    ) -> Any:
        if fast:
            return await self.api_get(
                url, params=params, headers=headers, timeout=timeout, follow=follow
            )
        session = self._curl_session(self.settings.timeout)
        started = time.monotonic()
        try:
            response = await session.get(
                url,
                params=params,
                headers=self._headers(headers, url),
                cookies=None if anon else self.cookies,
                timeout=timeout or self.settings.timeout,
                allow_redirects=follow,
            )
        except Exception as exc:
            self.log.error("GET failed url={} error={}: {!r}", url, type(exc).__name__, exc)
            raise FetchError(f"GET {url}: {exc}") from exc
        elapsed = (time.monotonic() - started) * 1000
        self.log.debug(
            "CURL GET {} -> {} ({} bytes, {:.0f}ms)",
            url,
            response.status_code,
            len(response.content),
            elapsed,
        )
        if response.status_code >= 400:
            raise FetchError(f"GET {url} -> HTTP {response.status_code}")
        return response

    async def stream_until(
        self,
        url: str,
        stop_check: Callable[[bytes | bytearray], bool],
        *,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        max_bytes: int = 4 * 1024 * 1024,
        anon: bool = False,
    ) -> tuple[bytes, str]:
        """Stream TLS-impersonated HTML and abort as soon as stop_check(buf) returns True."""
        session = self._curl_session(self.settings.timeout)
        started = time.monotonic()
        buf = bytearray()
        final_url = url
        try:
            async with session.stream(
                "GET",
                url,
                headers=self._headers(headers, url),
                cookies=None if anon else self.cookies,
                timeout=timeout or self.settings.timeout,
                allow_redirects=True,
            ) as response:
                final_url = str(response.url)
                if response.status_code >= 400:
                    raise FetchError(f"GET {url} -> HTTP {response.status_code}")
                async for chunk in response.aiter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    buf.extend(chunk)
                    if stop_check(buf) or len(buf) >= max_bytes:
                        break
        except FetchError:
            raise
        except Exception as exc:
            if not buf:
                self.log.error("STREAM failed url={} error={}: {!r}", url, type(exc).__name__, exc)
                raise FetchError(f"GET {url}: {exc}") from exc
        elapsed = (time.monotonic() - started) * 1000
        self.log.debug(
            "CURL STREAM {} -> {} bytes in {:.0f}ms",
            url,
            len(buf),
            elapsed,
        )
        return bytes(buf), final_url

    async def post_json(
        self,
        url: str,
        payload: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
        fast: bool = False,
    ) -> Any:
        return await self.api_post_json(url, payload, headers=headers)

    async def json(self, url: str, **kwargs: Any) -> Any:
        if kwargs.pop("fast", True):
            return await self.api_json(url, **kwargs)
        resp = await self.get(url, **kwargs)
        return orjson.loads(resp.content)

    # --- Streaming Media Download (httpx HTTP/2 primary, curl_cffi fallback on 403) ---

    async def download(
        self,
        url: str,
        destination: Path,
        *,
        referer: str | None = None,
        image: bool = False,
        max_bytes: int | None = None,
        progress: Callable[[int, int], None] | None = None,
    ) -> Path:
        limit = max_bytes or self.settings.max_bytes
        headers = dict(IMAGE_HEADERS) if image else {}
        if referer:
            headers["Referer"] = referer
        destination.parent.mkdir(parents=True, exist_ok=True)
        dl_timeout = max(self.settings.timeout, 120)

        try:
            return await self._download_httpx(
                url, destination, headers=headers, limit=limit, timeout=dl_timeout, progress=progress
            )
        except FetchError as exc:
            if "HTTP 403" not in str(exc):
                raise
            return await self._download_curl(
                url, destination, headers=headers, limit=limit, timeout=dl_timeout, progress=progress
            )

    @staticmethod
    def _parse_total_bytes(headers: httpx.Headers, status_code: int) -> int:
        if status_code == 206:
            content_range = headers.get("content-range", "")
            if "/" in content_range:
                raw_size = content_range.rsplit("/", 1)[1].strip()
                if raw_size.isdigit():
                    return int(raw_size)
        raw_total = headers.get("content-length")
        return int(raw_total) if raw_total and raw_total.isdigit() else 0

    async def _download_httpx(
        self,
        url: str,
        destination: Path,
        *,
        headers: dict[str, str],
        limit: int,
        timeout: int,
        progress: Callable[[int, int], None] | None,
    ) -> Path:
        client = _get_httpx_client(self.settings)
        written = 0
        total = 0
        ctype = ""
        digest = hashlib.sha256()

        for attempt in range(_DOWNLOAD_MAX_ATTEMPTS):
            req_headers = self._headers(headers, url)
            if written > 0:
                req_headers["Range"] = f"bytes={written}-"
            try:
                async with client.stream(
                    "GET",
                    url,
                    headers=req_headers,
                    timeout=httpx.Timeout(
                        connect=self.settings.connect_timeout, read=timeout, write=timeout, pool=2.0
                    ),
                ) as response:
                    if response.status_code >= 400:
                        raise FetchError(f"GET {url} -> HTTP {response.status_code}")
                    resuming = written > 0 and response.status_code == 206
                    if written > 0 and not resuming:
                        written = 0
                        digest = hashlib.sha256()
                    if total == 0:
                        total = self._parse_total_bytes(response.headers, response.status_code)
                    if not ctype:
                        ctype = response.headers.get("content-type", "").split(";")[0].strip().lower()
                    mode = "ab" if resuming else "wb"
                    with destination.open(mode, buffering=_DOWNLOAD_BUFFER_SIZE) as handle:
                        async for chunk in response.aiter_bytes(_DOWNLOAD_CHUNK_SIZE):
                            if not chunk:
                                continue
                            written += len(chunk)
                            if written > limit:
                                raise FetchError(f"refusing to write more than {limit} bytes")
                            handle.write(chunk)
                            digest.update(chunk)
                            if progress:
                                progress(written, total)
                return self._finalize_download(url, destination, ctype, written, digest)
            except _RETRYABLE_HTTPX_ERRORS as exc:
                if attempt + 1 >= _DOWNLOAD_MAX_ATTEMPTS:
                    raise FetchError(f"GET {url}: {exc}") from exc
                self.log.warning(
                    "download interrupted at {} bytes ({}), retrying ({}/{})",
                    written,
                    exc,
                    attempt + 1,
                    _DOWNLOAD_MAX_ATTEMPTS - 1,
                )
                await asyncio.sleep(0.5 * (attempt + 1))

        raise FetchError(f"GET {url}: exhausted retries")

    async def _download_curl(
        self,
        url: str,
        destination: Path,
        *,
        headers: dict[str, str],
        limit: int,
        timeout: int,
        progress: Callable[[int, int], None] | None,
    ) -> Path:
        session = self._curl_session(timeout)
        written = 0
        digest = hashlib.sha256()
        async with session.stream(
            "GET",
            url,
            headers=self._headers(headers, url),
            cookies=self.cookies,
            timeout=timeout,
            allow_redirects=True,
        ) as response:
            if response.status_code >= 400:
                raise FetchError(f"GET {url} -> HTTP {response.status_code}")
            raw_total = response.headers.get("content-length")
            total = int(raw_total) if raw_total and raw_total.isdigit() else 0
            ctype = response.headers.get("content-type", "").split(";")[0].strip().lower()
            with destination.open("wb", buffering=_DOWNLOAD_BUFFER_SIZE) as handle:
                async for chunk in response.aiter_content(chunk_size=_DOWNLOAD_CHUNK_SIZE):
                    if not chunk:
                        continue
                    written += len(chunk)
                    if written > limit:
                        raise FetchError(f"refusing to write more than {limit} bytes")
                    handle.write(chunk)
                    digest.update(chunk)
                    if progress:
                        progress(written, total)
        return self._finalize_download(url, destination, ctype, written, digest)

    def _finalize_download(
        self,
        url: str,
        destination: Path,
        ctype: str,
        written: int,
        digest: hashlib._Hash,
    ) -> Path:
        if written == 0:
            raise FetchError(f"empty response from {url}")
        extension = CONTENT_EXT.get(ctype)
        if extension and destination.suffix.lower() != extension:
            renamed = destination.with_suffix(extension)
            destination.replace(renamed)
            destination = renamed
        self.log.info(
            "saved {} ({} bytes, sha256={})",
            destination.name,
            written,
            digest.hexdigest()[:12],
        )
        return destination


def balanced_object(text: str, marker: str) -> dict[str, Any]:
    pos = text.find(marker)
    if pos < 0:
        raise ValueError(f"marker {marker!r} not found")
    start = text.find("{", pos + len(marker))
    if start < 0:
        raise ValueError(f"no '{{' after {marker!r}")
    script_end = text.find("</script>", start)
    if script_end > start:
        candidate = text[start:script_end].rstrip()
        if candidate.endswith("}"):
            try:
                obj = orjson.loads(candidate)
                if isinstance(obj, dict):
                    return obj
            except orjson.JSONDecodeError:
                pass
    try:
        obj, _ = _JSON_DECODER.raw_decode(text, start)
    except json.JSONDecodeError as exc:
        raise ValueError(f"unbalanced JSON after {marker!r}") from exc
    if not isinstance(obj, dict):
        raise TypeError(f"expected JSON object after {marker!r}")
    return obj


def embedded_query_data(obj: Any) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    stack: list[Any] = [obj]
    append = results.append
    push = stack.append
    pop = stack.pop
    while stack:
        cur = pop()
        t = type(cur)
        if t is dict:
            bbox = cur.get("__bbox")
            if type(bbox) is dict:
                res = bbox.get("result")
                if type(res) is dict:
                    data = res.get("data")
                    if type(data) is dict:
                        append(data)
            for value in reversed(cur.values()):
                vt = type(value)
                if vt is dict or vt is list:
                    push(value)
        elif t is list:
            for value in reversed(cur):
                vt = type(value)
                if vt is dict or vt is list:
                    push(value)
    return results


def find_blocks(
    blocks: list[dict[str, Any]], predicate: Callable[[dict[str, Any]], bool]
) -> list[dict[str, Any]]:
    """Iterative pre-order DFS over JSON blocks without path-string allocation."""
    found: list[dict[str, Any]] = []
    stack: list[Any] = list(reversed(blocks))
    append = found.append
    push = stack.append
    pop = stack.pop
    while stack:
        cur = pop()
        t = type(cur)
        if t is dict:
            if predicate(cur):
                append(cur)
            for value in reversed(cur.values()):
                vt = type(value)
                if vt is dict or vt is list:
                    push(value)
        elif t is list:
            for value in reversed(cur):
                vt = type(value)
                if vt is dict or vt is list:
                    push(value)
    return found


def first_block(
    blocks: list[dict[str, Any]], predicate: Callable[[dict[str, Any]], bool]
) -> dict[str, Any] | None:
    """Return the first dict matching predicate in pre-order DFS, or None."""
    stack: list[Any] = list(reversed(blocks))
    push = stack.append
    pop = stack.pop
    while stack:
        cur = pop()
        t = type(cur)
        if t is dict:
            if predicate(cur):
                return cur
            for value in reversed(cur.values()):
                vt = type(value)
                if vt is dict or vt is list:
                    push(value)
        elif t is list:
            for value in reversed(cur):
                vt = type(value)
                if vt is dict or vt is list:
                    push(value)
    return None


def walk_blocks(blocks: list[dict[str, Any]], predicate: Callable[[dict[str, Any]], bool]) -> list[tuple[str, dict[str, Any]]]:
    found: list[tuple[str, dict[str, Any]]] = []
    stack: list[tuple[str, Any]] = [("", block) for block in reversed(blocks)]
    append = found.append
    push = stack.append
    pop = stack.pop
    while stack:
        path, obj = pop()
        t = type(obj)
        if t is dict:
            if predicate(obj):
                append((path, obj))
            for key, value in reversed(obj.items()):
                vt = type(value)
                if vt is dict or vt is list:
                    push((f"{path}.{key}", value))
        elif t is list:
            for index in range(len(obj) - 1, -1, -1):
                value = obj[index]
                vt = type(value)
                if vt is dict or vt is list:
                    push((f"{path}[{index}]", value))
    return found


def host_of(url: str) -> str:
    return (urlparse(url).hostname or "").lower().removeprefix("www.")
