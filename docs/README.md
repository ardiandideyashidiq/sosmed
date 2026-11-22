# How `sosmed` media downloading works

This folder documents, per platform, **which endpoint actually serves the
bytes**, **which media types are available**, and **when a cookie or login is
required**. It is based on reading the upstream sources (yt-dlp,
gallery-dl, instaloader, bulk-downloader-for-reddit,
Douyin_TikTok_Download_API, twitter-scraper) on 2026-11-22.

> Social platforms change these endpoints constantly. Treat field names,
> GraphQL document ids and bearer tokens as **perishable**. When something
> breaks, the first thing to check is whether the embedded payload shape
> changed, not whether the download logic did.

## Quick matrix

| Platform | Media types | No-auth path | What needs auth | Recommended engine |
| --- | --- | --- | --- | --- |
| [YouTube](youtube.md) | video (progressive/Adaptive DASH/HLS), audio-only, thumbnails, subtitles, storyboards | watch page `ytInitialPlayerResponse` | age-gated, private, members-only → browser cookies | `yt-dlp` |
| [Facebook](facebook.md) | video, reel, photo, album photo, thumbnail | embedded `playable_url*` / `browser_native_*` / `progressive_urls` | login walls, private groups, stories → cookies | `yt-dlp` |
| [Instagram](instagram.md) | image, video, carousel/sidecar, reel, story, highlight, profile pic | profile HTML embedded GraphQL (`__bbox`) | private profiles, stories, highlights, full metadata → `sessionid` cookie | `instaloader` for profiles, `yt-dlp` for single posts |
| [TikTok](tiktok.md) | video (clean `playAddr`, watermarked `downloadAddr`), slideshow images, music, cover | SSR `SIGI_STATE` / `__UNIVERSAL_DATA_FOR_REHYDRATION__` + guest identity | age/private/region-locked, WAF → cookies + proxy | `yt-dlp` or `Douyin_TikTok_Download_API` |
| [Reddit](reddit.md) | `i.redd.it` images, galleries, reddit video (DASH/HLS/fallback), GIFs, external links | public `/.json` REST | private subs, saved/history, NSFW, rate limits → OAuth/PRAW | `gallery-dl` / `bdfr` |
| [X / Twitter](x.md) | photos, MP4/HLS video, GIFs, card images | syndication `tweet-result` or guest-token GraphQL | NSFW, private, bookmarks, full profiles → `auth_token` + `ct0` | `gallery-dl` / `twitter-scraper` |

## The five recurring patterns

Almost every downloader in this space is a variation on these:

1. **Fetch an HTML page as a browser.** TLS fingerprint, `User-Agent`,
   `Accept-Language` and sometimes an anonymous session cookie are enough to
   avoid the first bot-detection layer. This repo uses `curl-cffi` with
   `impersonate="chrome"`.
2. **Find the embedded state blob.** YouTube has `ytInitialPlayerResponse`,
   TikTok has `SIGI_STATE` / `__UNIVERSAL_DATA_FOR_REHYDRATION__`,
   Instagram has `<script type="application/json">` blocks containing
   `__bbox.result.data`, Facebook has Relay/JSMODS data.
3. **Or call the private JSON endpoint the site's own frontend uses.**
   Reddit `/.json`, Instagram web API, X syndication/GraphQL, TikTok
   `/api/post/detail/`.
4. **Extract direct media URLs** from that JSON: image candidates, video
   variants, DASH/HLS manifests, or a CDN `playAddr`.
5. **GET the CDN URL** with the right `Referer` / `Origin`, stream it to disk,
   and optionally mux separate video+audio with ffmpeg.

The hard part is not step 5. It is keeping steps 1-4 working as the platforms
rotate endpoints, tokens and signatures.

## Media type vocabulary

| Term | Meaning | Typical source field |
| --- | --- | --- |
| progressive | one file containing video **and** audio | YouTube `formats` (itag 18), Facebook `playable_url` |
| adaptive / DASH | separate video-only and audio-only streams | `adaptiveFormats`, `dash_manifest`, `dash_url` |
| HLS | `.m3u8` playlist of segments | `hlsUrl`, `hls_url`, livestreams |
| fallback | a single ready-made mp4 alongside DASH/HLS | Reddit `reddit_video.fallback_url` |
| sidecar / carousel | multiple photos/videos in one post | IG `carousel_media`, Reddit `gallery_data` + `media_metadata` |
| clean / source | original upload without watermark | TikTok `playAddr` |
| watermarked | platform-branded rendition | TikTok `downloadAddr` |

## Auth tiers

See [auth-and-cookies.md](auth-and-cookies.md) for the full breakdown. Short
version:

- **Tier 0 — anonymous:** YouTube public, Facebook public posts, Instagram
  public profile HTML, TikTok public video, Reddit public subreddits, X
  syndication.
- **Tier 1 — guest/app token:** X guest token, TikTok `ttwid`/`msToken`,
  Instagram public `x-ig-app-id`. Not a login, but still a credential that
  expires.
- **Tier 2 — logged-in cookies:** age-gated YouTube, private IG, NSFW X,
  Facebook groups, TikTok restricted content.
- **Tier 3 — OAuth/client credentials:** Reddit private subs and saved items
  (PRAW), large-scale X scraping.

Live validation results and the engine design are in
[recon-report.md](recon-report.md) and [custom-engine.md](custom-engine.md).

## Engine architecture in this repo

- `yt-dlp` has been removed; the repo uses an async-native dual transport:
  - **`httpx[http2]`** for JSON/API endpoints, shortlink `HEAD` expansion, and
    concurrent CDN downloads.
  - **`curl-cffi` (`AsyncSession`, `impersonate="firefox"`)** with early-abort
    streaming (`stream_until`) for TLS-fingerprinted SSR HTML pages.
- Keep cookies in `cookies/` (gitignored) or encrypted in `cookies.enc` via
  `uv run sosmed --lock-cookies` / `--unlock-cookies`.
