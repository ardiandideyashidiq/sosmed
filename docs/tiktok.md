# TikTok

Engines: **yt-dlp** (`yt_dlp/extractor/tiktok.py`) or a self-hosted scraper
such as **Evil0ctal/Douyin_TikTok_Download_API**.

## Where the media comes from

TikTok's public web app embeds the whole API response in the video page.
yt-dlp reads one of two script blobs:

```
<script id="SIGI_STATE"> ... </script>
<script id="sigi-persisted-data"> ... </script>
<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"> ... </script>
```

Paths into the data:

- `SIGI_STATE` → `ItemModule[<video_id>]`
- `__UNIVERSAL_DATA_FOR_REHYDRATION__` →
  `__DEFAULT_SCOPE__["webapp.video-detail"].itemInfo.itemStruct`

When the page is not enough, yt-dlp calls the frontend API
(`_call_api_impl`, e.g. `/api/post/detail/?aweme_id=<id>`) using a guest
session. It sets browser-like headers and cookies such as `odin_tt`, and
uses `impersonate=True` for TLS fingerprinting.

Guest identity cookies/tokens you will encounter:

| Name | Purpose |
| --- | --- |
| `ttwid` | device/visitor identity |
| `msToken` | anti-bot token minted by the frontend |
| `verifyFp` / `s_v_web_id` | verification fingerprint |
| `odin_tt` | device token used by yt-dlp's API calls |

Real deployments maintain a **self-healing identity pool** because these
expire and get flagged. The PoC in `/tmp/opencode/sosmed-poc/poc_tiktok.py`
uses one fresh guest identity per request, which is fine for low volume.

## Media types

| Media | Source field |
| --- | --- |
| Clean video (no watermark) | `video.playAddr` — a string, or an object with `url` / `urlList` |
| Higher quality renditions | `video.bitrateInfo[].PlayAddr.UrlList[]` (also `UrlKey` for codec/resolution info) |
| Watermarked video | `video.downloadAddr` — yt-dlp labels it `format_note: "watermarked"` and lowers its preference |
| Slideshow / image post | `imagePost.images[]` → `imageList[].imageURL.urlList[]` |
| Cover / thumbnail | `video.cover`, `video.originCover`, `video.aiDynamicCover` |
| Music / audio | `music` object (`playUrl` for previews); separate audio URLs may be exposed via `video.bitrateInfo` |
| Author avatar | `author.avatarLarger` / `avatarThumb` |

A bytevc2 (ByteDance H.266/VVC) rendition appears in `bitrateInfo` and is
currently unplayable by common players; yt-dlp marks it
`format_note: "UNPLAYABLE"`.

**Watermark detail:** `playAddr` is the source rendition the platform itself
publishes — it is clean without any post-processing. `downloadAddr` is the
watermarked version meant for the in-app "save" button. Choosing the right
field is what "no-watermark downloaders" actually do.

## Auth / cookies

| Content | Auth |
| --- | --- |
| Public video | no login, but a valid guest identity is effectively required |
| Region-blocked / age-restricted | cookies from a logged-in account, sometimes a proxy in the right region |
| Private / friends-only | logged-in cookies |
| High-volume scraping | rotating guest identities + proxies; logged-in accounts get banned faster |

The WAF is aggressive: this environment received a **Slardar** JS challenge
page instead of the SSR payload. When that happens no amount of parsing
helps — you need a different IP, a real browser session or a proxy.

## Example

```bash
yt-dlp -f "best[ext=mp4]/best" "https://www.tiktok.com/@user/video/<id>"
yt-dlp --cookies-from-browser chrome "https://www.tiktok.com/@user/video/<id>"
```

```python
# What the extractor effectively does:
item = state["__DEFAULT_SCOPE__"]["webapp.video-detail"]["itemInfo"]["itemStruct"]
clean_url = item["video"]["playAddr"]        # no watermark
watermarked_url = item["video"]["downloadAddr"]
```

## Validated fallback (2026-11-22)

Direct TikTok pages from this IP return a 1.4 KB Slardar WAF challenge, so
the SSR payload cannot be read. A public third-party resolver works and
returns clean and HD play URLs:

```
GET https://www.tikwm.com/api/?url=<tiktok_url>&hd=1
→ data.play      (clean source URL)
→ data.hdplay    (HD source URL)
→ data.wmplay    (watermarked)
```

A 3.3 MB MP4 was downloaded successfully from `data.play`. Trade-off: this
sends the target URL to an external service, so gate it behind an opt-in
flag and never use it for private/authenticated content.

## Failure modes

- HTML is a WAF/verification challenge → rotate IP/identity or use a browser.
- No `ItemModule` and no `webapp.video-detail` → page shape changed or the id is wrong.
- `playAddr` URL returns 403 → send `Referer: https://www.tiktok.com/` and a
  browser UA; CDN URLs also expire quickly.
- Slideshow posts have no `video.playAddr` — read `imagePost.images` instead.
