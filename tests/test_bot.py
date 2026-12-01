"""Bot-layer tests: no network, no real Telegram token."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from sosmed.bot.config import BotConfig
from sosmed.bot.extract import extract_links, extract_links_from_message
from sosmed.bot.messages import (
    JobOutcome,
    build_batch_summary_message,
    build_group_updated_message,
    build_help_message,
)
from sosmed.bot.progress import ProgressReporter, render_bar
from sosmed.bot.queue import DownloadQueueManager
from sosmed.bot.sender import (
    TELEGRAM_CAPTION_LIMIT,
    build_caption,
    caption_kwargs,
    send_result,
    text_message_kwargs,
)
from sosmed.bot.storage import AllowedChatsStore
from sosmed.media import MediaItem, MediaKind, MediaResult, Platform


def _config(tmp_path: Path, **kwargs: object) -> BotConfig:
    defaults = {
        "token": "123:fake",
        "admin_ids": frozenset({1}),
        "env_allowed_chat_ids": frozenset({-100}),
        "config_home": tmp_path,
    }
    defaults.update(kwargs)
    return BotConfig(**defaults)  # type: ignore[arg-type]


def test_extract_links_keeps_supported_urls_in_order() -> None:
    text = (
        "lihat https://x.com/NASA/status/2041707173428748594, "
        "https://youtu.be/dQw4w9WgXcQ dan http://example.com/no. "
        "https://x.com/NASA/status/2041707173428748594 lagi"
    )
    assert extract_links(text) == [
        "https://x.com/NASA/status/2041707173428748594",
        "https://youtu.be/dQw4w9WgXcQ",
    ]


def test_extract_links_handles_caption_and_none() -> None:
    assert extract_links(None) == []
    assert extract_links("tie") == []
    assert extract_links("https://fixupx.com/i/trending/2124531429962899551") == []
    assert extract_links("https://www.youtube.com/live/da-WFG3W9ZI") == []
    assert extract_links("https://m.youtube.com/live/da-WFG3W9ZI?si=abc") == []


def test_extract_links_supports_mirror_domains() -> None:
    text = (
        "https://rxddit.com/r/WkwkwkLand/s/MtMBJso7VJ "
        "https://fxtwitter.com/u/status/1 "
        "https://vm.tiktok.com/ZM123/ "
        "https://ddinstagram.com/reel/abc/"
    )
    assert extract_links(text) == [
        "https://rxddit.com/r/WkwkwkLand/s/MtMBJso7VJ",
        "https://fxtwitter.com/u/status/1",
        "https://vm.tiktok.com/ZM123/",
        "https://ddinstagram.com/reel/abc/",
    ]


def test_allowed_chats_store_persists(tmp_path: Path) -> None:
    config = _config(tmp_path)
    store = AllowedChatsStore(config.allowed_chats_path)
    assert store.ids() == ()

    assert store.add(-1001) is True
    assert store.add(-1001) is False
    reloaded = AllowedChatsStore(config.allowed_chats_path)
    assert reloaded.ids() == (-1001,)
    assert reloaded.contains(-1001)

    assert reloaded.remove(-1001) is True
    assert AllowedChatsStore(config.allowed_chats_path).ids() == ()


def test_allowed_chats_store_respects_env_allowlist(tmp_path: Path) -> None:
    config = _config(tmp_path, env_allowed_chat_ids=frozenset({-100}))
    store = AllowedChatsStore(config.allowed_chats_path)
    assert store.allowed(-100, config) is True
    assert store.allowed(-999, config) is False


def test_bot_config_from_env(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BOT_TOKEN", "token")
    monkeypatch.setenv("SOSMED_ADMIN_IDS", "1, 2,x")
    monkeypatch.setenv("SOSMED_ALLOWED_CHAT_IDS", "-1001,-1002")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("SOSMED_BOT_API_URL", "http://127.0.0.1:8081")

    config = BotConfig.from_env()

    assert config.token == "token"
    assert config.admin_ids == frozenset({1, 2})
    assert config.env_allowed_chat_ids == frozenset({-1001, -1002})
    assert config.allowed_chats_path == tmp_path / "sosmed" / "allowed_chats.json"
    assert config.max_upload_bytes == 2 * 1024 * 1024 * 1024
    assert config.api_url == "http://127.0.0.1:8081"


def test_render_bar() -> None:
    assert render_bar(0, 100, width=4)[0] == "░░░░"
    bar, percent = render_bar(50, 100, width=4)
    assert bar == "██░░"
    assert percent == 50
    assert render_bar(10, 0)[1] is None
    assert render_bar(200, 100)[0] == "█" * 18


def test_progress_reporter_throttles_edits(tmp_path: Path) -> None:
    edits: list[str] = []

    class FakeBot:
        async def send_message(self, **kwargs):
            return SimpleNamespace(message_id=7)

        async def edit_message_text(self, **kwargs):
            edits.append(kwargs["text"])

        async def delete_message(self, **kwargs):
            return None

    config = _config(tmp_path, progress_min_seconds=999, progress_min_percent=99)
    reporter = ProgressReporter(FakeBot(), -1, config)

    async def scenario() -> None:
        await reporter.start("test")
        await reporter.update("https://x.com/i/status/1", 1, 10)
        await reporter.update("https://x.com/i/status/1", 2, 10)
        await reporter.update("https://x.com/i/status/1", 10, 10)
        await reporter.finish()

    asyncio.run(scenario())
    assert len(edits) == 1  # only the completed update got through
    assert "100%" in edits[0]


def _fake_message(text: str, chat_id: int = -100, chat_type: str = "group"):
    return SimpleNamespace(
        text=text,
        caption=None,
        message_id=42,
        message_thread_id=None,
        from_user=SimpleNamespace(id=5, is_bot=False),
        chat=SimpleNamespace(id=chat_id, type=chat_type),
        reply=lambda _text: asyncio.sleep(0),
    )


def test_dispatcher_supplies_every_handler_dependency(tmp_path: Path) -> None:
    from inspect import signature

    from sosmed.bot.handlers import (
        allowgroup,
        denygroup,
        handle_links,
        list_groups,
        start,
    )
    from sosmed.bot.main import build_dispatcher

    config = _config(tmp_path)
    dispatcher = build_dispatcher(config, AllowedChatsStore(config.allowed_chats_path))
    available = set(dispatcher.workflow_data) | {"message", "bot"}
    for handler in (start, allowgroup, denygroup, list_groups, handle_links):
        missing = set(signature(handler).parameters) - available
        assert not missing, f"{handler.__name__} missing {missing}"


def test_group_handler_ignores_disallowed_chat(tmp_path: Path) -> None:
    from sosmed.bot import handlers

    calls: list[str] = []

    async def fake_fetch(request):
        calls.append(request.url)
        return MediaResult(platform=Platform.X, via="test")

    async def fake_send(*args, **kwargs):
        return 0, 0

    config = _config(tmp_path, env_allowed_chat_ids=frozenset())
    store = AllowedChatsStore(config.allowed_chats_path)
    queue = DownloadQueueManager(config, fetcher=fake_fetch, sender=fake_send)
    message = _fake_message("https://x.com/u/status/1")

    asyncio.run(handlers.handle_links(message, SimpleNamespace(), config, store, queue))

    assert calls == []


def test_group_handler_processes_every_link_in_allowed_chat(tmp_path: Path) -> None:
    from sosmed.bot import handlers

    media = tmp_path / "pic.jpg"
    media.write_bytes(b"x" * 10)
    calls: list[str] = []
    sent: list[int] = []

    async def fake_fetch(request):
        calls.append(request.url)
        return MediaResult(
            platform=Platform.X,
            via="test",
            items=[MediaItem(MediaKind.PHOTO, media, request.url, "image/jpeg", 10)],
        )

    async def fake_send(bot, chat_id, result, limit, **kwargs):
        sent.append(chat_id)
        return 1, 0

    class FakeBot:
        async def send_message(self, **kwargs):
            return SimpleNamespace(message_id=7)

        async def edit_message_text(self, **kwargs):
            return None

        async def delete_message(self, **kwargs):
            return None

    config = _config(tmp_path, env_allowed_chat_ids=frozenset({-100}))
    store = AllowedChatsStore(config.allowed_chats_path)
    queue = DownloadQueueManager(config, fetcher=fake_fetch, sender=fake_send)
    message = _fake_message(
        "https://x.com/u/status/1 dan https://youtu.be/dQw4w9WgXcQ"
    )

    async def scenario() -> None:
        await handlers.handle_links(message, FakeBot(), config, store, queue)
        await queue.wait_chat(-100)

    asyncio.run(scenario())

    assert calls == ["https://x.com/u/status/1", "https://youtu.be/dQw4w9WgXcQ"]
    assert sent == [-100, -100]


def test_build_caption_truncates_and_handles_empty() -> None:
    long_result = MediaResult(platform=Platform.X, via="test", caption="x" * 1500)
    caption = build_caption(long_result)
    assert caption is not None
    assert len(caption) == 1000
    assert caption.endswith("…")
    assert build_caption(MediaResult(platform=Platform.X, via="test")) is None


def test_caption_and_text_parse_inline_markdown_links_and_code() -> None:
    result = MediaResult(
        platform=Platform.REDDIT,
        via="public-json",
        source_url="https://rxddit.com/r/madeinrust/s/cZXHJHtfsj",
        caption="ZapFast Plus\n\nFork of [crmne/zapfast](https://github.com/crmne/zapfast) with `egui` and **Rust**.",
    )
    cap = caption_kwargs(result)
    assert cap["parse_mode"] is None
    assert "[crmne/zapfast]" not in str(cap["caption"])
    assert "`egui`" not in str(cap["caption"])
    entities = cap["caption_entities"]
    assert any(e.type == "text_link" and e.url == "https://github.com/crmne/zapfast" for e in entities)
    assert any(e.type == "code" for e in entities)
    assert any(e.type == "bold" for e in entities)
    assert any(
        e.type == "text_link" and e.url == "https://rxddit.com/r/madeinrust/s/cZXHJHtfsj"
        for e in entities
    )

    msg = text_message_kwargs(result)
    assert msg["parse_mode"] is None
    assert "[crmne/zapfast]" not in str(msg["text"])
    assert any(e.type == "text_link" and e.url == "https://github.com/crmne/zapfast" for e in msg["entities"])


def test_caption_kwargs_truncates_after_parsing_inline_links() -> None:
    long_link = "[crmne/zapfast](https://github.com/crmne/zapfast/" + ("a" * 300) + ")"
    result = MediaResult(
        platform=Platform.REDDIT,
        via="public-json",
        source_url="https://rxddit.com/r/madeinrust/s/1",
        caption=("x" * 900) + f" {long_link} " + ("y" * 200),
    )
    cap = caption_kwargs(result)
    assert len(str(cap["caption"])) <= TELEGRAM_CAPTION_LIMIT
    assert any(e.type == "text_link" and e.url.startswith("https://github.com/crmne/zapfast/") for e in cap["caption_entities"])


def test_inline_markdown_skips_non_public_text_link_urls() -> None:
    result = MediaResult(
        platform=Platform.REDDIT,
        via="reddit-json",
        source_url="https://www.reddit.com/r/google_antigravity/s/NuySuKrBCr",
        caption=(
            "Title\n\n"
            "Open [http://localhost:3000/](http://localhost:3000/) or "
            "[dev server](http://localhost:3000/app), "
            "[loopback](http://127.0.0.1:8080/api), "
            "[lan](http://192.168.1.10/), "
            "[v6](http://[::1]:3000/), "
            "[intranet](http://myserver/path), "
            "or [docs](https://example.com/docs)."
        ),
    )
    msg = text_message_kwargs(result)
    text = str(msg["text"])
    assert "http://localhost:3000/ or dev server (http://localhost:3000/app)" in text
    assert "loopback (http://127.0.0.1:8080/api)" in text
    assert "lan (http://192.168.1.10/)" in text
    assert "v6 (http://[::1]:3000/)" in text
    assert "intranet (http://myserver/path)" in text

    text_link_urls = [e.url for e in msg["entities"] if e.type == "text_link"]
    assert text_link_urls == [
        "https://example.com/docs",
        "https://www.reddit.com/r/google_antigravity/s/NuySuKrBCr",
    ]


def test_sender_attaches_caption_and_link_entity(tmp_path: Path) -> None:
    media = tmp_path / "pic.jpg"
    media.write_bytes(b"x" * 10)
    result = MediaResult(
        platform=Platform.X,
        via="test",
        source_url="https://x.com/u/status/1",
        caption="caption dari post",
        items=[MediaItem(MediaKind.PHOTO, media, "https://example/pic", "image/jpeg", 10)],
    )
    seen: dict[str, object] = {}

    class FakeBot:
        async def send_photo(self, **kwargs):
            seen.update(kwargs)

    asyncio.run(send_result(FakeBot(), -1, result, 50 * 1024 * 1024))

    assert str(seen.get("caption") or "").startswith("caption dari post")
    assert "Buka post asli" in str(seen.get("caption") or "")
    entities = seen.get("caption_entities") or []
    assert any(
        getattr(entity, "type", None) == "text_link"
        and getattr(entity, "url", None) == "https://x.com/u/status/1"
        for entity in entities
    )


def test_sender_skips_files_over_limit(tmp_path: Path) -> None:
    small = tmp_path / "small.jpg"
    small.write_bytes(b"x" * 10)
    big = tmp_path / "big.mp4"
    big.write_bytes(b"x" * 20)
    result = MediaResult(
        platform=Platform.YOUTUBE,
        via="test",
        items=[
            MediaItem(MediaKind.PHOTO, small, "https://example/small", "image/jpeg", 10),
            MediaItem(MediaKind.VIDEO, big, "https://example/big", "video/mp4", 20),
        ],
    )

    messages: list[str] = []
    photos: list[object] = []

    class FakeBot:
        async def send_message(self, **kwargs):
            messages.append(kwargs["text"])

        async def send_photo(self, **kwargs):
            photos.append(kwargs["photo"])

    sent, skipped = asyncio.run(send_result(FakeBot(), -1, result, 15))

    assert (sent, skipped) == (1, 1)
    assert len(photos) == 1
    assert "terlalu besar" in messages[0]


def test_sender_sends_text_only_post() -> None:
    result = MediaResult(
        platform=Platform.REDDIT,
        via="public-json",
        source_url="https://rxddit.com/r/ArtCraftAI/s/PTwvH5PUtY",
        caption="Judul post\n\nIsi tulisan saja.",
    )
    seen: dict[str, object] = {}

    class FakeBot:
        async def send_message(self, **kwargs):
            seen.update(kwargs)

    sent, skipped = asyncio.run(send_result(FakeBot(), -1, result, 50 * 1024 * 1024))

    assert (sent, skipped) == (1, 0)
    assert str(seen.get("text") or "").startswith("Judul post\n\nIsi tulisan saja.")
    assert "Buka post asli" in str(seen.get("text") or "")
    entities = seen.get("entities") or []
    assert any(
        getattr(entity, "type", None) == "text_link"
        and getattr(entity, "url", None) == "https://rxddit.com/r/ArtCraftAI/s/PTwvH5PUtY"
        for entity in entities
    )
    assert getattr(seen.get("link_preview_options"), "is_disabled", False) is True


def test_sender_formats_long_text_only_post_with_bold_title_and_expandable_quote() -> None:
    long_body = "Ini isi paragraf panjang. " * 25
    result = MediaResult(
        platform=Platform.REDDIT,
        via="public-json",
        source_url="https://www.reddit.com/r/ArtCraftAI/s/PTwvH5PUtY",
        caption=f"Judul Panjang\n\n{long_body}",
    )
    seen: dict[str, object] = {}

    class FakeBot:
        async def send_message(self, **kwargs):
            seen.update(kwargs)

    sent, skipped = asyncio.run(send_result(FakeBot(), -1, result, 50 * 1024 * 1024))

    assert (sent, skipped) == (1, 0)
    entities = seen.get("entities") or []
    assert any(getattr(e, "type", None) == "bold" for e in entities)
    assert any(getattr(e, "type", None) == "expandable_blockquote" for e in entities)


def test_single_link_error_summary_omits_queue_stats() -> None:
    summary = build_batch_summary_message(
        [JobOutcome(url="https://www.reddit.com/r/x/comments/1/", status="error", detail="HTTP 403")]
    ).as_kwargs()
    assert "Ringkasan Antrean Selesai" not in summary["text"]
    assert "Total link" not in summary["text"]
    assert "HTTP 403" in summary["text"]
    assert any(e.type == "blockquote" for e in summary["entities"])
    assert any(e.type == "text_link" for e in summary["entities"])


def test_extract_links_from_message_captures_multiple_sites_and_text_links() -> None:
    msg = SimpleNamespace(
        text="Cek ini:\n1. https://x.com/NASA/status/1\n2. https://www.tiktok.com/@u/video/2\n3. lihat video",
        caption=None,
        entities=[
            SimpleNamespace(type="text_link", url="https://www.instagram.com/reel/abc/"),
            SimpleNamespace(type="url", offset=12, length=27),
        ],
        caption_entities=None,
    )
    links = extract_links_from_message(msg)  # type: ignore[arg-type]
    assert links == [
        "https://www.instagram.com/reel/abc/",
        "https://x.com/NASA/status/1",
        "https://www.tiktok.com/@u/video/2",
    ]


def test_queue_processes_ten_links_in_a_row_in_order(tmp_path: Path) -> None:
    from sosmed.bot import handlers

    media = tmp_path / "vid.mp4"
    media.write_bytes(b"x" * 10)
    processed: list[str] = []
    status_edits: list[str] = []

    async def fake_fetch(request):
        processed.append(request.url)
        return MediaResult(
            platform=Platform.X,
            via="test",
            items=[MediaItem(MediaKind.VIDEO, media, request.url, "video/mp4", 10)],
        )

    async def fake_send(bot, chat_id, result, limit, **kwargs):
        return 1, 0

    class FakeBot:
        async def send_message(self, **kwargs):
            return SimpleNamespace(message_id=99)

        async def edit_message_text(self, **kwargs):
            status_edits.append(kwargs["text"])

        async def delete_message(self, **kwargs):
            return None

    config = _config(tmp_path, env_allowed_chat_ids=frozenset({-100}))
    store = AllowedChatsStore(config.allowed_chats_path)
    queue = DownloadQueueManager(config, fetcher=fake_fetch, sender=fake_send)
    bot = FakeBot()

    expected_urls = [f"https://x.com/user/status/{i}" for i in range(1, 11)]

    async def scenario() -> None:
        for url in expected_urls:
            msg = _fake_message(url)
            await handlers.handle_links(msg, bot, config, store, queue)
        await queue.wait_chat(-100)

    asyncio.run(scenario())

    assert processed == expected_urls
    assert any("10/10 link berhasil" in edit for edit in status_edits)
    assert not any("Ringkasan Antrean Selesai" in edit for edit in status_edits)


def test_rich_text_messages_produce_entities_and_no_markdown_backticks() -> None:
    help_kwargs = build_help_message(is_admin=True).as_kwargs()
    assert help_kwargs["parse_mode"] is None
    assert any(e.type == "bold" for e in help_kwargs["entities"])
    assert any(e.type == "code" for e in help_kwargs["entities"])

    group_kwargs = build_group_updated_message(-100123, "ditambahkan ke daftar").as_kwargs()
    assert "`" not in group_kwargs["text"]
    assert any(e.type == "code" for e in group_kwargs["entities"])

    summary_kwargs = build_batch_summary_message(
        [
            JobOutcome(url="https://x.com/a/status/1", status="ok", sent=1),
            JobOutcome(url="https://youtu.be/abc", status="error", detail="timeout"),
        ]
    ).as_kwargs()
    assert any(e.type == "expandable_blockquote" for e in summary_kwargs["entities"])
    assert any(e.type == "text_link" for e in summary_kwargs["entities"])


def test_queue_updates_progress_bar_for_cdn_url_and_upload_phase(tmp_path: Path) -> None:
    media = tmp_path / "vid.mp4"
    media.write_bytes(b"x" * 10)
    edits: list[str] = []

    async def fake_fetch(request):
        assert request.on_progress is not None
        # Simulates resolver passing CDN media URL instead of post URL
        request.on_progress("https://v.redd.it/abc/CMAF_480.mp4", 50, 100)
        await asyncio.sleep(0.05)
        request.on_progress("https://v.redd.it/abc/CMAF_480.mp4", 100, 100)
        await asyncio.sleep(0.05)
        return MediaResult(
            platform=Platform.REDDIT,
            via="test",
            items=[MediaItem(MediaKind.VIDEO, media, request.url, "video/mp4", 10)],
        )

    async def fake_send(bot, chat_id, result, limit, **kwargs):
        return 1, 0

    class FakeBot:
        async def send_message(self, **kwargs):
            return SimpleNamespace(message_id=77)

        async def edit_message_text(self, **kwargs):
            edits.append(kwargs["text"])

        async def delete_message(self, **kwargs):
            return None

    config = _config(tmp_path, progress_min_seconds=0.0, progress_min_percent=0)
    queue = DownloadQueueManager(config, fetcher=fake_fetch, sender=fake_send)

    async def scenario() -> None:
        await queue.enqueue(FakeBot(), -100, ["https://rxddit.com/r/test/s/1"])
        await queue.wait_chat(-100)

    asyncio.run(scenario())

    assert any("50%" in edit for edit in edits)
    assert any("Mengunggah ke Telegram" in edit for edit in edits)


def test_queue_logs_progress_bar_and_skips_duplicate_edits(tmp_path: Path) -> None:
    from loguru import logger

    media = tmp_path / "video.mp4"
    media.write_bytes(b"0" * 10)
    edits: list[str] = []
    messages: list[str] = []
    sink_id = logger.add(lambda msg: messages.append(msg.record["message"]), level="INFO")

    async def fake_fetch(request):
        assert request.on_progress is not None
        request.on_progress("https://cdn.example/video.mp4", 0, 100)
        await asyncio.sleep(0.02)
        request.on_progress("https://cdn.example/video.mp4", 50, 100)
        await asyncio.sleep(0.02)
        return MediaResult(
            platform=Platform.FACEBOOK,
            via="test",
            items=[MediaItem(MediaKind.VIDEO, media, request.url, "video/mp4", 10)],
        )

    async def fake_send(bot, chat_id, result, limit, **kwargs):
        return 1, 0

    class FakeBot:
        async def send_message(self, **kwargs):
            return SimpleNamespace(message_id=88)

        async def edit_message_text(self, **kwargs):
            edits.append(kwargs["text"])

        async def delete_message(self, **kwargs):
            return None

    try:
        config = _config(tmp_path, progress_min_seconds=0.0, progress_min_percent=0)
        queue = DownloadQueueManager(config, fetcher=fake_fetch, sender=fake_send)

        async def scenario() -> None:
            await queue.enqueue(FakeBot(), -100, ["https://www.facebook.com/share/r/1/"])
            await queue.wait_chat(-100)

        asyncio.run(scenario())
    finally:
        logger.remove(sink_id)

    assert len(edits) == len(set(edits))
    assert any("download [" in msg and "50% (50/100 B)" in msg for msg in messages)
    assert any("upload [" in msg and "100%" in msg for msg in messages)


def test_sender_sets_allow_sending_without_reply(tmp_path: Path) -> None:
    from aiogram.types import ReplyParameters

    media = tmp_path / "video.mp4"
    media.write_bytes(b"v" * 10)
    result = MediaResult(
        platform=Platform.INSTAGRAM,
        via="test",
        items=[MediaItem(MediaKind.VIDEO, media, "https://example/video.mp4", "video/mp4", 10)],
    )
    seen: dict[str, object] = {}

    class FakeBot:
        async def send_video(self, **kwargs):
            seen.update(kwargs)
            return SimpleNamespace(message_id=99)

    sent, skipped = asyncio.run(send_result(FakeBot(), -100, result, 50 * 1024 * 1024, reply_to=777))

    assert (sent, skipped) == (1, 0)
    rp = seen.get("reply_parameters")
    assert isinstance(rp, ReplyParameters)
    assert rp.message_id == 777
    assert rp.allow_sending_without_reply is True
    assert "reply_to_message_id" not in seen


def test_sender_retries_without_reply_when_target_disappeared(tmp_path: Path) -> None:
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import SendVideo

    media = tmp_path / "video.mp4"
    media.write_bytes(b"v" * 10)
    result = MediaResult(
        platform=Platform.INSTAGRAM,
        via="test",
        items=[MediaItem(MediaKind.VIDEO, media, "https://example/video.mp4", "video/mp4", 10)],
    )
    calls: list[dict[str, object]] = []

    class FakeBot:
        async def send_video(self, **kwargs):
            calls.append(dict(kwargs))
            if "reply_parameters" in kwargs:
                raise TelegramBadRequest(
                    method=SendVideo(chat_id=-100, video="x"),
                    message="Bad Request: message to be replied not found",
                )
            return SimpleNamespace(message_id=101)

    sent, skipped = asyncio.run(send_result(FakeBot(), -100, result, 50 * 1024 * 1024, reply_to=777))

    assert (sent, skipped) == (1, 0)
    assert len(calls) == 2
    assert "reply_parameters" in calls[0]
    assert "reply_parameters" not in calls[1]


def test_sender_propagates_unrelated_bad_request(tmp_path: Path) -> None:
    import pytest
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import SendVideo

    media = tmp_path / "video.mp4"
    media.write_bytes(b"v" * 10)
    result = MediaResult(
        platform=Platform.INSTAGRAM,
        via="test",
        items=[MediaItem(MediaKind.VIDEO, media, "https://example/video.mp4", "video/mp4", 10)],
    )

    class FakeBot:
        async def send_video(self, **kwargs):
            raise TelegramBadRequest(
                method=SendVideo(chat_id=-100, video="x"),
                message="Bad Request: wrong file identifier",
            )

    with pytest.raises(TelegramBadRequest, match="wrong file identifier"):
        asyncio.run(send_result(FakeBot(), -100, result, 50 * 1024 * 1024, reply_to=777))


def test_handle_links_skips_debug_log_for_non_link_messages(tmp_path: Path) -> None:
    from loguru import logger

    from sosmed.bot.handlers import handle_links
    from sosmed.bot.queue import EnqueueResult

    config = _config(tmp_path)
    chats = AllowedChatsStore(config.allowed_chats_path)
    enqueued_calls: list[list[str]] = []

    class FakeQueue:
        async def enqueue(self, bot, chat_id, links, **kwargs):
            enqueued_calls.append(list(links))
            return EnqueueResult(added=len(links), dropped=0, total_in_batch=len(links))

    def _msg(text: str, *, chat_id: int = -100) -> SimpleNamespace:
        return SimpleNamespace(
            from_user=SimpleNamespace(id=42, is_bot=False),
            chat=SimpleNamespace(id=chat_id, type="supergroup"),
            text=text,
            caption=None,
            entities=None,
            caption_entities=None,
            message_id=10,
            message_thread_id=None,
        )

    messages: list[str] = []
    sink_id = logger.add(lambda m: messages.append(m.record["message"]), level="DEBUG")
    try:
        asyncio.run(handle_links(_msg("awokawok"), object(), config, chats, FakeQueue()))  # type: ignore[arg-type]
        asyncio.run(
            handle_links(_msg("bukan link di grup lain", chat_id=-999), object(), config, chats, FakeQueue())  # type: ignore[arg-type]
        )
        assert messages == []
        assert enqueued_calls == []

        asyncio.run(
            handle_links(
                _msg("lihat https://x.com/NASA/status/2041707173428748594", chat_id=-999),
                object(),  # type: ignore[arg-type]
                config,
                chats,
                FakeQueue(),  # type: ignore[arg-type]
            )
        )
        assert len(messages) == 1
        assert "ignoring unallowed" in messages[0]
        assert enqueued_calls == []

        messages.clear()
        asyncio.run(
            handle_links(
                _msg("lihat https://x.com/NASA/status/2041707173428748594"),
                object(),  # type: ignore[arg-type]
                config,
                chats,
                FakeQueue(),  # type: ignore[arg-type]
            )
        )
        assert len(messages) == 1
        assert "incoming text=" in messages[0]
        assert enqueued_calls == [["https://x.com/NASA/status/2041707173428748594"]]
    finally:
        logger.remove(sink_id)


def test_setup_logging_silences_aiogram_event_info_spam(tmp_path: Path) -> None:
    import logging
    from unittest.mock import AsyncMock

    from aiogram import Bot
    from aiogram.types import Chat, Message, Update, User
    from loguru import logger

    from sosmed.bot.handlers import router
    from sosmed.bot.main import build_dispatcher
    from sosmed.media.config import Settings
    from sosmed.media.logging import setup_logging

    setup_logging(Settings(log_dir=tmp_path, verbose=True))
    assert logging.getLogger("aiogram.event").level == logging.WARNING
    assert logging.getLogger("aiogram.dispatcher").level <= logging.INFO

    records: list[tuple[str, str]] = []
    sink_id = logger.add(
        lambda m: records.append((m.record["level"].name, m.record["message"])),
        level="DEBUG",
    )
    prev_parent = router._parent_router
    try:
        router._parent_router = None
        config = _config(tmp_path)
        chats = AllowedChatsStore(config.allowed_chats_path)
        queue = SimpleNamespace(enqueue=AsyncMock())
        dp = build_dispatcher(config, chats, queue)  # type: ignore[arg-type]
        bot = Bot(token="123:ABC")

        async def _feed() -> None:
            try:
                await dp.feed_update(
                    bot,
                    Update(
                        update_id=1,
                        message=Message(
                            message_id=10,
                            date=0,
                            chat=Chat(id=-100, type="supergroup"),
                            from_user=User(id=42, is_bot=False, first_name="U"),
                            text="awokawok",
                        ),
                    ),
                )
                await dp.feed_update(
                    bot,
                    Update(
                        update_id=2,
                        message=Message(
                            message_id=11,
                            date=0,
                            chat=Chat(id=-100, type="supergroup"),
                            from_user=User(id=42, is_bot=False, first_name="U"),
                        ),
                    ),
                )
            finally:
                await bot.session.close()

        asyncio.run(_feed())
        logging.getLogger("aiogram.event").warning("real warning")
        logging.getLogger("aiogram.dispatcher").info("Start polling")

        msgs = [msg for _, msg in records]
        assert not any("incoming text=" in m for m in msgs)
        assert not any("Update id=" in m for m in msgs)
        assert ("WARNING", "real warning") in records
        assert ("INFO", "Start polling") in records
    finally:
        router._parent_router = prev_parent
        logger.remove(sink_id)
