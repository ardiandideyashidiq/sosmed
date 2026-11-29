"""Rich-text message builders using aiogram.utils.formatting."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from aiogram.utils.formatting import (
    BlockQuote,
    Bold,
    Code,
    ExpandableBlockQuote,
    Italic,
    Text,
    TextLink,
    as_list,
    as_marked_list,
)

from .extract import platform_label

STATUS_ICONS: dict[str, str] = {
    "ok": "✅",
    "skipped": "⚠️",
    "empty": "ℹ️",
    "error": "❌",
}


def utf16_len(text: str) -> int:
    """Return length in UTF-16 code units (used by Telegram Bot API limits)."""
    return len(text.encode("utf-16-le")) // 2


def truncate_utf16(text: str, limit: int) -> str:
    """Truncate text to at most `limit` UTF-16 code units without splitting surrogates."""
    if limit <= 0:
        return ""
    if utf16_len(text) <= limit:
        return text
    trimmed = text[:limit]
    while trimmed and utf16_len(trimmed) > limit - 1:
        trimmed = trimmed[:-1]
    return trimmed + "…"


@dataclass(frozen=True)
class JobOutcome:
    """Result summary for a single queued URL."""

    url: str
    status: Literal["ok", "empty", "skipped", "error"]
    sent: int = 0
    skipped: int = 0
    detail: str | None = None


def _short_url(url: str, max_len: int = 44) -> str:
    label = platform_label(url)
    path = truncate_utf16(url.split("//", 1)[-1], max_len)
    return f"{label} ({path})"


def build_progress_message(
    label: str,
    bar: str,
    percent_label: str,
    *,
    url: str | None = None,
    phase_icon: str = "⬇️",
    phase_note: str | None = None,
) -> Text:
    """Render a single download/upload progress message."""
    header = (
        Text(f"{phase_icon} ", Bold(label), " — ", TextLink("Buka link", url=url))
        if url
        else Text(f"{phase_icon} ", Bold(label))
    )
    progress = (
        Text(Code(f"[{bar}]"), " ", Bold(percent_label), f" • {phase_note}")
        if phase_note
        else Text(Code(f"[{bar}]"), " ", Bold(percent_label))
    )
    return as_list(header, progress, sep="\n")


def build_progress_error_message(reason: str) -> Text:
    """Render a progress failure message."""
    return Text("❌ ", truncate_utf16(reason, 500))


def build_media_group_fallback_caption(platform_name: str, count: int) -> Text:
    """Fallback caption for a media group when the post has no text."""
    return Text("📦 ", Bold(platform_name), f": {count} file")


def build_help_message(is_admin: bool) -> Text:
    """Build the /start welcome and usage message."""
    sections: list[object] = [
        Bold("Sosmed Downloader Bot"),
        "",
        (
            "Kirim satu atau beberapa link dalam satu pesan (lintas platform), "
            "atau kirim hingga 10+ link berturut-turut — semuanya akan diproses rapi lewat antrean."
        ),
        "",
        Bold("Platform yang didukung:"),
        as_marked_list(
            "YouTube",
            "Instagram",
            "TikTok",
            "Facebook",
            "Reddit",
            "X (Twitter)",
            marker="• ",
        ),
    ]
    if is_admin:
        sections.extend(
            [
                "",
                Bold("Perintah Admin:"),
                as_marked_list(
                    Text(Code("/allowgroup"), " — daftarkan grup ini"),
                    Text(Code("/denygroup"), " — hapus grup ini"),
                    Text(Code("/groups"), " — lihat daftar grup yang diizinkan"),
                    marker="• ",
                ),
                "",
                Italic(
                    "Grup hanya diproses jika chat-id ada di SOSMED_ALLOWED_CHAT_IDS "
                    "atau didaftarkan admin lewat /allowgroup."
                ),
            ]
        )
    return as_list(*sections, sep="\n")


def build_group_only_message() -> Text:
    return Text("⚠️ Perintah ini harus dipakai di dalam ", Bold("grup"), ".")


def build_group_updated_message(chat_id: int, action: str) -> Text:
    return Text("Grup ", Code(str(chat_id)), f" {action}.")


def build_groups_list_message(env_ids: list[int], stored_ids: tuple[int, ...]) -> Text:
    if not env_ids and not stored_ids:
        return Text(
            "Belum ada grup yang diizinkan. Set ",
            Code("SOSMED_ALLOWED_CHAT_IDS"),
            " atau jalankan ",
            Code("/allowgroup"),
            " di grup.",
        )
    items: list[object] = [Text(Code(str(cid)), " (env)") for cid in env_ids]
    items.extend(Text(Code(str(cid)), " (tersimpan)") for cid in stored_ids)
    return as_list(Bold("Grup yang diizinkan:"), as_marked_list(*items, marker="• "))


def build_oversized_item_message(filename: str, size_bytes: int, max_bytes: int) -> Text:
    size_mb = f"{size_bytes / 1_048_576:.1f} MB"
    limit_mb = f"{max_bytes / 1_048_576:.0f} MB"
    return Text(
        "⚠️ ",
        Code(filename),
        " terlalu besar untuk Bot API (",
        Bold(size_mb),
        " > ",
        limit_mb,
        "). File tidak diunggah.",
    )


def build_queue_full_message(limit: int, dropped: int) -> Text:
    return Text(
        "⚠️ Antrean chat penuh (maks ",
        Bold(str(limit)),
        f" link). {dropped} link terakhir tidak dimasukkan.",
    )


def build_queue_status_message(
    *,
    current_url: str | None,
    bar: str,
    progress_label: str,
    done_count: int,
    total_count: int,
    pending_urls: Iterable[str],
    outcomes: list[JobOutcome],
    phase_icon: str = "⬇️",
    phase_note: str | None = None,
) -> Text:
    """Render a single live status message for the active chat queue."""
    header = Text("⏳ ", Bold(f"Memproses Antrean ({min(done_count + 1, total_count)}/{total_count})"))
    parts: list[object] = [header]

    if current_url is not None:
        parts.extend(
            [
                "",
                build_progress_message(
                    platform_label(current_url),
                    bar,
                    progress_label,
                    url=current_url,
                    phase_icon=phase_icon,
                    phase_note=phase_note,
                ),
            ]
        )

    history_lines: list[object] = []
    for outcome in outcomes:
        icon = STATUS_ICONS[outcome.status]
        history_lines.append(Text(f"{icon} ", TextLink(_short_url(outcome.url), url=outcome.url)))
    for url in pending_urls:
        history_lines.append(Text("🕒 ", TextLink(_short_url(url), url=url)))

    if history_lines:
        parts.append("")
        listing = as_list(*history_lines, sep="\n")
        if len(history_lines) > 3:
            parts.append(ExpandableBlockQuote(listing))
        else:
            parts.append(listing)

    return as_list(*parts, sep="\n")


def build_batch_summary_message(outcomes: list[JobOutcome]) -> Text:
    """Render a concise final summary after a queue batch finishes."""
    if len(outcomes) == 1:
        outcome = outcomes[0]
        icon = STATUS_ICONS[outcome.status]
        header = Text(
            f"{icon} ",
            Bold(platform_label(outcome.url)),
            " — ",
            TextLink("Buka link", url=outcome.url),
        )
        if outcome.detail:
            return as_list(header, BlockQuote(truncate_utf16(outcome.detail, 500)), sep="\n")
        return header

    ok_count = sum(1 for o in outcomes if o.status == "ok")
    header_icon = "✅" if ok_count == len(outcomes) else ("⚠️" if ok_count == 0 else "📋")
    parts: list[object] = [Text(f"{header_icon} ", Bold(f"{ok_count}/{len(outcomes)} link berhasil"))]

    details: list[object] = []
    for outcome in outcomes:
        icon = STATUS_ICONS[outcome.status]
        line_parts: list[object] = [f"{icon} ", TextLink(_short_url(outcome.url), url=outcome.url)]
        if outcome.detail:
            line_parts.extend([" — ", Italic(truncate_utf16(outcome.detail, 120))])
        details.append(Text(*line_parts))

    if details:
        parts.extend(["", ExpandableBlockQuote(as_list(*details, sep="\n"))])

    return as_list(*parts, sep="\n")
