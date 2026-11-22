# YouTube

Engine: **yt-dlp** (`yt_dlp/extractor/youtube.py`).

## Where the media comes from

1. Resolve the URL to a video id with `YouTubeIE` regexes (`watch?v=`,
   `youtu.be/`, `/shorts/`, `/embed/`, `/live/`).
2. Request the watch page (or an InnerTube player API endpoint) and read the
   inline `ytInitialPlayerResponse` JSON.
3. `videoDetails` gives title/duration/channel; `playabilityStatus` tells you
   whether the video is actually available.
4. `streamingData` contains:
   - `formats` — **progressive** renditions (video + audio in one file),
     e.g. itag 18 at 360p.
   - `adaptiveFormats` — **DASH** renditions: video-only and audio-only
     streams, including high resolutions (1080p/2160p) and multiple codecs
     (avc1, vp9, av01).
5. For livestreams, `streamingData.hlsManifestUrl` / DASH manifests replace
   the fixed format list.
6. **Validated 2026-11-22:** on a real NASA video the watch page contained
   `playabilityStatus: OK` and 114 adaptive formats, but **none had a `url` or
   `signatureCipher`** — only metadata (`itag`, `mimeType`, `bitrate`,
   `contentLength`). The actual signed URLs now come from a separate InnerTube
   `player` API call, which yt-dlp performs. Treat the watch page as metadata
   only.
7. Download the chosen URL with `Referer: https://www.youtube.com/`. For
   adaptive formats, download the best video and best audio separately and
   mux with ffmpeg.

## Extra media types

| Type | Source |
| --- | --- |
| Thumbnails | `i.ytimg.com/vi/<id>/maxresdefault.jpg` and the `thumbnail` / `thumbnails` fields in the player response |
| Subtitles / auto-captions | `captions.playerCaptionsTracklistRenderer.captionTracks[].baseUrl` (XML/VTT); yt-dlp converts to the requested format |
| Storyboards | `storyboards` field (sprite sheets of frames) |
| Chapters | `microformat.playerMicroformatRenderer` / description timestamps |
| Audio only | pick the best `audioOnly` adaptive format, or `-x --audio-format mp3` |
| SponsorBlock segments | separate API, used to cut segments, not to obtain media |

## The signatureCipher problem

In practice YouTube often returns formats **without** a plain `url`, only a
`signatureCipher` containing `s` and `sp`. The signed URL is produced by JS
served from YouTube's player; yt-dlp ships a JS interpreter that runs that
function and also patches the `n` throttling parameter.

This is the main reason to use yt-dlp rather than a hand-written parser. The
PoC in `/tmp/opencode/sosmed-poc/poc_youtube.py` demonstrates the raw
extraction and delegates cipher solving to yt-dlp when needed.

```bash
yt-dlp -f "bv*[height<=1080]+ba/b" -o "%(id)s.%(ext)s" "<url>"
yt-dlp -f "bestaudio" -x --audio-format mp3 "<url>"
yt-dlp --list-subs "<url>"
```

```python
import yt_dlp

opts = {
    "format": "best[ext=mp4]/best",
    "outtmpl": "out/%(id)s.%(ext)s",
    "writesubtitles": True,
    "writeinfojson": True,
}
with yt_dlp.YoutubeDL(opts) as ydl:
    info = ydl.extract_info(url, download=True)
```

## Auth / cookies

| Content | Auth |
| --- | --- |
| Public videos, shorts, playlists | none |
| Age-restricted | cookies (browser login) |
| Private / unlisted-with-restriction | cookies from an account with access |
| Members-only / paid | cookies from a member account |
| Some InnerTube clients | visitor data / PO token; yt-dlp handles this internally |

Ways to pass cookies:

```bash
yt-dlp --cookies-from-browser chrome "<url>"     # reads Chrome's cookie store
yt-dlp --cookies cookies.txt "<url>"             # Netscape-format cookie file
```

```python
opts = {"cookiesfrombrowser": ("chrome",)}        # or {"cookiefile": "cookies.txt"}
```

Note: `--cookies-from-browser` can fail while Chrome is running on some OSes;
a Netscape cookie file exported from a browser extension is more portable.

## Failure modes

- `playabilityStatus != OK` → bot check, consent screen, region block or
  age gate. Cookies or a different `player_client` usually fix it.
- All formats `signatureCipher`'d → normal; yt-dlp solves them.
- `HTTP 429` → too many requests; use `--sleep-requests`, fewer formats, or a
  proxy.
- DASH chosen without ffmpeg → you get separate video/audio files; install
  ffmpeg or pick a progressive format.
