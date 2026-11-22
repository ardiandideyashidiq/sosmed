# Custom engine for `sosmed`

Goal: one Python pipeline in this repo that accepts a social-media URL from
the aiogram bot and returns normalised media (photos, videos, albums) without
caring which platform or which fallback was used.

> **Status: fase 1–4 sudah diimplementasikan.**
> Kode ada di `src/sosmed/media/`, API publik di `src/sosmed/__init__.py`,
> CLI smoke test di `src/sosmed/cli.py` (`sosmed <url>`), unit test di
> `tests/` (26 test, tanpa network). Fase 5 (handler aiogram) belum dibuat.
>
> ```python
> from sosmed import configure, Settings, MediaRequest, fetch_media_async
>
> configure(Settings(verbose=True))
> result = await fetch_media_async(MediaRequest(url=url))
> for item in result.items:
>     ...  # item.path siap dipakai FSInputFile(...) di lapisan bot
> ```
>
> `configure()` memasang Loguru dengan level DEBUG: sink stderr memakai
> **RichHandler** (dari `rich`) dan sink file JSON (`serialize=True`,
> `enqueue=True`, `rotation=50 MB`, `diagnose=False`). CLI `sosmed <url>`
> dibangun dengan **rich-click** + `rich` Panel/Table.
> `await sosmed.shutdown()` harus dipanggil saat bot mati.
> **yt-dlp sudah dihapus** dari dependency — tidak ada jalur kode yang
> memakainya, sehingga batas versi `curl-cffi<0.18` juga dilepas.
>
> **Fase 5 juga sudah dibuat** di `src/sosmed/bot/`: `/start`, admin
> `/allowgroup`/`/denygroup`/`/groups` dengan JSON di XDG config, passive link
> capture di grup yang diizinkan, progress bar via edit pesan yang di-throttle,
> upload `FSInputFile`/`MediaGroupBuilder`, dan skip file > 50 MB.
> `MediaRequest.on_progress` dihubungkan ke event loop aiogram lewat
> `loop.call_soon_threadsafe`. caption memakai entity `TEXT_LINK` aiogram,
> hasil di-cache di disk dengan kunci URL kanonik + fingerprint cookie, dan
> Facebook Marketplace punya resolver sendiri (`marketplace-relay`).
> Environment: `SOSMED_COOKIE_DIR`, `SOSMED_OUT_DIR`, `SOSMED_LOG_DIR`,
> `SOSMED_ALLOW_THIRD_PARTY=1`, `SOSMED_VERBOSE=0`.

Design constraints from the recon: **no single extraction method works
everywhere**, and the working method changes over time. So the engine is a
*resolver chain with health tracking*, not a big if/else scraper.

## 1. Public API

```python
from dataclasses import dataclass

@dataclass
class MediaRequest:
    url: str
    want: str = "all"          # "photo" | "video" | "all"
    limit: int = 10            # max items for profiles/albums
    allow_third_party: bool = True
    auth_tier: str = "auto"    # auto | none | guest | cookies | oauth

@dataclass
class MediaItem:
    kind: str                  # photo | video | audio | document
    source_url: str            # original CDN URL (for logging/debug)
    path: Path                 # local file
    width: int | None = None
    height: int | None = None
    mime: str | None = None
    metadata: dict = field(default_factory=dict)

@dataclass
class MediaResult:
    platform: str
    items: list[MediaItem]
    via: str                   # resolver name that succeeded
    auth_used: str
    warnings: list[str] = field(default_factory=list)

async def fetch_media(request: MediaRequest) -> MediaResult: ...
```

The bot only calls `fetch_media()`; everything else is internal.

## 2. Pipeline

