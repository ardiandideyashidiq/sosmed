# Benchmark Results — `sosmed`

## Environment & Baseline Metadata

- **Baseline Commit**: `74db7a378579e5e50b9b35c3895688f7c9b62c5c` (`src/sosmed/` untouched)
- **Captured At (UTC)**: `2026-11-30T10:21:34.047206+00:00`
- **Python**: `3.15.2`
- **uvloop**: `0.23.0`
- **Platform**: `Linux-7.3.4-300.fc45.x86_64-x86_64-with-glibc2.44`
- **Raw JSON Artifact**: [`benchmarks/BASELINE.json`](./BASELINE.json)

### Reproduce

```bash
# Full offline baseline suite
uv run python benchmarks/bench_sosmed.py --output benchmarks/BASELINE.json

# Fast deterministic smoke run
uv run python benchmarks/bench_sosmed.py --smoke
```

---

## Baseline Results (`HEAD` `74db7a3`)

### 1. Startup & Cookie Preload (`bench_startup`, 5 cold subprocesses)

| Probe | Median (ms) | p95 (ms) | Notes |
|---|---:|---:|---|
| `import sosmed` | 25.392 | 30.159 | Lazy `__getattr__` root |
| `import sosmed.media` | 272.874 | 289.447 | Eager transport/resolver/crypto imports |
| `configure()` (empty cookie dir) | 293.537 | 301.712 | `setup_logging` + `ResolverRegistry` + `preload_all` |
| `configure()` (6 Netscape files x 25 cookies) | 301.635 | 310.363 | Includes Netscape cookie parsing |
| Cookie preload overhead | +8.098 | — | `configure_6_cookie_files - configure_empty_cookies` |
| `python -m sosmed.cli --help` | 145.048 | 152.529 | `rich-click` help render |

### 2. HTML/JSON Parsers & Resolver Dry-Runs (`bench_parsers`, 20 iterations)

| Benchmark | Payload (bytes) | Median (ms) | p95 (ms) | Throughput (ops/s) | Bandwidth (MB/s) |
|---|---:|---:|---:|---:|---:|
| `iter_json_scripts_fb` | 4,118,937 | 9.617 | 9.696 | 103.99 | 408.45 |
| `find_blocks_fb` | 4,118,937 | 26.670 | 26.942 | 37.48 | 147.29 |
| `embedded_query_data_ig` | 1,583,489 | 7.321 | 7.408 | 136.19 | 206.27 |
| `balanced_object_tiktok_sigi` | 1,636,602 | 5.231 | 6.105 | 187.25 | 298.38 |
| `balanced_object_yt_trailing_semicolon` | 1,484,132 | 2.366 | 2.512 | 418.35 | 598.09 |
| `resolver_facebook` (dry-run) | 4,118,937 | 9.689 | 9.762 | 103.54 | 405.40 |
| `resolver_instagram` (dry-run) | 1,583,489 | 1.852 | 2.013 | 530.47 | 815.33 |
| `resolver_tiktok` (dry-run) | 1,636,602 | 5.481 | 5.885 | 177.49 | 284.75 |
| `resolver_youtube` (dry-run, cold key) | 1,484,132 | 0.011 | 0.038 | 56719.90 | 126587.91 |

### 3. Loopback Download & `MediaCache` (`bench_download_cache`, 5 iterations)

| Scenario | Payload | Download Med (ms) | Download p95 (ms) | Download (MB/s) | Cache Put Med (ms) | Cache Get Med (ms) |
|---|---:|---:|---:|---:|---:|---:|
| `single_16mib` | 16 MiB | 54.604 | 56.561 | 293.02 | 0.220 | 0.055 |
| `carousel_8x1mib` (`Semaphore(4)`) | 8 x 1 MiB | 43.260 | 47.057 | 184.93 | 0.552 | 0.130 |

### 4. Telegram Bot Queue (`bench_bot_queue`, `uvloop`, 3 iterations, 25 ms fetch + 60 ms send)

| Scenario | Links | Wall Med (ms) | Wall p95 (ms) | Throughput (links/s) | Bot Calls (send / edit / del) |
|---|---:|---:|---:|---:|---|
| `single_chat_8_links` | 8 | 697.970 | 699.253 | 11.46 | 1 / 16 / 0 |
| `concurrent_4x4_chats` | 16 (4x4) | 352.513 | 353.409 | 45.39 | 4 / 32 / 0 |

### 5. Telegram Markdown & Queue Status Formatting (`bench_formatting`, 500 iterations)

| Function | Input | Median (ms) | p95 (ms) | Throughput (ops/s) |
|---|---|---:|---:|---:|
| `caption_kwargs` | 5,737-char Markdown caption + emojis | 0.759 | 1.023 | 1260.72 |
| `text_message_kwargs` | 5,737-char Markdown caption + emojis | 2.956 | 3.010 | 337.58 |
| `build_queue_status_message` (`.as_kwargs()`) | 10 outcomes + 9 pending URLs | 0.278 | 0.293 | 3562.55 |
