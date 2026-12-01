"""Reddit resolver — httpx HTTP/2 shortlink probe + OAuth/old.reddit JSON."""

from __future__ import annotations

import hashlib
import html
import re
from pathlib import Path

import orjson

from ..errors import AuthRequired, ResolverFailed
from ..extractors import expand_shortlink
from ..models import AuthTier, MediaKind, MediaResult, Platform
from ..transport import FetchError
from .base import ResolveContext, Resolver, collect_many

_RXDDIT_RE = re.compile(r"^(https?://)(?:www\.)?(?:rxddit|vxreddit)\.com/", re.IGNORECASE)
_COMMENTS_RE = re.compile(r"/comments/([a-z0-9]+)(?:[/?#]|$)", re.IGNORECASE)
_MEDIA_EXT_RE = re.compile(r"\.(jpg|jpeg|png|gif|mp4|webm)(\?|$)", re.IGNORECASE)
_OG_META_RE = re.compile(
    r'<meta[^>]+property=["\'](og:[^"\']+)["\'][^>]+content=["\']([^"\']*)["\']',
    re.IGNORECASE,
)

UA = "python:sosmed:0.1 (by /u/anonymous)"
_BROWSER_UA = "Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0"
_VXREDDIT_UA = "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)"
_SHORTLINK_TIMEOUT = 15.0
_REJECTED_BEARERS: set[str] = set()


def _bearer_id(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:16]


def _rejected_file(cache_dir: Path) -> Path:
    return cache_dir / "rejected_bearers.json"


def _is_bearer_rejected(token: str, cache_dir: Path, cache_enabled: bool) -> bool:
    bid = _bearer_id(token)
    if bid in _REJECTED_BEARERS:
        return True
    if not cache_enabled:
        return False
    path = _rejected_file(cache_dir)
    if path.is_file():
        try:
            stored = orjson.loads(path.read_bytes())
            if isinstance(stored, list):
                _REJECTED_BEARERS.update(str(x) for x in stored)
        except (OSError, ValueError):
            pass
    return bid in _REJECTED_BEARERS