```
URL ──► normalise + detect platform
          │
          ▼
   credential provider ──► cookies / tokens / proxy for that platform
          │
          ▼
   resolver chain (ordered, health-aware)
     ├─ R1 yt-dlp extract_info       (video-first platforms)
     ├─ R2 platform REST/HTML parser (cheap, no extra deps)
     ├─ R3 third-party resolver      (opt-in)
     └─ R4 authenticated/OAuth       (when credentials available)
          │
          ▼
   media downloader (Referer, size cap, dedupe by sha256)
          │
          ▼
   post-process (ffmpeg mux, thumbnail, extension fix)
          │
          ▼
   MediaResult ──► aiogram sender
```

## 3. Resolver registry (from recon results)

| Platform | R1 (library) | R2 (hand-written) | R3 (third-party) | R4 (auth) |
| --- | --- | --- | --- | --- |
| YouTube | yt-dlp `YoutubeDL.extract_info`, `player_client` rotation | `ytInitialPlayerResponse` (metadata only — validated PARTIAL) | — | cookies for age/private |
| Facebook | yt-dlp `FacebookIE` | `og:image` (validated YES) + Relay `playable_url*` | — | cookies for groups |
| Instagram | yt-dlp single post | profile `__bbox` → `xig_user_by_username` (validated YES) | instaloader subprocess for bulk | `sessionid` for private/stories |
| TikTok | yt-dlp `TikTokIE` | SSR `SIGI_STATE` / `__UNIVERSAL_DATA_FOR_REHYDRATION__` → `playAddr` | `tikwm.com/api` (validated YES) | cookies + proxy |
| Reddit | gallery-dl / bdfr | public `/.json` (blocked here) | archive mirror (optional) | **OAuth/PRAW** |
| X | yt-dlp `TwitterIE` | syndication **with `token`** (validated YES) | `publish.twitter.com/oembed` | `auth_token` + `ct0` |

Each resolver implements one interface:

```python
class Resolver(Protocol):
    name: str
    platforms: set[str]
    min_tier: str

    async def resolve(self, req: MediaRequest, ctx: Context) -> MediaResult | None: ...
```

Returning `None` means "I cannot handle this here" and the chain continues.
Raising means a real failure; the chain records it in the circuit breaker.

## 4. Resolver chain behaviour

- **Ordering is per platform.** Photo-only Facebook posts should hit the
  cheap `og:image` parser before yt-dlp; YouTube must start with yt-dlp.
- **Circuit breaker:** track `(resolver, platform) → consecutive failures,
  last_error, cooldown_until`. Skip a resolver during cooldown. Half-open
  probe every N minutes.
- **Auth escalation:** start at the lowest tier that can work. On a 401/403
  or "login required" signal, ask the credential provider for the next tier
  and restart the chain — do not blindly retry the same request.
- **Third-party gate:** R3 is opt-in per request (`allow_third_party`) because
  it discloses the target URL to an external service. Default off for
  private/authenticated content.
- **Budget:** per-domain rate limiter (token bucket), per-request timeout,
  total retry cap. `loguru` structured events include platform, resolver,
  tier, status and duration.

## 5. Downloader

