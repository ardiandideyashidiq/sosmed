# Facebook

Engine: **yt-dlp** (`yt_dlp/extractor/facebook.py`), with a raw
field-inspection mode in the PoC.

## Where the media comes from

Facebook almost never serves a clean JSON API to anonymous clients. yt-dlp
therefore reads several different embedded data sources from the page and
takes whichever contains playable URLs:

1. **Relay prefetched data** in `<script data-sjs>` / `ScheduledServerJS`
   blocks. Searched for keys like `dash_manifest`, `playable_url`,
   `playable_url_quality_hd`, and walked through `video`, `event`, `nodes`,
   `node`, `mediaset`.
2. **JSMODS / bigPipe** payloads: `bigPipe.onPageletArrive({...})` for
   supported pagelets, converted from JS to JSON.
3. **GraphQL responses** embedded in the HTML. Reels are found via
   `creation_story.short_form_video_context.playback_video`.
4. **Legacy `videoDeliveryLegacyFields`** (or the video object itself), which
   carries the classic progressive fields:

   | Field | Meaning |
   | --- | --- |
   | `playable_url` | SD progressive mp4 |
   | `playable_url_quality_hd` | HD progressive mp4 |
   | `playable_url_dash` | DASH manifest URL (`.mpd`) |
   | `browser_native_hd_url` | HD progressive variant |
   | `browser_native_sd_url` | SD progressive variant |
   | `progressive_urls[].progressive_url` | list of progressive renditions with quality metadata |
   | `dash_manifest` | DASH manifest, expanded into individual formats |

5. For DASH manifests, yt-dlp parses the MPD into per-resolution formats,
   then downloads and muxes with ffmpeg.

Supported URL shapes include `/watch/?v=<id>`, `/<page>/videos/<id>/`,
`/reel/<id>/`, `/photo.php?fbid=<id>`, permalink and `video.php` links.

## Media types

| Media | How it is obtained |
| --- | --- |
| Public video | one of the progressive fields above, or DASH |
| Reel | GraphQL `creation_story...playback_video`, then the same progressive/DASH fields |
| Photo | photo page embeds a direct CDN `image` URL; album photos come from the photo/GraphQL edges |
| Album photos | enumerate photo nodes in the page's Relay/GraphQL data, then download each image URL |
| Thumbnail | embedded `thumbnailUrl` / `picture` fields |
| Live video | DASH/HLS manifest rather than a fixed mp4 |

The PoC's `--peek` mode prints the raw `playable_url*` values found in a
page, which is useful for diagnosing a new page layout:

```bash
python3 /tmp/opencode/sosmed-poc/poc_facebook.py "<public video url>" --peek
```

## Validated behaviour (2026-11-22)

Two real public posts (a page post and a group share link) returned 200 HTML
with `og:image` but **no `playable_url*` or `browser_native_*` fields** — both
were photo posts. The `og:image` CDN URL downloaded without cookies (49 KB
JPEG). The group share link redirected to
`/groups/sukimemes/permalink/29366558982956771/` and its video is behind a
login wall.

Rule of thumb: if the anonymous HTML has no playable URL fields, check
`og:type` and `og:image` first — it is probably a photo, and yt-dlp's
"Cannot parse data" error is expected, not a bug.

### Video share link — validated end-to-end

`https://www.facebook.com/share/v/1cS2NwnkUa/` redirected to
`/reel/2200253317508263/`, then to `m.facebook.com/watch/?v=...`.
The anonymous page contained **6 `browser_native_hd_url` and 6
`browser_native_sd_url` values** — not all belong to the requested video;
the rest are recommendations/reels embedded in the page. yt-dlp correctly
selected the one tied to video id `2200253317508263` (its `hd` format), and
the 720×1280 / 179.7 s / 27.4 MB progressive MP4 downloaded successfully with
no cookies.

Engine implication: a naive "first `browser_native_hd_url` match" regex is
unsafe. A hand-written resolver must correlate the URL with the target video
id (via the surrounding Relay/`__bbox` object, the `efg` query parameter, or
the canonical URL) — otherwise yt-dlp remains the safer default for video.

### Reel + cookie file — validated

`https://www.facebook.com/reel/1019848074347659` (uploader "Elveena Aly",
7.685 s) was parsed and downloaded via yt-dlp: **720×1280 H.264, 707.963 byte
progressive MP4**, using the `hd` format. The supplied
`cookies/facebook.txt` contained only `c_user`, `dpr`, `presence`, `wd` — no
`xs` session secret — and the reel worked **identically without it**, so this
public reel needs no authentication. The raw page did expose
`progressive_url` fields, but again several belong to other reels on the page.

`poc_facebook.py` now accepts `--cookies <netscape-file>` for both `--peek`
and the yt-dlp download path.

The cookie file was later refreshed and is now a genuine logged-in session
(`c_user`, `xs`, `fr`, `datr`, `sb`, `presence`, ...). Verified with cookie
jar only: `/settings` → 200 with logout markers and no login form; `/me` →
302 to the account's profile URL. So `--cookies cookies/facebook.txt` is now
usable for login-gated Facebook content as well.

## Auth / cookies

| Content | Auth |
| --- | --- |
| Public page/post video and photos | none |
| Public videos on some IPs | none, but Facebook may show a login wall; cookies fix it |
| Private groups, private profiles, stories | logged-in cookies |
| Some reels / age-restricted | cookies |

```bash
yt-dlp --cookies-from-browser chrome "<url>"
yt-dlp --cookies cookies.txt "<url>"
```

```python
with yt_dlp.YoutubeDL({"cookiesfrombrowser": ("chrome",)}) as ydl:
    ydl.download([url])
```

`--cookies-from-browser` reads the `session`-style cookies from the browser
profile. A Netscape `cookies.txt` is the safer choice for a server/bot.

## Failure modes

- HTML contains only a login/consent page → cookies required.
- `playable_url` present but 403 on download → the CDN URL is tied to a
  session/Referer; retry with cookies and `--referer`.
- Reel URL returns no formats → GraphQL payload shape changed; check the
  `creation_story` path.
- Very long videos → prefer DASH + ffmpeg over the SD progressive URL.
