# Reddit

Engines: **gallery-dl** (`gallery_dl/extractor/reddit.py`) for image/media
downloads, **bulk-downloader-for-reddit / bdfr** for archival of whole
subreddits, users and comment threads.

## Where the media comes from

The default, no-auth path is Reddit's public REST API:

```
GET https://www.reddit.com/r/<sub>/new/.json?limit=N&raw_json=1
GET https://www.reddit.com/user/<user>/.json?limit=N&raw_json=1
GET https://www.reddit.com/comments/<id>/.json?raw_json=1
```

`raw_json=1` stops Reddit from HTML-escaping URLs (`&amp;`), though
un-escaping is still worth doing defensively.

Each `data.children[].data` submission is a `t3` post. gallery-dl inspects:

| Field | Media |
| --- | --- |
| `url` / `url_overridden_by_dest` ending in `.jpg/.png/.gif/.mp4/.webm` | direct hosted file (usually `i.redd.it`) |
| `gallery_data.items[].media_id` → `media_metadata[<id>]` | gallery items; `s.u` is the image, `s.mp4` / `s.gif` the animated version |
| `media_metadata[].e == "RedditVideo"` | `dashUrl` / `hlsUrl` (yt-dlp extractor also handles these) |
| `media.reddit_video` | `dash_url`, `hls_url`, `fallback_url` (single mp4) |
| `preview.reddit_video_preview.fallback_url` | fallback when the direct field is absent |
| `preview.images[].source.url` | preview image / thumbnail |
| `selftext_html` | image links embedded inside text posts |
| `crosspost_parent_list` | media of the original post |

yt-dlp's `RedditIE` uses the same `/.json` endpoint. Notably it calls it with
`expected_status=403`: Reddit frequently answers 403 with valid JSON, and a
JSON decode error there means login is required ("Your IP address is unable
to access the Reddit API" / `raise_login_required`).

## Media types

| Media | Notes |
| --- | --- |
| Hosted image | `https://i.redd.it/<id>.<ext>` — direct download |
| Preview image | `https://preview.redd.it/...` — lower resolution, sometimes the only available copy |
| Gallery / album | `gallery_data` + `media_metadata`; each item has its own source and optional mp4 |
| Reddit-hosted video | DASH and HLS manifests plus a single `fallback_url` mp4; prefer fallback for simplicity |
| GIF | often served as `.gif` from `i.redd.it`, or as mp4 from gfycat/redgifs |
| External media | links to Imgur, YouTube, etc. are delegated to the matching yt-dlp extractor |
| Avatars / emotes | account-level assets, not part of normal post downloaders |
| Comments | bdfr `archive` mode stores comment bodies as JSON/XML/YAML, not media |

bdfr has three modes: `download` (the linked resource), `archive` (post data
and comments) and `clone` (both). gallery-dl additionally supports comment
media via the `comments` config option.

## Auth / cookies

| Content | Auth |
| --- | --- |
| Public subreddits, public posts | none (public REST) |
| NSFW subs | no login for the API, but the account/API may require the `over_18` opt-in cookie |
| Private subreddits | OAuth / logged-in account (PRAW) |
| Saved posts, user history, votes | OAuth / logged-in account |
| High volume / datacenter IPs | OAuth or proxy; anonymous requests are heavily throttled |

OAuth path (bdfr `--authenticate` uses PRAW):

```
client_id + client_secret + refresh_token / username + password
→ POST https://www.reddit.com/api/v1/access_token
→ Bearer token → https://oauth.reddit.com/...
```

gallery-dl supports the same via its `oauth` config (`client-id`,
`refresh-token`), and ships a built-in default client id for low-volume use.

Observed in this environment: `www.reddit.com` returned **HTTP 403** to
anonymous requests from the datacenter IP, and `old.reddit.com` returned an
HTML interstitial instead of JSON. That is an IP reputation issue, not a
parsing bug — OAuth or residential proxies are the real fix.

## Validated block (2026-11-22)

For `r/EarthPorn/comments/157ln6g/...` every anonymous host failed from this
IP: `www.reddit.com` → 403 HTML, `old.reddit.com` → 200 HTML (interstitial),
`api.reddit.com` → 403 HTML. No JSON path was reachable, so nothing could be
validated. Production needs OAuth/PRAW or a proxy; see
[recon-report.md](recon-report.md).

## Validated with a cookie file (2026-11-22)

Using a Netscape cookie file (`cookies/reddit.txt`, anonymous tracking
cookies — no `reddit_session`) changed the outcome completely:

- `https://www.reddit.com/r/ReZero/s/c2qfaC8GvE` → resolves to
  `/comments/1y1sb4q/...` (an **image** post, `i.redd.it/e6m5973lhx2i1.jpeg`).
- `https://www.reddit.com/r/WkwkwkLand/s/MtMBJso7VJ` → resolves to
  `/comments/1y0z1dh/...` (a **video** post, `v.redd.it/wjlb38gpjq2i1`).
- With the cookie jar, `GET /comments/<id>/.json?raw_json=1` returned
  **200 `application/json`** instead of 403; the earlier block was IP/session
  dependent, not a permanent API limitation.
- The video post's `media.reddit_video.fallback_url` gave
  `CMAF_480.mp4?source=fallback` (11.3 MB MP4, valid).
- **Image CDN quirk:** plain GETs to `i.redd.it` returned a 353 KB Reddit HTML
  interstitial, not the JPEG. Sending browser image headers fixed it:
  `Accept: image/avif,image/webp,image/apng,image/*,*/*;q=0.8`,
  `Sec-Fetch-Dest: image`, `Sec-Fetch-Mode: no-cors`,
  `Referer: https://www.reddit.com/`. Result: 191,104-byte JPEG
  (1299×1756). Preview URLs return WebP despite a `.jpeg` suffix — sniff the
  response `Content-Type` before naming the file.

The PoC now supports this:
`poc_reddit.py --post <id> --cookies cookies/reddit.txt`.

### Logged-in cookie (token_v2)

A later cookie export contained both `token_v2` (JWT with `sub: "user"`) and
`reddit_session`. Verified authenticated with:

```
GET https://oauth.reddit.com/api/v1/me
Authorization: Bearer <token_v2>
User-Agent: python:sosmed-poc:0.1 (by /u/anonymous)
→ 200, 67 identity keys
```

Important: `www.reddit.com/api/v1/me` returned only `{"features": ...}` even
with this valid token — use the OAuth host for verification. Some OAuth
listing endpoints still returned 403 from this IP, so the PoC keeps a
fallback chain: `oauth.reddit.com` (bearer) → `old.reddit.com` (cookies) →
`www.reddit.com` (cookies).

## Rate limits

- Anonymous REST: roughly 100 queries per minute per IP, strictly enforced
  under load.
- OAuth: higher and more predictable limits, per client id.
- gallery-dl sets `request_interval = 0.6` seconds for Reddit by default.

## Failure modes

- JSON decode error with 403 → Reddit wants authentication.
- `url` points to a deleted image → no media; check `media_metadata` and
  preview fields for alternatives.
- GIF URLs with `.gifv` → swap the extension to `.mp4`.
- Gallery items missing `media_metadata` → the post data was truncated;
  re-fetch with `raw_json=1`.
