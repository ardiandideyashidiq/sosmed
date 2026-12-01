# sosmed

Library + bot (rencana) untuk mengunduh media dari Facebook, YouTube,
TikTok, Instagram, Reddit dan X.

## Library

```bash
uv sync
uv run sosmed --help
uv run sosmed "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
```

CLI memakai **rich-click** (help/error panel) dan **rich** (Panel + Table untuk
hasil). Log juga dirender lewat `RichHandler` di stderr; file log tetap JSON.
yt-dlp tidak dipakai dan sudah dihapus dari dependency.

```python
from sosmed import configure, Settings, MediaRequest, fetch_media, fetch_media_async, shutdown

configure(Settings(verbose=True))          # Loguru DEBUG by default
result = fetch_media(MediaRequest(url="https://..."))   # blocking
# atau: result = await fetch_media_async(MediaRequest(url="https://..."))

for item in result.items:
    print(item.kind, item.path, item.size)
await shutdown()
```

- `MediaRequest.allow_third_party=True` mengizinkan resolver fallback TikTok
  (default mati).
- YouTube memilih kualitas tertinggi dari `adaptiveFormats` (resolusi & bitrate
  terbaik, merge video+audio ke `.mp4` dengan `ffmpeg`), dengan fallback ke
  format progresif dan multi-client InnerTube (`ANDROID` → `IOS_PRODUCER` → `IOS`).
- `MediaRequest.want="audio"` (atau URL `music.youtube.com`) mengekstrak audio
  Opus (`.opus`) dari YouTube/YouTube Music dengan fallback progresif + `ffmpeg`.
- Proxy mendukung HTTP/HTTPS/SOCKS serta bridge pure-Python untuk
  `trojan://` dan `vless://` (WebSocket + TLS) lewat `SOSMED_PROXY` (atau
  `HTTPS_PROXY`).
- Cookie dibaca dari `SOSMED_COOKIE_DIR` (default `cookies/`, sudah
  di-gitignore), mis. `cookies/reddit.txt`, `cookies/facebook.txt`,
  `cookies/instagram.txt`, `cookies/tiktok.txt`.
- Untuk menyimpan cookie terenkripsi di GitHub dengan satu password:
  - `uv run sosmed --lock-cookies` (mengenkripsi `cookies/` → `cookies.enc`
    memakai `Scrypt` + `Fernet`).
  - `uv run sosmed --unlock-cookies` (dekripsi satu kali `cookies.enc` →
    `cookies/`).
- Transport HTTP async-native memakai **httpx[http2]** untuk API/JSON,
  ekspansi shortlink, dan streaming download CDN, serta **curl-cffi**
  (`AsyncSession`, `impersonate="firefox"`) dengan streaming early-abort
  untuk halaman SSR yang butuh TLS fingerprint browser.
- Link yang sudah di-resolve di-cache di memori + disk (`LinkCache`, TTL 15
  menit via `SOSMED_LINK_CACHE_TTL`) sehingga permintaan ulang / `dry_run`
  berjalan dalam < 1 ms.

Dokumentasi lengkap: [`docs/README.md`](docs/README.md),
[`docs/custom-engine.md`](docs/custom-engine.md),
[`docs/recon-report.md`](docs/recon-report.md).

## Bot Telegram (fase 5)

Bisa pakai `.env` (disalin dari `.env.example`) — dimuat otomatis oleh
`sosmed` dan `sosmed-bot`. Nilai environment asli tetap menang atas `.env`.

```bash
cp .env.example .env
# edit .env, lalu:
uv run sosmed-bot

# atau tanpa file:
export BOT_TOKEN="123:abc"
export SOSMED_ADMIN_IDS="123456789"                 # opsional, admin perintah
export SOSMED_ALLOWED_CHAT_IDS="-100123,-100456"    # opsional, allowlist awal
uv run sosmed-bot
```

Perilaku:

