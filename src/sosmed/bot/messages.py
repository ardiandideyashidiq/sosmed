"""Rich-text message builders using aiogram.utils.formatting."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from aiogram.utils.formatting import (
    Bold,
    Code,
    ExpandableBlockQuote,
    Italic,
    Text,
    TextLink,
    as_key_value,
    as_list,
    as_marked_list,
)

from .extract import platform_label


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
    path = url.split("//", 1)[-1]
    if len(path) > max_len:
        path = path[: max_len - 1] + "…"
    return f"{label} ({path})"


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
        status_line = Text(
            f"{phase_icon} ",
            Bold(platform_label(current_url)),
            " — ",
            TextLink("Buka link", url=current_url),
        )
        progress_line = (
            Text(Code(f"[{bar}]"), " ", Bold(progress_label), f" • {phase_note}")
            if phase_note
            else Text(Code(f"[{bar}]"), " ", Bold(progress_label))
        )
        parts.extend(["", status_line, progress_line])

    history_lines: list[object] = []
    for outcome in outcomes:
        icon = {"ok": "✅", "skipped": "⚠️", "empty": "ℹ️", "error": "❌"}[outcome.status]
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
    """Render a final summary after a multi-link or error-containing queue finishes."""
    ok_count = sum(1 for o in outcomes if o.status == "ok")
    skipped_count = sum(1 for o in outcomes if o.status == "skipped")
    empty_count = sum(1 for o in outcomes if o.status == "empty")
    error_count = sum(1 for o in outcomes if o.status == "error")

    stats = [
        as_key_value("Total link", len(outcomes)),
        as_key_value("Berhasil", ok_count),
    ]
    if skipped_count:
        stats.append(as_key_value("Dilewati (> batas ukuran)", skipped_count))
    if empty_count:
        stats.append(as_key_value("Tanpa media", empty_count))
    if error_count:
        stats.append(as_key_value("Gagal", error_count))

    parts: list[object] = [
        Text("📦 ", Bold("Ringkasan Antrean Selesai")),
        "",
        as_marked_list(*stats, marker="• "),
    ]

    details: list[object] = []
    for outcome in outcomes:
        icon = {"ok": "✅", "skipped": "⚠️", "empty": "ℹ️", "error": "❌"}[outcome.status]
        line_parts: list[object] = [f"{icon} ", TextLink(_short_url(outcome.url), url=outcome.url)]
        if outcome.detail:
            line_parts.extend([" — ", Italic(outcome.detail[:120])])
        details.append(Text(*line_parts))

    if details:
        parts.append("")
        parts.append(ExpandableBlockQuote(as_list(*details, sep="\n")))

    return as_list(*parts, sep="\n")
