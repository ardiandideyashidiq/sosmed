# Reconnaissance report — six platforms, live validation

Date: 2026-11-22. Method follows the web-scraping skill's phased approach:
web search for real posts → cheap HTTP Phase 0 → JSON-path validation.
No browser/proxy MCP was available, so browser reconnaissance (Phase 1) and
traffic interception (Phase 2) were **skipped**; the private JSON endpoints
were replayed directly instead.

## 1. Targets (found via web search)

| Platform | Test post | Type |
| --- | --- | --- |
| Facebook | `facebook.com/100085646211637/posts/.../114496704748536` | public page photo post |
| Facebook (control) | `facebook.com/share/p/1CnuUFDqzT/` | group post, resolves to `/groups/sukimemes/permalink/29366558982956771/` |
| YouTube | `youtube.com/watch?v=ErAqN6gXqZQ` | NASA trailer |
| TikTok | `tiktok.com/@nasa/video/7665075736742530317` | public video |
| Instagram | `instagram.com/nasa/` | public profile |
| Reddit | `reddit.com/r/EarthPorn/comments/157ln6g/...` | public image post |
| X | `x.com/NASA/status/2041707173428748594` | public photo tweet |

Scripts used: `/tmp/opencode/sosmed-poc/recon.py` (Phase 0) and
`validate.py` (Phase 3). Raw results in `recon-results.json`; downloaded
media in `out/validated/`.

## 2. Phase-0 results (one browser-like GET each)

| Platform | HTTP | Size | Markers found | Protection signal |
| --- | --- | --- | --- | --- |
| Facebook page post | 200 | 656 KB | `og:image` ×2, `data-sjs` ×58, `__bbox` ×65 | none |
| Facebook group share | 200 | 921 KB | `og:image` ×2, `data-sjs` ×61, `__bbox` ×85 | login wall for video |
| YouTube | 200 | 1.46 MB | `ytInitialPlayerResponse` ×3, `streamingData`, `playabilityStatus` | consent strings only |
| TikTok | 200 | 1.4 KB | **`slardar` ×7** | WAF challenge page |
| Instagram | 200 | 833 KB | `__bbox` ×21, `xig_user_by_username` ×2, `display_uri` ×12 | none |
| Reddit | 200 | 8 KB | none | HTML interstitial |
| X | 200 | 130 KB | none (JS shell) | none; data lives in syndication API |

## 3. Validated extraction paths

| Platform | Validated? | Path | Result |
| --- | --- | --- | --- |
| Facebook | **YES** | `meta[property=og:image]` → CDN GET | 49,088-byte JPEG saved. Both tested posts are **photos**, not videos — no `playable_url*` fields exist on the page. |
| YouTube | **PARTIAL** | `ytInitialPlayerResponse` → `streamingData` | Title/caption resolved; **0 progressive and 114 adaptive formats, none with `url` or `signatureCipher`**. The watch page now serves format metadata only; URLs come from the InnerTube player API. yt-dlp is mandatory here. |
| Instagram | **YES** | profile HTML → `__bbox.result.data` → `xig_user_by_username.polaris_ordered_timeline_connection.edges[0].node.display_uri` | shortcode `Df-NlR0PjmN`, 137,335-byte JPEG saved. Embedded nodes are previews, not full-res/video. |
| X | **YES** (after fix) | `cdn.syndication.twimg.com/tweet-result?id=…&lang=en&token=…` → `mediaDetails[]` | Without `token`: `{}`. With any non-empty `token`: full JSON, 1 photo, 274,706 bytes saved. This token parameter is required in practice and was missing from the earlier PoC/docs. |
| TikTok | **NO (direct)** / **YES (fallback)** | direct SSR blocked; `tikwm.com/api/?url=…&hd=1` → `data.play` / `data.hdplay` | Direct page returned WAF. Third-party resolver returned `code:0`, a clean `play` URL, and a 3,356,735-byte MP4 saved. |
| Reddit | **NO** | `www/old/api.reddit.com/comments/<id>/.json` | `www`→403 HTML, `old`→200 HTML, `api`→403 HTML. IP-level block; no JSON path reachable. OAuth or proxy required. |

## 4. Discovered endpoints

| Endpoint | Auth | Notes |
| --- | --- | --- |
| `www.facebook.com/<path>` | none for public | `og:image` is the reliable anonymous photo source; Relay/JSMODS for video |
| `www.youtube.com/watch?v=` | none | player response has metadata only; use InnerTube `player` client for URLs |
| `www.instagram.com/<user>/` | none | embedded `__bbox` GraphQL results; add `x-ig-app-id` header |
| `cdn.syndication.twimg.com/tweet-result?id=&lang=&token=` | none | **`token` is required** for a non-empty response |
| `publish.twitter.com/oembed?url=` | none | returns embed HTML; fallback when syndication is empty |
| `tikwm.com/api/?url=&hd=1` | none (third party) | reliable clean/hd play URLs from this IP; sends target URL to an external service |
| `www.reddit.com/.../.json?raw_json=1` | anonymous (blocked here) | OAuth via `oauth.reddit.com` is the production path |

## 5. Protection profile