- `curl_cffi` session with `impersonate="chrome"` and browser headers.
- **All hand-written HTTP in the PoCs goes through curl_cffi** (`_common.py`
  plus TikTok's direct session). yt-dlp is the exception by default: it uses
  urllib unless configured with `impersonate: "chrome"`, which routes it
  through its curl_cffi handler. Set that in every `YoutubeDL` options dict.
- Pin `curl-cffi>=0.17.0,<0.18`: yt-dlp 2026.10.26's
  `networking/_curlcffi.py` rejects anything outside 0.5.10 / 0.10–0.17.x, so
  a 0.18 upgrade silently disables impersonation (or fails to import).
- Always send the platform `Referer` for CDN URLs:
  `facebook.com`, `instagram.com`, `tiktok.com`, `twitter.com`, `youtube.com`.
- Max size per item (e.g. 200 MB) and max total per request; stream to a
  temporary file, then rename after hash/dedupe.
- Dedupe by SHA-256 of content, not by URL — CDN URLs expire and get reused.
- For separate adaptive video+audio, call ffmpeg to mux; expose the raw
  streams when ffmpeg is unavailable and record a warning.

## 6. Credential provider

```python
class Credentials:
    def for_platform(self, platform: str, tier: str) -> Credential:
        """Load from env/secret store, never from source."""
```

Storage contract:

- `cookies/<platform>.txt` — Netscape format, gitignored.
- env vars: `YT_COOKIES_FROM_BROWSER`, `FB_COOKIES`, `IG_SESSIONID`,
  `X_AUTH_TOKEN`, `X_CT0`, `REDDIT_CLIENT_ID`, `REDDIT_CLIENT_SECRET`,
  `REDDIT_REFRESH_TOKEN`, `TIKTOK_MS_TOKEN`, `PROXY_URL`.
- `guest` tier tokens (X guest token, TikTok `ttwid`/`msToken`) are cached in
  memory with their expiry, refreshed on 401.

## 7. Bot integration (aiogram)

- Wrap `fetch_media` in a service used by handlers; run it off the event loop
  (`asyncio.to_thread` or a worker queue) because yt-dlp and ffmpeg block.
- Telegram limits: ~50 MB per file via Bot API, ~2 GB with local Bot API
  server. Downscale large photos and transcode large videos, or send as a
  document with a warning.
- Albums: send `MediaGroup` of up to 10 items; chunk longer sets.
- Always answer with source platform, resolver used and a warning if the
  result was a preview/thumbnail rather than the original.

## 8. Failure taxonomy

| Signal | Engine action |
| --- | --- |
| `playabilityStatus != OK` (YouTube) | cookies tier, then proxy |
| WAF/challenge HTML (TikTok) | trip resolver → try third-party → proxy |
| 403 HTML (Reddit) | attach cookie jar; retry `/.json`; then OAuth |
| Reddit image CDN returns HTML | send `Accept: image/...` + `Sec-Fetch-Dest: image` + Reddit `Referer` |
| `{}` from X syndication | add `token` param; then oEmbed; then GraphQL |
| `web_profile_info` 404 (Instagram) | use profile HTML `__bbox` (already the default) |
| `Cannot parse data` (yt-dlp/FB) | post is probably a photo; use `og:image` |
| multiple `browser_native_hd_url` on one FB page | recommendations — correlate with the canonical video id, don't take the first match; prefer yt-dlp |
| CDN 403 after successful parse | re-resolve; never cache raw CDN URLs |

## 9. Implementation order

1. Extract the shared helpers from `/tmp/opencode/sosmed-poc/_common.py` into
   `src/sosmed/media/http.py` (curl_cffi session, balanced-JSON parser,
   downloader with caps and dedupe).
2. Add `platforms/` modules, one per platform, each exposing a `Resolver`.
3. Add the chain + circuit breaker + credential provider.
4. Port the validated PoCs as R2 resolvers (patch `poc_x.py` to send
   `token`, keep the tikwm fallback behind `allow_third_party`).
5. Add the aiogram service and a `/download` handler; log every resolution.
6. Add tests that replay recorded payloads from `recon-results.json` and the
   `out/validated/` fixtures, so endpoint changes are caught by CI without
   hitting the live sites.

## 10. Why not just call yt-dlp for everything?

yt-dlp is the best video engine and should stay in the chain, but it is not
enough:

- It fails on the two **photo** posts tested here (no video formats), while a
  one-line `og:image` read works.
- Instagram **profile** enumeration and TikTok **bulk** identity management
  are outside its scope.
- Reddit needs OAuth for anything beyond public posts, and this IP cannot
  even reach the anonymous endpoint.
- A hand-written resolver is ~20 lines, has no subprocess cost, and is easy
  to swap when an endpoint changes.

The engine therefore treats yt-dlp as **one resolver among several**, chosen
by media type and platform health rather than by default.