def _mark_bearer_rejected(token: str, cache_dir: Path, cache_enabled: bool) -> None:
    bid = _bearer_id(token)
    _REJECTED_BEARERS.add(bid)
    if not cache_enabled:
        return
    path = _rejected_file(cache_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(orjson.dumps(sorted(_REJECTED_BEARERS)))
    except OSError:
        pass


class RedditResolver(Resolver):
    name = "reddit-json"
    platforms = frozenset({Platform.REDDIT})
    min_tier = AuthTier.NONE

    async def resolve(self, ctx: ResolveContext) -> MediaResult | None:
        url = _RXDDIT_RE.sub(r"\1www.reddit.com/", ctx.url)
        match = _COMMENTS_RE.search(url)
        if not match:
            if hasattr(ctx.client, "probe_redirect"):
                resolved_url = await expand_shortlink(
                    ctx.client,
                    url,
                    headers={"User-Agent": UA},
                    stop_pattern=_COMMENTS_RE,
                    timeout=_SHORTLINK_TIMEOUT,
                    retries=2,
                )
                match = _COMMENTS_RE.search(resolved_url)
            if not match:
                # Last resort for /s/ share links: a no-follow GET, first on the
                # fast engine, then on the TLS-impersonated engine carrying the
                # session cookies from cookies/reddit.txt.
                for fast, ua in ((True, UA), (False, _BROWSER_UA)):
                    try:
                        response = await ctx.client.get(
                            url,
                            headers={"User-Agent": ua},
                            follow=False,
                            fast=fast,
                            timeout=_SHORTLINK_TIMEOUT,
                        )
                        resolved_url = response.headers.get("location") or str(response.url)
                        match = _COMMENTS_RE.search(resolved_url)
                    except Exception:  # noqa: BLE001 - FetchError or fake-client miss
                        match = None
                    if match:
                        break
        if not match:
            return None
        post_id = match.group(1)

        headers = {"User-Agent": UA}
        params = {"raw_json": "1", "limit": "1", "depth": "0"}
        data = None
        used_oauth = False
        used_cookie_json = False
        if ctx.client.bearer and not _is_bearer_rejected(
            ctx.client.bearer, ctx.settings.cache_dir, ctx.settings.cache_enabled
        ):
            try:
                data = await ctx.client.json(
                    f"https://oauth.reddit.com/comments/{post_id}/.json",
                    params=params,
                    headers=headers,
                    timeout=2.5,
                    fast=True,
                )
                used_oauth = True
            except FetchError as exc:
                if "HTTP 401" in str(exc) or "HTTP 403" in str(exc):
                    _mark_bearer_rejected(
                        ctx.client.bearer, ctx.settings.cache_dir, ctx.settings.cache_enabled
                    )
                ctx.log.debug("oauth endpoint failed, falling back: {}", exc)

        if data is None:
            try:
                data = await ctx.client.json(
                    f"https://old.reddit.com/comments/{post_id}/.json",
                    params=params,
                    headers=headers,
                    fast=True,
                )
            except (FetchError, ValueError) as exc:
                ctx.log.debug("old.reddit.com fast JSON failed: {}", exc)
                data = await self._cookie_json(ctx, post_id, params)
                used_cookie_json = data is not None
                if data is None:
                    ctx.log.debug("cookie JSON failed, trying vxreddit.com")
                    fallback = await self._vxreddit_fallback(ctx, post_id)
                    if fallback is not None:
                        return fallback
                    raise AuthRequired("cookies", "all Reddit JSON endpoints failed") from exc

        post = data[0]["data"]["children"][0]["data"]
        urls = self._media_urls(post)
        title = str(post.get("title") or "").strip()
        selftext = str(post.get("selftext") or "").strip()
        via = "oauth" if used_oauth else ("cookie-json" if used_cookie_json else "public-json")
        if not urls:
            text_body = f"{title}\n\n{selftext}" if (title and selftext) else (selftext or title)
            if not text_body:
                raise ResolverFailed(self.name, "no media in post")
            return MediaResult(
                platform=Platform.REDDIT,
                via=via,
                caption=text_body[:4000] or None,
            )
        caption = f"{title}\n\n{selftext}" if selftext else title
        result = MediaResult(
            platform=Platform.REDDIT,
            via=via,
            caption=caption[:4000] or None,
        )
        entries = [
            (
                source,
                f"reddit_{post_id}_{index:02d}",
                MediaKind.PHOTO if ("i.redd.it" in source or "preview.redd.it" in source) else MediaKind.VIDEO,
                "i.redd.it" in source or "preview.redd.it" in source,
            )
            for index, source in enumerate(urls)
        ]
        await collect_many(ctx, result, entries, referer="https://www.reddit.com/")
        return result

    async def _cookie_json(
        self, ctx: ResolveContext, post_id: str, params: dict[str, str]
    ) -> object | None:
        """Fetch post JSON with the session cookies via the TLS-impersonated engine.

        Anonymous and OAuth access are unreliable from datacenter egress and
        the token_v2 bearer in cookies/reddit.txt can expire, while the
        reddit_session cookie stays valid far longer. Validated live on both
        /s/ test posts: old.reddit and www.reddit .json return 200 through
        this path when the fast anonymous path returns 403.
        """
        for host in ("old.reddit.com", "www.reddit.com"):
            try:
                return await ctx.client.json(
                    f"https://{host}/comments/{post_id}/.json",
                    params=params,
                    headers={"User-Agent": _BROWSER_UA},
                    fast=False,
                )
            except Exception as exc:  # noqa: BLE001 - try the next host
                ctx.log.debug("cookie JSON via {} failed: {!r}", host, exc)
        return None

    async def _vxreddit_fallback(self, ctx: ResolveContext, post_id: str) -> MediaResult | None:
        try:
            resp = await ctx.client.get(
                f"https://vxreddit.com/comments/{post_id}",
                headers={"User-Agent": _VXREDDIT_UA},
                fast=True,
            )
        except Exception as exc:  # noqa: BLE001
            ctx.log.debug("vxreddit fallback failed: {}", exc)
            return None

        og: dict[str, str] = {}
        for prop, content in _OG_META_RE.findall(resp.text or ""):
            og.setdefault(prop.lower(), html.unescape(content).strip())

        title = og.get("og:title", "")
        desc = og.get("og:description", "")
        caption = f"{title}\n\n{desc}" if (title and desc) else (title or desc)

        video_url = og.get("og:video") or og.get("og:video:url") or ""
        image_url = og.get("og:image") or ""
        entries: list[tuple[str, str, MediaKind, bool]] = []
        if video_url.startswith("http"):
            entries.append((video_url, f"reddit_{post_id}_00", MediaKind.VIDEO, False))
        elif image_url.startswith("http"):
            entries.append((image_url, f"reddit_{post_id}_00", MediaKind.PHOTO, True))

        if not entries:
            if not caption:
                return None
            return MediaResult(
                platform=Platform.REDDIT,
                via="vxreddit",
                caption=caption[:4000] or None,
            )

        result = MediaResult(
            platform=Platform.REDDIT,
            via="vxreddit",
            caption=caption[:4000] or None,
        )
        await collect_many(ctx, result, entries, referer="https://www.reddit.com/")
        return result

    @staticmethod
    def _media_urls(post: dict) -> list[str]:
        urls: list[str] = []
        metadata = post.get("media_metadata") or {}
        for item in (post.get("gallery_data") or {}).get("items", []):
            source = (metadata.get(item.get("media_id")) or {}).get("s") or {}
            for key in ("mp4", "gif", "u"):
                if source.get(key):
                    urls.append(html.unescape(source[key]))
                    break
        direct = post.get("url_overridden_by_dest") or post.get("url") or ""
        if _MEDIA_EXT_RE.search(direct):
            urls.append(html.unescape(direct))
        if post.get("is_video"):
            video = ((post.get("media") or {}).get("reddit_video") or {}).get("fallback_url")
            if video:
                urls.append(html.unescape(video))
        if not urls:
            for parent in post.get("crosspost_parent_list") or ():
                if isinstance(parent, dict):
                    urls.extend(RedditResolver._media_urls(parent))
                    if urls:
                        break
        return [u for u in dict.fromkeys(urls) if u.startswith("http")]