- **TikTok**: Slardar WAF served a 1.4 KB challenge instead of the SSR payload.
- **Reddit**: 403 / interstitial for all anonymous API hosts from this IP.
- **X**: JS-only shell; data behind a tokenised syndication parameter.
- **Facebook/Instagram/YouTube**: accessible anonymously, but each only exposes
  a *subset* of media without cookies (photos/previews/metadata respectively).

## 6. Recommended strategies (validated where possible)

| Platform | Primary | Fallback | Last resort |
| --- | --- | --- | --- |
| Facebook | `og:image` for photos; yt-dlp for video | Relay/`__bbox` fields (`playable_url*`) | logged-in cookies |
| YouTube | yt-dlp (InnerTube + JS solver) | `yt-dlp` with different `player_client` | cookies + proxy |
| Instagram | profile `__bbox` previews | full GraphQL metadata / instaloader | `sessionid` cookies |
| TikTok | yt-dlp / SSR `playAddr` | `tikwm.com` resolver (validated) | cookies + residential proxy |
| Reddit | OAuth/PRAW `oauth.reddit.com` | gallery-dl with proxy | third-party archive mirrors |
| X | syndication **with `token`** (validated) | guest-token GraphQL | `auth_token` + `ct0` |

## 6b. Supplemental test — Facebook video share link

`https://www.facebook.com/share/v/1cS2NwnkUa/` redirected to
`/reel/2200253317508263/` and then `m.facebook.com/watch/?v=…`.
The anonymous HTML had 6 HD and 6 SD `browser_native_*` URLs (multiple reels
on one page). yt-dlp correlated them with the target id, exposed DASH audio +
progressive `sd`/`hd` formats, and downloaded the `hd` progressive MP4:
**720×1280, 179.7 s, 28,747,940 bytes, no cookies**. So Facebook video is
**validated YES** via yt-dlp; the raw regex path is **PARTIAL** because it can
pick a recommended video instead of the target.

## 6c. Supplemental test — Reddit with a cookie file

With `cookies/reddit.txt` (anonymous tracking cookies, no `reddit_session`),
both short links resolved and the `/.json` endpoint returned 200 JSON:

- `r/ReZero/s/c2qfaC8GvE` → `1y1sb4q` image post → 1299×1756 JPEG, 191,104 bytes
- `r/WkwkwkLand/s/MtMBJso7VJ` → `1y0z1dh` video post → 11.3 MB valid MP4

Reddit is therefore upgraded from **NO** to **PARTIAL/CONDITIONAL** — it works
with cookies plus image-style request headers on the CDN. The earlier 403s
were session/IP-state dependent. See `docs/reddit.md` for the exact headers.

## 6d. Supplemental test — Facebook reel with cookie file

`https://www.facebook.com/reel/1019848074347659` parsed via yt-dlp into DASH
audio + progressive `sd`/`hd`; the `hd` progressive MP4 downloaded:
**720×1280, 7.685 s, 707,963 bytes**. The provided `cookies/facebook.txt`
had `c_user`, `dpr`, `presence`, `wd` but **no `xs`**, and the result was
identical with and without cookies — this public reel requires no auth.

## 6e. Cookie-file status check (later update)

- **Facebook `cookies/facebook.txt`**: now a real logged-in session — has
  `c_user` + `xs` + `fr`/`datr`/`sb`. `/settings` returned 200 with no login
  form and `/me` redirected to a profile URL. Confirmed authenticated.
- **Reddit `cookies/reddit.txt`**: subsequently replaced with a genuinely
  logged-in cookie set — 13 cookies including `token_v2` (JWT `sub: "user"`)
  and `reddit_session`. Verified with
  `GET https://oauth.reddit.com/api/v1/me` + `Authorization: Bearer <token_v2>`
  → 200 with 67 identity keys. The older 10-cookie file was anonymous and
  its `{"features": ...}` response came from the misleading
  `www.reddit.com/api/v1/me` endpoint. Some OAuth listing endpoints remained
  403 from this IP, so the PoC falls back to `old.reddit.com`.

## 7. Self-critique

- **Gaps:** video download was not validated end-to-end on Facebook, Instagram
  or YouTube from this IP (photo/URL shape only). Reddit was validated with a
  cookie file but not with OAuth, and only for one image and one video post.
- **Skipped steps:** browser reconnaissance and traffic interception (Phases
  1–2) were skipped because no browser/MITM MCP is configured here. Direct
  endpoint replay covered the missing data points.
- **Unvalidated claims:** the Facebook Relay/`playable_url` path is sourced
  from yt-dlp code but was not observed on these two photo posts; the X
  guest-token GraphQL path was not replayed (the earlier bearer was stale).
- **Assumptions:** one post per platform is representative of that platform's
  public media shape; album, story and private-post shapes differ and are
  documented separately in `docs/<platform>.md`.
- **Staleness risk:** the syndication `token`, TikTok resolver and YouTube
  player response shape are all subject to change; the engine design below
  treats every resolver as replaceable.
- **Recommendations:** add `token` support to `poc_x.py`; add a tikwm-style
  fallback resolver; gate Reddit behind OAuth; re-run this recon before
  changing any parser.