- Kirim/forward link Facebook, YouTube/YouTube Music, TikTok, Instagram, Reddit,
  atau X (termasuk domain mirror seperti `kkinstagram.com`, `ddinstagram.com`,
  `vxtiktok.com`, `rxddit.com`, `vxreddit.com`, `fxtwitter.com`, `vxtwitter.com`,
  `fixupx.com`, `fixvx.com`) di DM atau grup yang diizinkan → bot mengunduh,
  menampilkan progress bar dengan edit pesan yang di-throttle (~3 detik / 10%),
  lalu mengupload (`send_photo`, `send_video`, `send_audio`, atau media group).
  Link non-post X seperti `/i/trending/...` diabaikan otomatis.
- Beberapa link dalam satu pesan diproses semua secara berurutan.
- Caption post (dari platform) dipasang sebagai caption Telegram, dengan
  **entity `text_link`** ke URL post asli (bukan URL CDN) memakai
  `Text` + `TextLink` + `as_caption_kwargs()` dari aiogram. Tanpa caption,
  tetap ada link "Buka post asli". Panjang dipotong aman di bawah batas 1024
  UTF-16 Telegram.
- Facebook Marketplace (`/marketplace/item/<id>/`) dan carousel Instagram
  (`/p/<id>/`) didukung: semua media + judul/caption dijadikan satu kiriman.
- Hasil di-cache di disk (default `$XDG_CACHE_HOME/sosmed`, TTL 1 jam):
  kunci = URL kanonik (tanpa parameter tracking) + fingerprint cookie.
  `SOSMED_CACHE=0` mematikan, `SOSMED_CACHE_TTL=<detik>` mengatur TTL.
- Batas download & upload/leech default **2 GiB** (`SOSMED_MAX_BYTES` dan
  `SOSMED_MAX_UPLOAD_BYTES`). Untuk mengirim file > 50 MB di Telegram,
  arahkan `SOSMED_BOT_API_URL` ke Local Telegram Bot API server; file di atas
  batas akan dilewati dengan peringatan ukuran.
- File sementara dibuat di `TemporaryDirectory` dan dihapus setelah upload.

Di grup, bot hanya merespons pesan teks/caption dari user (bukan bot lain,
bukan perintah `/`) dan hanya jika chat-id ada di `SOSMED_ALLOWED_CHAT_IDS`
atau didaftarkan admin:

- `/allowgroup` — daftarkan grup saat ini (admin, di grup)
- `/denygroup` — hapus grup saat ini (admin, di grup)
- `/groups` — lihat daftar (admin)

Daftar grup tersimpan sebagai JSON di
`$XDG_CONFIG_HOME/sosmed/allowed_chats.json` (default `~/.config/sosmed/`).
Perubahan dibaca langsung oleh handler; tidak perlu restart.

Env lain: `SOSMED_COOKIE_DIR`, `SOSMED_OUT_DIR`, `SOSMED_LOG_DIR`,
`SOSMED_CACHE_DIR`, `SOSMED_LINK_CACHE_TTL`, `SOSMED_CONNECT_TIMEOUT`,
`SOSMED_RESOLVE_TIMEOUT`, `SOSMED_MAX_BYTES`, `SOSMED_MAX_UPLOAD_BYTES`,
`SOSMED_PROXY`, `SOSMED_BOT_API_URL`, `SOSMED_ALLOW_THIRD_PARTY=1` (fallback
TikTok), `SOSMED_BOT_TOKEN` (alternatif `BOT_TOKEN`).

## Docker (background)

`Dockerfile` memakai multi-stage build (Python 3.15 + `uv` + `ffmpeg`), sehingga
update kode di `src/` tetap memakai layer cache dependency selama
`pyproject.toml` dan `uv.lock` tidak berubah.

```bash
cp .env.example .env
# isi BOT_TOKEN (dan opsi lain di .env)
docker compose up -d --build
```

Untuk mengaktifkan Local Telegram Bot API server (upload hingga 2 GB), isi
`TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, dan
`SOSMED_BOT_API_URL=http://telegram-bot-api:8081` di `.env`, lalu **wajib**
sertakan `--profile local-api`:

```bash
docker compose --profile local-api up -d --build
```

Update repo & restart container:

```bash
git pull
docker compose --profile local-api up -d --build   # atau tanpa --profile jika tidak pakai local-api
docker compose logs -f --tail=50 sosmed-bot
```

## Test

```bash
uv run pytest -q
uv run ruff check src tests
```
