# X / Twitter

Engines: **gallery-dl** for media, **twitter-scraper** (Go) / **twmd** for
account-level enumeration. No official API is needed for public media.

## Three access paths

### 1. Syndication endpoint (simplest, no auth)

```
GET https://cdn.syndication.twimg.com/tweet-result?id=<tweet_id>&lang=en&token=<any-value>
```

**Validated 2026-11-22:** the `token` parameter is required in practice.
Without it the endpoint returns `{}` even for a valid tweet; with a non-empty
value (e.g. `token=abc123`) it returns the full JSON including `mediaDetails`.

This is the backend behind X's own embedded widgets. The response contains:

- `text`, `author.screen_name`, timestamps
- `mediaDetails[]`:
  - photos → `media_url_https`
  - videos/GIFs → `video_info.variants[]` with `content_type: video/mp4`
    and `bitrate`; pick the highest bitrate
- `photos[]` as an alternative photo list

No token, no cookie. Downside: some tweets (especially old ones) return an
empty object, and it is not a full timeline API.

### 2. Guest-token GraphQL (twitter-scraper, twmd)

The web frontend uses its own private API:

1. `POST https://api.twitter.com/1.1/guest/activate.json`
   with `Authorization: Bearer <public frontend bearer token>`
   → returns `guest_token`.
2. `GET https://api.twitter.com/graphql/<operationId>/TweetDetail`
   with header `x-guest-token: <token>` and a `variables` JSON containing
   `focalTweetId`, `count`, cursors, etc.
3. Walk the nested timeline instructions to find tweet objects, then read
   `extended_entities.media[]` → `media_info.video_info.variants[].url` or
   `media_url_https`.

The bearer token and operation ids are embedded in X's frontend JS and
rotate over time. A 401 from the guest-token POST usually means the baked-in
bearer is stale — refresh it from the current frontend bundle. The PoC
supports `X_BEARER=...` for exactly this.

### 3. Logged-in cookies

`auth_token` + `ct0` (the CSRF token) from a browser session unlock NSFW
content, private accounts, bookmarks, full timelines and search.
`twitter-scraper` calls `IsLoggedIn()` after setting them; twmd stores them
in `twmd_cookies.json`.

## Media types

| Media | Source |
| --- | --- |
| Photo | `media_url_https`, optionally with `?format=jpg&name=orig` for original quality |
| MP4 video | `video_info.variants[]` filtered on `content_type == "video/mp4"`, choose max `bitrate` |
| HLS video | same variants, `content_type == "application/x-mpegURL"`; needs ffmpeg to mux |
| GIF | exposed as an MP4 variant in `video_info` |
| Card image | `card.legacy.binding_values` / `entities.media` for link preview images |
| Quote tweet media | nested quoted tweet object must be traversed separately |
| Avatar / banner | `profile_image_url_https`, `profile_banner_url` (replace `_normal` with `_orig`) |
| Spaces / audio | no general download path in these tools; live audio is not a static media URL |

## Auth matrix

| Content | Auth |
| --- | --- |
| Public single tweet with media | none — syndication works |
| Public profile timeline | guest token, or none via syndication-like endpoints |
| NSFW / sensitive tweets | logged-in cookies (`auth_token` + `ct0`) |
| Private / protected accounts | logged-in cookies with access |
| Bookmarks, likes, DMs | logged-in cookies |
| Large-scale search / crawl | multiple accounts + proxies |

Obtaining cookies: log in at `x.com`, open DevTools → Application → Storage →
Cookies, copy `auth_token` and `ct0`. Never use a primary account: X may
suspend accounts used by scrapers.

## Rate limits

- twitter-scraper documents ~1 request per 1.5 s per account and ~150
  requests per 15 min per endpoint.
- Some endpoints allow ~180 requests with an "open account", but account
  creation is now limited to one per IP per month.
- Fetching more than ~500–600 tweets from one profile in a run typically
  hits a wall.

## Failure modes

- `guest_token` POST 401 → stale bearer token; refresh from frontend JS.
- GraphQL returns no media → operation id or variables shape changed.
- Syndication returns `{}` → tweet has no syndicated media or is too old.
- `429` / empty timeline → rate limit; back off, rotate account or proxy.
- Cookies stop working → X invalidated the session; re-login and get new
  `auth_token`/`ct0`.
