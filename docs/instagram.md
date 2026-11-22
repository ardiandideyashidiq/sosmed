# Instagram

Two complementary approaches are used in the wild:

- **yt-dlp** (`yt_dlp/extractor/instagram.py`) for single posts, reels and
  small enumerations.
- **instaloader** (`instaloader/instaloader.py` + `structures.py`) for profile
  crawling, stories and metadata archiving.

## Where the media comes from

### 1. Current instaloader approach: parse the profile page

The old anonymous API call:

```
GET https://www.instagram.com/api/v1/users/web_profile_info/?username=<user>
x-ig-app-id: 936619743392459
```

is now frequently 400/401/429 and returns an HTML "not-logged-in" page.
Current instaloader instead does:

1. `GET https://www.instagram.com/<username>/` as a logged-out visitor.
2. Read every `<script type="application/json">` block.
3. Recursively collect `__bbox.result.data` objects.
4. Merge the `xig_user_by_username` object → `pk`, `polaris_ordered_timeline_connection.edges[].node`.
5. Each timeline node is a **Polaris** media object with `code`,
   `media_type`, `pk`, `user`, `caption`, `display_uri`, and sometimes
   `carousel_media_count`.

Important: the *embedded* timeline nodes are **previews**. They contain
`display_uri` (a small image URL) but not the full video rendition fields.
For full metadata instaloader issues a GraphQL query with a `doc_id` and
normalizes the result via `_normalize_post_data()` into legacy fields:

| Normalized field | Meaning |
| --- | --- |
| `shortcode` / `code` | post shortcode |
| `video_versions[].url` | video renditions (pick largest width/height) |
| `image_versions2.candidates[].url` | image renditions |
| `display_url` / `display_uri` | fallback single image |
| `carousel_media[]` | album items |
| `edge_sidecar_to_children` | legacy album representation |
| `edge_media_to_caption` | caption text |
| `taken_at_timestamp`, `like_count`, `comment_count` | metadata |

yt-dlp's Instagram extractor reads the same `video_versions`,
`image_versions2.candidates` and `display_url` fields from its own embedded
JSON / GraphQL / iPhone-app responses.

### 2. Numeric media id from a shortcode

Instagram shortcodes encode the numeric media id with the alphabet
`ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_`:

```python
ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"

def shortcode_to_media_id(code: str) -> int:
    value = 0
    for char in code:
        value = value * 64 + ALPHABET.index(char)
    return value
```

The resulting id is used by the older
`GET /api/v1/media/<id>/info/` endpoint. That endpoint is a fallback — page
embedding is more reliable.

## Media types

| Media | Field / source |
| --- | --- |
| Single image | `image_versions2.candidates[]`, `display_url`, or preview `display_uri` |
| Single video | `video_versions[]` (highest resolution), `video_url` |
| Carousel / sidecar | `carousel_media[]` or `edge_sidecar_to_children.edges[].node`; each item has its own image/video fields |
| Reel / IGTV | exposed as a video post; yt-dlp `InstagramReelIE` / `IGTVIE` |
| Story | requires an authenticated session; `media/<id>/info/` or story API |
| Highlight | requires auth; enumerate highlight reels then their media |
| Profile picture | `profile_pic_url` / `profile_pic_url_hd` / `profile_pic_url_no_iphone` |
| Thumbnail | first `image_versions2` candidate or `display_url` |

## Validated behaviour (2026-11-22)

`https://www.instagram.com/nasa/` returned 833 KB of HTML with 21 `__bbox`
blocks, 2 `xig_user_by_username` objects and 12 `display_uri` values. The
path `__bbox.result.data.xig_user_by_username.polaris_ordered_timeline_connection.edges[0].node.display_uri`
resolved to shortcode `Df-NlR0PjmN` and a 137 KB JPEG downloaded without
cookies. As expected, these embedded nodes are previews — no
`video_versions` were present.

## Auth / cookies

| Content | Auth |
| --- | --- |
| Public profile first page (embedded previews) | none |
| Public single post / reel | none (yt-dlp reads embedded data) |
| Full-resolution media via GraphQL | anonymous page data often enough; some queries require login |
| Private profiles | logged-in cookies (`sessionid`) |
| Stories, highlights, close friends | logged-in cookies |
| Saved posts, followers list, deep pagination | logged-in cookies |

Headers used by anonymous web calls:

```
x-ig-app-id: 936619743392459
Referer: https://www.instagram.com/
X-IG-WWW-Claim: 0
```

A logged-in session (instaloader `--login` / `load_session`) supplies
`sessionid`, `csrftoken`, `mid`, `ig_did`, etc. yt-dlp consumes the same
cookies via `--cookies-from-browser` or a Netscape `cookies.txt`.

```bash
yt-dlp --cookies-from-browser chrome "https://www.instagram.com/p/<shortcode>/"
instaloader --login <user> <profile>
```

## Failure modes

- `web_profile_info` 404/401/429 → expected; parse the profile HTML instead.
- Page has `__bbox` data but no `video_versions` → you are looking at a
  preview node; request the full post/GraphQL metadata.
- `429 Too Many Requests` → Instagram rate-limits hard. instaloader has a
  rate controller and `--sleep`; use it or back off.
- Media CDN URL 403 later → Instagram CDN links are short-lived; re-fetch
  the post rather than caching the URL.
