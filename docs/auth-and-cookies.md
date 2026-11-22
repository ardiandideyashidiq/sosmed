# Auth, cookies and guest tokens

This page collects the credential story across all six platforms.

## Tiers

| Tier | What it is | Where it is used |
| --- | --- | --- |
| 0 — anonymous | plain HTTP with a browser-like TLS fingerprint and UA | YouTube public, Facebook public, IG profile HTML, TikTok SSR page, Reddit `/.json`, X syndication |
| 1 — guest/app token | short-lived token that is not tied to a user | X guest token, TikTok `ttwid`/`msToken`/`odin_tt`, Instagram `x-ig-app-id` |
| 2 — logged-in cookies | session cookies from a real account | age-gated YouTube, private IG, FB groups/stories, NSFW X, restricted TikTok |
| 3 — OAuth | registered app credentials + user grant | Reddit private subs / saved / archive, large-scale X scraping |

## Per-platform cookie reference

| Platform | Cookie / header | Needed for | Notes |
| --- | --- | --- | --- |
| YouTube | `SID`, `HSID`, `SSID`, `LOGIN_INFO`, `CONSENT`, `VISITOR_INFO1_LIVE` | age gate, private, members-only | `--cookies-from-browser` or Netscape `cookies.txt` |
| Facebook | `session` / `c_user` + `xs` (Facebook uses many: `datr`, `sb`, `fr`, `presence`) | login walls, groups, stories | export a Netscape file from a logged-in browser |
| Instagram | `sessionid`, `csrftoken`, `mid`, `ig_did`, `datr` | private profiles, stories, highlights | plus `x-ig-app-id: 936619743392459` for anonymous web calls |
| TikTok | `ttwid`, `msToken`, `verifyFp`, `odin_tt`, `sessionid` | WAF bypass, age/region/private | guest tokens expire fast; identity pools are standard |
| Reddit | OAuth bearer token, or `reddit_session` | private subs, saved, NSFW opt-in (`over_18`) | OAuth strongly preferred over cookie scraping |
| X | `auth_token`, `ct0` (CSRF) | NSFW, private, bookmarks, full timelines | both required; account-ban risk |

## Passing cookies to yt-dlp

CLI:

```bash
yt-dlp --cookies-from-browser chrome "<url>"      # chrome, firefox, edge, safari, ...
yt-dlp --cookies-from-browser "chrome:Profile 1" "<url>"
yt-dlp --cookies cookies.txt "<url>"              # Netscape format
```

Python API:

```python
import yt_dlp

opts = {
    "cookiesfrombrowser": ("chrome",),
    # or: "cookiefile": "/secure/path/cookies.txt",
    "quiet": True,
}
with yt_dlp.YoutubeDL(opts) as ydl:
    info = ydl.extract_info(url, download=True)
```

Netscape-format cookie file (tab-separated):

```
# Netscape HTTP Cookie File
.instagram.com  TRUE    /   TRUE   0   sessionid     <value>
.instagram.com  TRUE    /   FALSE  0   csrftoken     <value>
```

## Passing cookies to the hand-written parsers

With `curl_cffi`, keep a **session** so cookies set on the first request are
reused on later API calls:

```python
from curl_cffi import requests

session = requests.Session(impersonate="chrome")
session.get("https://www.instagram.com/")          # collects csrftoken, mid, ig_did, ...
session.headers.update({"x-ig-app-id": "936619743392459"})
data = session.get(
    "https://www.instagram.com/api/v1/users/web_profile_info/",
    params={"username": "example"},
).json()
```

For already-exported cookies, pass them explicitly:

```python
session.cookies.set("auth_token", "<value>", domain=".x.com")
session.cookies.set("ct0", "<value>", domain=".x.com")
```

## Operational advice

- **Never commit cookies.** Add `cookies*.txt`, `*.session` and similar files
  to `.gitignore`; store them in a secret manager.
- **Use throwaway accounts** for X and TikTok scraping. Scraper accounts get
  suspended.
- **Rotate and back off.** Guest tokens expire; logged-in sessions get
  invalidated. Treat a 401/429 as a signal to refresh credentials, not to
  retry immediately.
- **One identity, low rate.** Roughly 1 request / 1.5 s for X, 0.6 s between
  Reddit requests (gallery-dl default), and generous sleeps for Instagram.
- **Proxy by geography.** TikTok and YouTube content can be region-locked;
  a proxy in the right region plus matching cookies works better than either
  alone.
- **Cookies are per-platform and per-IP.** Moving a cookie jar to a different
  datacenter IP can trigger a verification challenge.

## How to verify a cookie file is really logged in

Do not assume a cookie export is authenticated — check it:

| Platform | Check | Logged-in signal |
| --- | --- | --- |
| Facebook | GET `/settings` and `/me` with the jar | `/settings` 200 without login form; `/me` redirects to a profile URL. Requires both `c_user` **and** `xs`. |
| Reddit | GET `https://oauth.reddit.com/api/v1/me` with `Authorization: Bearer <token_v2>` **and a descriptive User-Agent** | JSON with identity fields (`id`, `name`, karma, ...) = logged in. **Do not use `www.reddit.com/api/v1/me` for this check**: it returned only `{"features": ...}` even with a valid logged-in `token_v2`, so it is misleading. |
| Instagram | GET `/api/v1/users/web_profile_info/` or parse profile HTML | private accounts visible only when `sessionid` is valid |
| X | GET account settings with `auth_token` + `ct0` | no redirect to login |

Reddit-specific: authenticated web sessions carry `reddit_session` and/or a
`token_v2` JWT. Current guides report `token_v2` as an **HttpOnly cookie**
that must be copied from the Network request's `Cookie:` header (some
clients also mirror it into localStorage), so a proper cookie-file export
*can* capture it. A file containing neither is anonymous. When `token_v2` is
present, the reliable use is `oauth.reddit.com` + `Authorization: Bearer
<token_v2>`; a generic `User-Agent` gets a 403 "Blocked" page, so send a
descriptive one. Prefer registered OAuth/PRAW when possible.

Sources: [reddit-unofficial-api docs](https://github.com/agents-io/reddit-unofficial-api/blob/main/docs/api-reference.md),
[rdt-cli issue #9](https://github.com/public-clis/rdt-cli/issues/9),
[cookie_setup.md](https://github.com/laokaoya/reddit_scrape_2026_skill/blob/main/cookie_setup.md).

## Quick decision guide

| Symptom | Likely fix |
| --- | --- |
| Login/consent HTML instead of JSON | add logged-in cookies |
| 401 on X guest token | refresh the frontend bearer token |
| TikTok Slardar challenge page | rotate IP / guest identity or use a real browser |
| Reddit 403 with HTML body | use OAuth or a proxy |
| Instagram `web_profile_info` 404 | use embedded profile HTML instead |
| YouTube `playabilityStatus != OK` | cookies or different `player_client` |
| CDN 403 after successful extraction | re-fetch the media URL; send the correct `Referer` |
