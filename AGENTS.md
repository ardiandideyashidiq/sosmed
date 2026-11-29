# AGENTS.md — sosmed

Async Python library + Telegram bot that downloads media from Facebook, YouTube, TikTok, Instagram, Reddit and X.

## Setup & commands

- Python **3.15** is required (`.python-version`, `requires-python = ">=3.15"`); use the existing `.venv` through `uv`. Don't assume a system Python.
- `uv sync` — install (dev group has pytest + ruff).
- `uv run sosmed --help` / `uv run sosmed "<url>"` — rich-click CLI smoke tester.
- `uv run sosmed-bot` — aiogram Telegram bot; needs `BOT_TOKEN` or `SOSMED_BOT_TOKEN` or it raises at startup.
- `uv run pytest -q` (79 tests, fast, no network) and `uv run ruff check src tests` (clean baseline).

## Layout & entrypoints

- Two `[project.scripts]`: `sosmed` → `src/sosmed/cli.py:main` (CLI only — the bot does **not** go through it), and `sosmed-bot` → `src/sosmed/bot/main.py:main`.
- Public API is re-exported from `src/sosmed/__init__.py` and implemented in `src/sosmed/media/api.py`. Keep `media/` free of aiogram/bot imports.
- Platform resolvers live in `src/sosmed/media/resolvers/`; `ALL_RESOLVERS` in its `__init__.py` is the ordered chain. `ResolverRegistry` filters by platform, drops resolvers whose `name` contains `fallback` unless `allow_third_party`, and applies a circuit breaker (3 failures → 300s cooldown).
- `media/transport.py` is a dual HTTP stack: `httpx[http2]` for JSON/API/CDN downloads, `curl_cffi.AsyncSession(impersonate="firefox")` for TLS-fingerprinted SSR HTML (early-abort via `stream_until`). Some docs say `chrome` — stale; code and `Settings.impersonate` use `firefox`.
- yt-dlp was deliberately removed. Don't reintroduce it.

## Lifecycle & config quirks

- Call `configure(Settings(...))` before fetching (sets up logging, registry, cookie preload) and `await shutdown()` before exit (closes pooled HTTP clients, flushes Loguru queue). Every new entrypoint must do both; CLI and bot already do.
- `fetch_media()` is a sync `asyncio.run()` wrapper; `fetch_media_async()` is native async. The bot runs on `uvloop.run(...)`.
- `.env` is loaded only at entry points via `sosmed.env.load_env()` from cwd, with real env vars winning (`override=False`). The library never loads `.env` itself.
- Cookies are Netscape-format `cookies/<platform>.txt` (gitignored). Encrypted vault `cookies.enc` is managed with `uv run sosmed --lock-cookies` / `--unlock-cookies`; password comes from a prompt or `SOSMED_VAULT_PASSWORD`. The bot auto-unlocks the vault into memory at startup when present.
- Bot group allowlist persists at `$XDG_CONFIG_HOME/sosmed/allowed_chats.json`, managed via `/allowgroup`, `/denygroup`, `/groups`.
- Ruff ignores `PLE1205` intentionally: Loguru uses `{}` str.format-style placeholders, not `%`-style.
- CLI gotcha: rich-click renames `--lock-cookies`/`--unlock-cookies`; `cli.main` reads them via `extra.get("lock_cookies")` / `extra.get("unlock_cookies")` while its params are `lock_cookies_flag` / `unlock_cookies_flag`. Update both when editing those flags.

## Tests & docs

- `tests/conftest.py` provides network-free fakes (`FakeClient`, `FakeResponse`, `sjs_block`, `json_script`, `make_ctx`). Write resolver tests against these, never live sites.
- pytest config: `pythonpath = ["src"]`, `testpaths = ["tests"]`.
- Per-platform endpoint notes are in `docs/` (start at `docs/README.md`). Endpoint field names, GraphQL ids and tokens rot; when a resolver breaks, check the embedded payload shape before touching download logic.
- Auto-commit locally (`git add` + `git commit`) after every logical change that has been tested (`uv run pytest -q` and `uv run ruff check src tests` passing).
