from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
import stat
import subprocess
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    MessageEntity,
    ReplyKeyboardMarkup,
)

from config import Config
from formatting import (
    escape_mdv2,
    format_size,
    is_image_path,
    mdv2_blockquote,
    mdv2_bold,
    mdv2_code,
    mdv2_italic,
    mdv2_link,
    mdv2_to_plain_fallback,
    sanitize_filename,
    split_markdown_to_mdv2,
    utf16_len,
)
from ide_controller import IDEController, IDEWindow
from state import BridgeState, PendingChanges, PendingQuestion
from styles import WindowStyle, format_window_badge, window_key_for
from watcher import TranscriptWatcher

log = logging.getLogger(__name__)

# Compact 3x3 mobile-first persistent Reply Keyboard labels
BTN_PANEL = "🎛 Пульт"
BTN_WINDOWS = "🪟 Окна"
BTN_NEW_CHAT = "✨ Новый чат"
BTN_CHATS = "💬 Чаты"
BTN_MODEL = "🧠 Модель"
BTN_MODE = "⚡ Режим"
BTN_QUOTA = "📈 Квоты"
BTN_OPEN_FOLDER = "📂 Папка"
BTN_MORE = "⚙️ Ещё"

# Backwards-compatible aliases
OLD_BTN_STATUS = "📊 Статус"
OLD_BTN_NEW_WINDOW = "➕ Новое окно"
OLD_BTN_OPEN_FOLDER = "📂 Открыть папку"
OLD_BTN_FILES = "📎 Последние файлы"
OLD_BTN_QUOTA = "📈 Квоты и контекст"
OLD_BTN_SETTINGS = "⚙️ Настройки"
OLD_BTN_ESCAPE = "⏹ Esc"

MODEL_POPUP_RE = r"^Select model,\s*current:"
MODE_POPUP_RE = r"^Agent permissions preset selector,\s*current:"
NEW_CHAT_RE = r"^New Conversation$"
UNDO_RE = r"^Undo to this point$"
FORK_RE = r"^Fork Conversation$"
REVIEW_RE = r"^Review$"
STOP_RE = r"^(stop|cancel)(\s+generation|\s+response|\s+streaming)?$"
TOGGLE_SIDE_PANEL_RE = r"^Toggle Side Panel$"
TOGGLE_SIDEBAR_RE = r"^Toggle Sidebar$"

IDE_CONTROL_COMMANDS: frozenset[str] = frozenset(
    {
        "start",
        "help",
        "panel",
        "status",
        "windows",
        "sync_topics",
        "new_chat",
        "new_window",
        "model",
        "mode",
        "open",
        "chats",
        "files",
        "quota",
        "context",
        "settings",
        "stopgen",
        "stop",
        "esc",
        "draft",
        "clear",
    }
)
_IDE_BARE_COMMANDS: frozenset[str] = frozenset(
    {"new_chat", "new_window", "sync_topics", "stopgen"}
)
IDE_CONTROL_BUTTONS: tuple[str, ...] = (
    BTN_PANEL,
    BTN_WINDOWS,
    BTN_NEW_CHAT,
    BTN_CHATS,
    BTN_MODEL,
    BTN_MODE,
    BTN_QUOTA,
    BTN_OPEN_FOLDER,
    BTN_MORE,
    OLD_BTN_STATUS,
    OLD_BTN_NEW_WINDOW,
    OLD_BTN_OPEN_FOLDER,
    OLD_BTN_FILES,
    OLD_BTN_QUOTA,
    OLD_BTN_SETTINGS,
    OLD_BTN_ESCAPE,
)


def _normalize_btn_text(text: str) -> str:
    cleaned = text.replace("\ufe0f", "").replace("\ufe0e", "")
    return " ".join(cleaned.split()).casefold()


def _build_ide_cmd_re(commands: Iterable[str]) -> re.Pattern[str]:
    alt = "|".join(sorted({c.casefold() for c in commands}, key=len, reverse=True))
    return re.compile(
        rf"(?<![A-Za-z0-9_/\\~.-])/({alt})(?:@[A-Za-z0-9_]+)?(?![A-Za-z0-9_/\\-])(?!\.[A-Za-z0-9_])",
        re.IGNORECASE,
    )


_IDE_CMD_RE = _build_ide_cmd_re(IDE_CONTROL_COMMANDS)
_IDE_BARE_CMD_RE = re.compile(
    rf"^({'|'.join(sorted(_IDE_BARE_COMMANDS, key=len, reverse=True))})(?:@[A-Za-z0-9_]+)?$",
    re.IGNORECASE,
)
_IDE_BTN_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = tuple(
    (
        btn,
        norm,
        re.compile(rf"(?<!\w){re.escape(norm)}(?!\w)"),
    )
    for btn, norm in sorted(
        ((b, _normalize_btn_text(b)) for b in IDE_CONTROL_BUTTONS),
        key=lambda item: len(item[1]),
        reverse=True,
    )
)
_CHANGES_ACTION_MAP = {"acc": "accept", "rej": "reject"}
_MDV2_MAX_UTF16 = 4000
_MDV2_BLOCKQUOTE_MAX_UTF16 = 3900
_FOLDER_PROMPT_TTL_SEC = 300.0
_CUSTOM_ANSWER_TTL_SEC = 600.0
_TOKEN_MAP_MAX_SIZE = 400
_UNAUTH_COOLDOWN_SEC = 60.0
_UNAUTH_COOLDOWN_MAX_SIZE = 500
_QUESTION_OPTION_DISPLAY_MAX_UTF16 = 220
_QUESTION_OPTIONS_BLOCK_MAX_UTF16 = 1200
_MAX_TELEGRAM_UPLOAD_BYTES = 49 * 1024 * 1024
_CONV_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_TG_BOT_TOKEN_RE = re.compile(r"(?<![0-9])\d{6,}:[A-Za-z0-9_-]{30,}(?![A-Za-z0-9_-])")
_CONTROL_AND_BIDI_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\u200e\u200f]"
)
_QUOTA_SCRUB_ENV_KEYS = (
    "TELEGRAM_BOT_TOKEN",
    "HOOK_SERVER_TOKEN",
    "ALLOWED_USER_IDS",
    "FORUM_CHAT_ID",
)
_DEFAULT_MODEL_FALLBACK = [
    "Gemini Helium High",
    "Gemini Helium Medium",
    "Gemini Neon High",
    "Gemini Neon Medium",
    "Gemini Carbon High",
    "Gemini Hydrogen High",
    "Orchestrator (Neon)",
    "Claude Opus 5.5",
    "Claude Sonnet 5.5",
]
_DEFAULT_MODE_FALLBACK = ["Turbo", "Auto", "Ask"]


def _utf16_slice(text: str, offset: int, length: int) -> str:
    raw = text.encode("utf-16-le")
    return raw[offset * 2 : (offset + length) * 2].decode("utf-16-le", errors="ignore")


def _normalize_thread_id(tid: int | None) -> int | None:
    if tid is None:
        return None
    try:
        val = int(tid)
    except (TypeError, ValueError):
        return None
    return None if val == 1 else val


def _norm_wkey_str(wkey: str | None) -> str:
    s = str(wkey or "").strip()
    if not s or s.startswith("title:"):
        return s
    return s.rstrip("/") or "/"


def _safe_resolve_path(raw: str | Path) -> Path | None:
    try:
        return Path(raw).expanduser().resolve()
    except (ValueError, OSError, RuntimeError):
        return None


def _is_valid_conv_id(conv_id: str | None) -> bool:
    if not conv_id or not isinstance(conv_id, str):
        return False
    if "/" in conv_id or "\\" in conv_id or ".." in conv_id or "\x00" in conv_id:
        return False
    return bool(_CONV_ID_RE.fullmatch(conv_id))


def _sanitize_option_text(text: str) -> str:
    s = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    return _CONTROL_AND_BIDI_RE.sub("", s)


def _truncate_plain_utf16(text: str, max_utf16: int, suffix: str = "…") -> str:
    s = str(text)
    if max_utf16 <= 0:
        return ""
    if utf16_len(s) <= max_utf16:
        return s
    suf_len = utf16_len(suffix)
    if max_utf16 <= suf_len:
        return ""
    budget = max_utf16 - suf_len
    used = 0
    out: list[str] = []
    for ch in s:
        w = 2 if ord(ch) > 0xFFFF else 1
        if used + w > budget:
            break
        out.append(ch)
        used += w
    return "".join(out).rstrip() + suffix


def _escape_mdv2_max_utf16(text: str, max_utf16: int, suffix: str = "…") -> str:
    if max_utf16 <= 0:
        return ""
    raw = str(text)
    escaped = escape_mdv2(raw)
    if utf16_len(escaped) <= max_utf16:
        return escaped
    esc_suffix = escape_mdv2(suffix)
    suf_len = utf16_len(esc_suffix)
    if max_utf16 <= suf_len:
        return ""
    budget = max_utf16 - suf_len
    used = 0
    out: list[str] = []
    for ch in raw:
        part = escape_mdv2(ch)
        w = utf16_len(part)
        if used + w > budget:
            break
        out.append(part)
        used += w
    return "".join(out) + esc_suffix


def _split_mdv2_blockquote_chunks(text: str, max_utf16: int = _MDV2_BLOCKQUOTE_MAX_UTF16) -> list[str]:
    """Split raw text so each mdv2_blockquote(chunk) fits within max_utf16 UTF-16 code units."""
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not raw:
        return []
    if utf16_len(mdv2_blockquote(raw)) <= max_utf16:
        return [raw]

    lines = raw.split("\n")
    chunks: list[str] = []
    cur_lines: list[str] = []
    cur_cost = 0

    def line_cost(ln: str) -> int:
        return 1 + utf16_len(escape_mdv2(ln))  # '>' + escaped content

    def flush() -> None:
        nonlocal cur_lines, cur_cost
        if cur_lines:
            chunks.append("\n".join(cur_lines))
            cur_lines = []
            cur_cost = 0

    def split_long_line(ln: str) -> list[str]:
        parts: list[str] = []
        limit = max(1, max_utf16 - 1)  # reserve 1 for '>'
        start = 0
        n = len(ln)
        while start < n:
            used = 0
            idx = start
            last_space = -1
            while idx < n:
                ch = ln[idx]
                w = utf16_len(escape_mdv2(ch))
                if used + w > limit:
                    break
                if ch.isspace():
                    last_space = idx
                used += w
                idx += 1
            if idx == start:
                idx = start + 1
            elif idx < n and last_space > start + (idx - start) // 3:
                idx = last_space
            part = ln[start:idx].rstrip() if idx < n else ln[start:idx]
            if part or not parts:
                parts.append(part)
            start = idx
            while start < n and ln[start].isspace() and last_space == idx:
                start += 1
        return parts

    for ln in lines:
        cost = line_cost(ln)
        if cost > max_utf16:
            flush()
            for piece in split_long_line(ln):
                p_cost = line_cost(piece)
                if cur_lines and cur_cost + 1 + p_cost > max_utf16:
                    flush()
                cur_lines.append(piece)
                cur_cost = p_cost if not cur_cost else (cur_cost + 1 + p_cost)
            continue
        sep = 1 if cur_lines else 0
        if cur_lines and cur_cost + sep + cost > max_utf16:
            flush()
            sep = 0
        cur_lines.append(ln)
        cur_cost += sep + cost

    flush()
    return [c for c in chunks if c]


def _cap_mdv2_lines(
    lines: list[str],
    max_utf16: int = _MDV2_MAX_UTF16,
    *,
    footer_lines: list[str] | None = None,
) -> str:
    """Join pre-formatted MarkdownV2 lines without exceeding max_utf16 UTF-16 code units."""
    footer = list(footer_lines or [])
    full = lines + footer
    joined = "\n".join(full)
    if utf16_len(joined) <= max_utf16:
        return joined

    ell = mdv2_italic("…")
    footer_block = ("\n" + "\n".join(footer)) if footer else ""
    budget = max_utf16 - utf16_len(footer_block)
    if budget <= 0:
        return _escape_mdv2_max_utf16(mdv2_to_plain_fallback("\n".join(footer)), max_utf16)

    kept: list[str] = []
    used = 0
    truncated = False
    ell_cost = utf16_len(ell)
    for ln in lines:
        sep = 1 if kept else 0
        cost = sep + utf16_len(ln)
        reserve = (1 + ell_cost) if kept else ell_cost
        if used + cost + reserve > budget:
            truncated = True
            break
        kept.append(ln)
        used += cost

    if not kept:
        plain = mdv2_to_plain_fallback(lines[0]) if lines else ""
        return _escape_mdv2_max_utf16(plain, budget) + footer_block
    if truncated:
        sep = 1 if kept else 0
        if used + sep + ell_cost <= budget:
            kept.append(ell)
    return "\n".join(kept) + footer_block


def _is_not_found_reply_error(err_l: str) -> bool:
    return "to be replied not found" in err_l or "replied message not found" in err_l


def _is_ignorable_edit_error(err_l: str) -> bool:
    return any(
        needle in err_l
        for needle in (
            "message is not modified",
            "not modified",
            "message can't be edited",
            "message to edit not found",
            "message not found",
            "chat not found",
        )
    )


def _has_command_boundaries(text: str, start_u16: int, end_u16: int) -> bool:
    total_u16 = utf16_len(text)
    s = max(0, min(start_u16, total_u16))
    e = max(s, min(end_u16, total_u16))
    before = _utf16_slice(text, s - 1, 1) if s > 0 else ""
    if before and re.match(r"[A-Za-z0-9_/\\~.-]", before):
        return False
    after_len = min(2, total_u16 - e)
    after = _utf16_slice(text, e, after_len) if after_len > 0 else ""
    if after:
        ch0 = after[0]
        if re.match(r"[A-Za-z0-9_/\\-]", ch0):
            return False
        if ch0 == "." and len(after) > 1 and re.match(r"[A-Za-z0-9_]", after[1]):
            return False
    return True


def _find_ide_command(
    text: str,
    entities: list[MessageEntity] | None = None,
    *,
    commands: Iterable[str] | None = None,
    include_buttons: bool = True,
) -> str | None:
    if not text:
        return None
    stripped = text.strip()
    if not stripped:
        return None

    allowed = (
        IDE_CONTROL_COMMANDS
        if commands is None
        else frozenset(c.casefold() for c in commands)
    )
    if entities:
        total_u16 = utf16_len(text)
        for ent in entities:
            if getattr(ent, "type", None) != "bot_command":
                continue
            start = int(ent.offset)
            length = int(ent.length)
            end = start + length
            if start < 0 or length <= 0 or end > total_u16:
                continue
            if not _has_command_boundaries(text, start, end):
                continue
            cmd_raw = _utf16_slice(text, start, length).strip()
            if not cmd_raw.startswith("/"):
                continue
            cmd_name = cmd_raw[1:].partition("@")[0].casefold()
            if cmd_name in allowed:
                return f"/{cmd_name}"

    cmd_re = _IDE_CMD_RE if commands is None else _build_ide_cmd_re(allowed)
    m = cmd_re.search(text)
    if m:
        return f"/{m.group(1).casefold()}"

    if commands is None:
        bm = _IDE_BARE_CMD_RE.fullmatch(stripped)
        if bm:
            return f"/{bm.group(1).casefold()}"
    else:
        bare_allowed = allowed & _IDE_BARE_COMMANDS
        if bare_allowed:
            bm_re = re.compile(
                rf"^({'|'.join(sorted(bare_allowed, key=len, reverse=True))})(?:@[A-Za-z0-9_]+)?$",
                re.IGNORECASE,
            )
            bm = bm_re.fullmatch(stripped)
            if bm:
                return f"/{bm.group(1).casefold()}"

    if include_buttons:
        norm_text = _normalize_btn_text(stripped)
        for btn_label, norm_btn, pat in _IDE_BTN_PATTERNS:
            if norm_text == norm_btn or pat.search(norm_text):
                return btn_label

    return None


def _contains_ide_command(
    text: str,
    entities: list[MessageEntity] | None = None,
) -> bool:
    return _find_ide_command(text, entities) is not None


def _contains_new_chat_command(
    text: str,
    entities: list[MessageEntity] | None = None,
) -> bool:
    return (
        _find_ide_command(
            text,
            entities,
            commands=("new_chat",),
            include_buttons=False,
        )
        is not None
    )


def _fmt_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def _progress_bar(fraction: float, width: int = 10) -> str:
    frac = max(0.0, min(1.0, fraction))
    filled = round(frac * width)
    return "█" * filled + "░" * (width - filled)


def _fmt_reset_time(iso_str: str | None) -> str:
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00")).astimezone()
        return dt.strftime("%d.%m %H:%M")
    except Exception:
        return iso_str


def main_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_PANEL), KeyboardButton(text=BTN_WINDOWS), KeyboardButton(text=BTN_NEW_CHAT)],
            [KeyboardButton(text=BTN_CHATS), KeyboardButton(text=BTN_MODEL), KeyboardButton(text=BTN_MODE)],
            [KeyboardButton(text=BTN_QUOTA), KeyboardButton(text=BTN_OPEN_FOLDER), KeyboardButton(text=BTN_MORE)],
        ],
        resize_keyboard=True,
    )


def format_changes_card(changes: PendingChanges) -> str:
    n = len(changes.files)
    header = [f"📝 {mdv2_bold(f'{n} ' + ('File' if n == 1 else 'Files') + ' With Changes')}", ""]
    footer: list[str] = []
    if changes.resolved:
        footer.append("")
        if changes.action == "accepted":
            footer.append(f"✅ {mdv2_bold('Accepted all')}")
        elif changes.action == "rejected":
            footer.append(f"✖️ {mdv2_bold('Rejected all')}")
        elif changes.action == "superseded":
            footer.append(f"↪️ {mdv2_bold('Superseded (use latest card)')}")

    footer_len = utf16_len("\n" + "\n".join(footer)) if footer else 0
    lines = list(header)
    used = utf16_len("\n".join(lines))
    budget = _MDV2_MAX_UTF16 - footer_len

    shown = 0
    for f in changes.files:
        added = int(f.get("added", 0))
        removed = int(f.get("removed", 0))
        name = _truncate_plain_utf16(str(f.get("name", "file")), 200)
        stat = (
            mdv2_code(f"+{added} -{removed}")
            if (added or removed)
            else (mdv2_code("new") if f.get("created") else mdv2_code("edit"))
        )
        entry = f"• {stat}  {mdv2_bold(name)}"
        remaining = n - (shown + 1)
        more_reserve = (1 + utf16_len(mdv2_italic(f"… и ещё {remaining}"))) if remaining > 0 else 0
        if used + 1 + utf16_len(entry) + more_reserve > budget:
            lines.append(mdv2_italic(f"… и ещё {n - shown}"))
            break
        lines.append(entry)
        used += 1 + utf16_len(entry)
        shown += 1

    return _cap_mdv2_lines(lines, _MDV2_MAX_UTF16, footer_lines=footer)


def build_changes_keyboard(changes: PendingChanges) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✖️ Reject all", callback_data=f"chg:rej:{changes.cid}"),
                InlineKeyboardButton(text="✅ Accept all", callback_data=f"chg:acc:{changes.cid}"),
            ]
        ]
    )


def build_question_keyboard(q: PendingQuestion) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for idx, raw_opt in enumerate(q.options):
        opt = _sanitize_option_text(raw_opt)
        prefix = ""
        if q.is_multi_select:
            prefix = "✅ " if idx in q.selected_indices else "⬜ "
        label = _truncate_plain_utf16(prefix + opt, 60)
        rows.append([InlineKeyboardButton(text=label, callback_data=f"qopt:{q.qid}:{idx}")])
    bottom: list[InlineKeyboardButton] = []
    if q.is_multi_select:
        bottom.append(InlineKeyboardButton(text="📤 Отправить выбор", callback_data=f"qsub:{q.qid}"))
    bottom.append(InlineKeyboardButton(text="✍️ Свой ответ", callback_data=f"qcus:{q.qid}"))
    rows.append(bottom)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _displayed_question_option_indices(q: PendingQuestion) -> set[int]:
    shown: set[int] = set()
    if not q.options:
        return shown
    opt_used = 1  # blank separator line
    for i, raw_opt in enumerate(q.options):
        opt = _sanitize_option_text(raw_opt)
        esc_opt = _escape_mdv2_max_utf16(opt, _QUESTION_OPTION_DISPLAY_MAX_UTF16)
        entry = f"{i + 1}\\. {esc_opt}"
        if shown and opt_used + 1 + utf16_len(entry) > _QUESTION_OPTIONS_BLOCK_MAX_UTF16:
            break
        shown.add(i)
        opt_used += 1 + utf16_len(entry)
    return shown


def _question_answer_needs_confirm(
    q: PendingQuestion,
    indices: list[int],
    answer_text: str,
) -> bool:
    if not indices:
        return False
    shown = _displayed_question_option_indices(q)
    if any(idx not in shown for idx in indices):
        return True
    for idx in indices:
        opt = _sanitize_option_text(q.options[idx])
        if (
            utf16_len(opt) > _QUESTION_OPTION_DISPLAY_MAX_UTF16
            or utf16_len(escape_mdv2(opt)) > _QUESTION_OPTION_DISPLAY_MAX_UTF16
        ):
            return True
    if utf16_len(answer_text) > _QUESTION_OPTION_DISPLAY_MAX_UTF16:
        return True
    return False


def format_question_text(q: PendingQuestion, conv_title: str) -> str:
    mode = " (можно несколько)" if q.is_multi_select else ""
    safe_title = _truncate_plain_utf16(_sanitize_option_text(conv_title), 100)
    header_lines = [
        f"❓ {mdv2_bold(f'Вопрос от Antigravity{mode}')}",
        mdv2_italic(f"Чат: {safe_title}"),
        "",
    ]
    # Keep headroom (<= 3800) so answered suffixes appended on edit remain <= 4000 UTF-16.
    max_total = 3800
    header_len = utf16_len("\n".join(header_lines))
    opt_lines: list[str] = []
    if q.options:
        opt_used = 1  # blank separator line
        for i, raw_opt in enumerate(q.options, start=1):
            opt = _sanitize_option_text(raw_opt)
            esc_opt = _escape_mdv2_max_utf16(opt, _QUESTION_OPTION_DISPLAY_MAX_UTF16)
            entry = f"{i}\\. {esc_opt}"
            if opt_lines and opt_used + 1 + utf16_len(entry) > _QUESTION_OPTIONS_BLOCK_MAX_UTF16:
                rem = len(q.options) - (i - 1)
                opt_lines.append(mdv2_italic(f"… ещё {rem} вар."))
                break
            opt_lines.append(entry)
            opt_used += 1 + utf16_len(entry)

    opts_block_len = (1 + utf16_len("\n" + "\n".join(opt_lines))) if opt_lines else 0
    q_budget = max(120, max_total - header_len - opts_block_len)
    q_body = _escape_mdv2_max_utf16(_sanitize_option_text(q.question_text), q_budget)
    lines = header_lines + [q_body]
    if opt_lines:
        lines.append("")
        lines.extend(opt_lines)
    return _cap_mdv2_lines(lines, _MDV2_MAX_UTF16)


def _callable_accepts_arg(cb: Any) -> bool:
    if cb is None:
        return False
    try:
        sig = inspect.signature(cb)
    except (TypeError, ValueError):
        return False
    for p in sig.parameters.values():
        if p.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.VAR_POSITIONAL,
        ):
            return True
    return False


class BotHandlers:
    def __init__(
        self,
        bot: Bot,
        cfg: Config,
        state: BridgeState,
        ide: IDEController,
        watcher: TranscriptWatcher,
        on_sync_topics=None,
        on_trigger_poll=None,
        on_new_chat=None,
        on_open_chat_topic=None,
    ) -> None:
        self.bot = bot
        self.cfg = cfg
        self.state = state
        self.ide = ide
        self.watcher = watcher
        self.on_sync_topics = on_sync_topics
        self.on_trigger_poll = on_trigger_poll
        self.on_new_chat = on_new_chat
        self.on_open_chat_topic = on_open_chat_topic
        self._poll_accepts_reason: bool = _callable_accepts_arg(on_trigger_poll)
        self._inflight_questions: set[str] = set()
        self._inflight_changes: set[str] = set()
        self._inflight_pending_tokens: dict[str, object] = {}
        self._window_tokens: dict[str, str] = {}
        self._qconfirm_tokens: dict[str, dict[str, Any]] = {}
        self._unauth_cooldown: dict[tuple[str, int | None], float] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self.router = Router()
        self._register()

    def _spawn_bg(self, coro: Awaitable[Any], name: str = "") -> asyncio.Task[Any] | None:
        try:
            task = asyncio.create_task(coro)
        except Exception:
            log.debug("Failed scheduling background task (%s)", name, exc_info=True)
            close = getattr(coro, "close", None)
            if callable(close):
                close()
            return None
        self._bg_tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._bg_tasks.discard(t)
            if t.cancelled():
                return
            exc = t.exception()
            if exc is not None:
                log.warning("Background task %s failed: %s", name or "unnamed", exc, exc_info=exc)

        task.add_done_callback(_done)
        return task

    async def _save_state(self) -> None:
        await asyncio.to_thread(self.state.save)

    def _scrub_secrets(self, text: str) -> str:
        s = str(text)
        for attr in ("bot_token", "hook_server_token"):
            tok = getattr(self.cfg, attr, "") or ""
            if len(tok) >= 6 and tok in s:
                s = s.replace(tok, "[REDACTED]")
        return _TG_BOT_TOKEN_RE.sub("[REDACTED]", s)

    def _should_notify_unauth(self, kind: str, key: int | None) -> bool:
        now = time.monotonic()
        bucket = (kind, key)
        last = self._unauth_cooldown.get(bucket)
        if last is not None and (now - last) < _UNAUTH_COOLDOWN_SEC:
            return False
        if len(self._unauth_cooldown) >= _UNAUTH_COOLDOWN_MAX_SIZE:
            cutoff = now - _UNAUTH_COOLDOWN_SEC
            for k in [k for k, ts in self._unauth_cooldown.items() if ts <= cutoff]:
                self._unauth_cooldown.pop(k, None)
        if bucket in self._unauth_cooldown:
            self._unauth_cooldown.pop(bucket, None)
        self._unauth_cooldown[bucket] = now
        while len(self._unauth_cooldown) > _UNAUTH_COOLDOWN_MAX_SIZE:
            oldest = next(iter(self._unauth_cooldown))
            self._unauth_cooldown.pop(oldest, None)
        return True

    def _sweep_expired_qconfirms(self, now_ts: float | None = None) -> None:
        now = time.time() if now_ts is None else now_ts
        for tok in [
            k
            for k, v in list(self._qconfirm_tokens.items())
            if (now - float(v.get("ts", 0))) > _CUSTOM_ANSWER_TTL_SEC
        ]:
            self._qconfirm_tokens.pop(tok, None)

    def _set_qconfirm_token(self, token: str, payload: dict[str, Any]) -> None:
        self._sweep_expired_qconfirms()
        if token in self._qconfirm_tokens:
            self._qconfirm_tokens.pop(token, None)
        self._qconfirm_tokens[token] = payload
        while len(self._qconfirm_tokens) > _TOKEN_MAP_MAX_SIZE:
            oldest = next(iter(self._qconfirm_tokens))
            self._qconfirm_tokens.pop(oldest, None)

    def _notify_poll(self, reason: str = "") -> None:
        cb = self.on_trigger_poll
        if cb is None:
            return
        try:
            res = cb(reason) if self._poll_accepts_reason else cb()
            if inspect.isawaitable(res):
                self._spawn_bg(res, name=f"poll:{reason}")
        except Exception:
            log.debug("Failed triggering poll (%s)", reason, exc_info=True)

    def _notify_topic_sync(self, reason: str = "") -> None:
        cb = self.on_sync_topics
        if cb is None:
            return

        async def _run() -> None:
            res = cb()
            if inspect.isawaitable(res):
                await res

        self._spawn_bg(_run(), name=f"topic_sync:{reason}")

    def _sweep_expired_prompts(self, now_ts: float | None = None) -> None:
        now = time.time() if now_ts is None else now_ts
        for uid in [
            k
            for k, v in list(self.state.awaiting_folder_path_for.items())
            if (now - float(v.get("ts", 0))) > _FOLDER_PROMPT_TTL_SEC
        ]:
            self.state.awaiting_folder_path_for.pop(uid, None)
        for uid in [
            k
            for k, v in list(self.state.awaiting_custom_answer_for.items())
            if (now - float(v.get("ts", 0))) > _CUSTOM_ANSWER_TTL_SEC
        ]:
            self.state.awaiting_custom_answer_for.pop(uid, None)

    def _is_path_allowed(self, raw_path: Path | str) -> tuple[bool, Path | None]:
        resolved = _safe_resolve_path(raw_path)
        if resolved is None:
            return False, None
        if getattr(self.cfg, "allow_unrestricted_fs", False):
            return True, resolved
        roots: list[Path] = []
        for candidate in self.cfg.projects_roots:
            r = _safe_resolve_path(candidate)
            if r is not None:
                roots.append(r)
        if not roots:
            return False, resolved
        allowed = any(resolved == r or resolved.is_relative_to(r) for r in roots)
        return allowed, resolved

    def _default_allowed_dir(self) -> Path:
        allowed, resolved = self._is_path_allowed(self.cfg.browser_default_dir)
        if allowed and resolved is not None and resolved.is_dir():
            return resolved
        for root in self.cfg.projects_roots:
            r = _safe_resolve_path(root)
            if r is not None and r.is_dir():
                return r
        for root in self.cfg.projects_roots:
            r = _safe_resolve_path(root)
            if r is not None:
                return r
        return resolved or self.cfg.browser_default_dir

    def _is_allowed(self, user_id: int | None) -> bool:
        if user_id is None or not self.cfg.allowed_user_ids:
            return False
        return user_id in self.cfg.allowed_user_ids

    def _is_authorized_chat(self, chat: Any) -> tuple[bool, bool, bool]:
        """Return (authorized, is_private, is_forum_chat)."""
        if not chat:
            return False, False, False
        is_private = getattr(chat, "type", None) == "private"
        is_forum_chat = bool(self.cfg.forum_chat_id and chat.id == self.cfg.forum_chat_id)
        return (is_private or is_forum_chat), is_private, is_forum_chat

    async def _answer_callback_safe(
        self,
        callback: CallbackQuery,
        text: str | None = None,
        show_alert: bool = False,
    ) -> None:
        try:
            await callback.answer(text=text, show_alert=show_alert)
        except TelegramBadRequest as exc:
            err_l = str(exc).lower()
            if (
                "query is too old" in err_l
                or "query id is invalid" in err_l
                or "response timeout" in err_l
            ):
                log.debug("Ignoring stale callback query error: %s", exc)
                return
            log.warning("callback.answer failed: %s", exc)
        except Exception as exc:
            log.debug("callback.answer unexpected error: %s", exc)

    async def _guard_message(self, message: Message) -> bool:
        uid = message.from_user.id if message.from_user else None
        chat = message.chat
        chat_ok, is_private, _ = self._is_authorized_chat(chat)
        if not chat_ok:
            if self._should_notify_unauth("msg_chat", uid):
                log.warning(
                    "Ignored message from unauthorized chat %s (type=%s, user=%s)",
                    chat.id if chat else None,
                    getattr(chat, "type", None) if chat else None,
                    uid,
                )
            return False
        if not self.cfg.allowed_user_ids:
            if is_private:
                raw_text = (getattr(message, "text", None) or "").strip()
                first_tok = raw_text.split(None, 1)[0] if raw_text else ""
                is_start = first_tok.partition("@")[0].casefold() == "/start"
                if is_start and self._should_notify_unauth("msg_setup", uid):
                    if uid is not None:
                        await message.answer(
                            f"🔒 {mdv2_bold('Доступ не настроен.')}\n"
                            f"ID not configured\\.\n"
                            f"Ваш Telegram User ID: {mdv2_code(str(uid))}",
                            parse_mode="MarkdownV2",
                        )
                    else:
                        await message.answer("🔒 ID not configured (не удалось определить Telegram User ID).")
            elif self._should_notify_unauth("msg_empty_cfg", chat.id):
                log.warning("ALLOWED_USER_IDS is empty; ignoring message in chat %s", chat.id)
            return False
        if not self._is_allowed(uid):
            if self._should_notify_unauth("msg_user", uid):
                log.warning("Blocked unauthorized user %s in chat %s", uid, chat.id)
                if is_private:
                    await message.answer("⛔ Нет доступа к этому боту.")
            return False
        if is_private:
            dirty = False
            if chat.id not in self.state.chat_ids:
                self.state.chat_ids.add(chat.id)
                dirty = True
            self.state.track_message(chat.id, message.message_id)
            dirty = True
            if dirty:
                await self._save_state()
        return True

    async def _guard_callback(self, callback: CallbackQuery) -> bool:
        uid = callback.from_user.id if callback.from_user else None
        chat = callback.message.chat if callback.message else None
        chat_ok, _, _ = self._is_authorized_chat(chat)
        if not chat_ok:
            if self._should_notify_unauth("cb_chat", uid):
                log.warning(
                    "Blocked callback from unauthorized chat %s (type=%s, user=%s)",
                    chat.id if chat else None,
                    getattr(chat, "type", None) if chat else None,
                    uid,
                )
                await self._answer_callback_safe(callback, "⛔ Нет доступа", show_alert=True)
            return False
        if not self._is_allowed(uid):
            if self._should_notify_unauth("cb_user", uid):
                log.warning("Blocked unauthorized callback user %s in chat %s", uid, chat.id if chat else None)
                await self._answer_callback_safe(callback, "⛔ Нет доступа", show_alert=True)
            return False
        return True

    def _active_focus_shortcut(self) -> str:
        return self.state.focus_shortcut or self.cfg.focus_chat_shortcut

    def _active_submit_key(self) -> str:
        return self.state.submit_key or self.cfg.submit_key

    def track_sent(self, chat_id: int, message_id: int, save: bool = True) -> None:
        if self.cfg.forum_chat_id and chat_id == self.cfg.forum_chat_id:
            return
        self.state.track_message(chat_id, message_id)
        if save:
            self.state.save()

    async def _track_sent_async(self, chat_id: int, message_id: int, save: bool = True) -> None:
        if self.cfg.forum_chat_id and chat_id == self.cfg.forum_chat_id:
            return
        self.state.track_message(chat_id, message_id)
        if save:
            await self._save_state()

    async def _delete_message_after(self, chat_id: int, message_id: int, delay: float) -> None:
        await asyncio.sleep(delay)
        try:
            await self.bot.delete_message(chat_id, message_id)
        except Exception:
            pass

    async def _send_message_with_fallback(
        self,
        chat_id: int,
        text: str,
        *,
        parse_mode: str | None = "MarkdownV2",
        reply_markup=None,
        reply_to_message_id: int | None = None,
        message_thread_id: int | None = None,
    ) -> Message:
        eff_tid = _normalize_thread_id(message_thread_id)
        cur_text = text
        cur_pm = parse_mode
        cur_reply = reply_to_message_id
        retried_parse = False
        retried_reply = False

        while True:
            kwargs: dict[str, Any] = {}
            if cur_pm is not None:
                kwargs["parse_mode"] = cur_pm
            if reply_markup is not None:
                kwargs["reply_markup"] = reply_markup
            if cur_reply is not None:
                kwargs["reply_to_message_id"] = cur_reply
            elif eff_tid is not None:
                kwargs["message_thread_id"] = eff_tid
            try:
                return await self.bot.send_message(chat_id, cur_text, **kwargs)
            except TelegramBadRequest as exc:
                err_l = str(exc).lower()
                if cur_reply is not None and not retried_reply and _is_not_found_reply_error(err_l):
                    log.debug("Reply target %s not found in %s; retrying without reply_to", cur_reply, chat_id)
                    cur_reply = None
                    retried_reply = True
                    continue
                if cur_pm and not retried_parse and "can't parse entities" in err_l:
                    log.warning("MarkdownV2 parse failed on send_message (%s); retrying plain text", exc)
                    cur_text = mdv2_to_plain_fallback(cur_text)
                    cur_pm = None
                    retried_parse = True
                    continue
                raise

    async def send_temp_info(
        self,
        chat_id: int,
        text: str,
        reply_to_message_id: int | None = None,
        parse_mode: str | None = "MarkdownV2",
        delay: float | None = None,
        message_thread_id: int | None = None,
    ) -> Message:
        msg = await self._send_message_with_fallback(
            chat_id,
            text,
            parse_mode=parse_mode,
            reply_to_message_id=reply_to_message_id,
            message_thread_id=message_thread_id,
        )
        d = self.cfg.info_delete_delay_sec if delay is None else delay
        self._spawn_bg(self._delete_message_after(chat_id, msg.message_id, d), name="delete_temp_info")
        return msg

    async def _send_mdv2(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup=None,
        message_thread_id: int | None = None,
        reply_to_message_id: int | None = None,
        track: bool = True,
    ) -> Message:
        msg = await self._send_message_with_fallback(
            chat_id,
            text,
            parse_mode="MarkdownV2",
            reply_markup=reply_markup,
            message_thread_id=message_thread_id,
            reply_to_message_id=reply_to_message_id,
        )
        if track:
            await self._track_sent_async(chat_id, msg.message_id)
        return msg

    async def send_tracked_message(
        self,
        chat_id: int,
        text: str,
        parse_mode: str | None = None,
        reply_markup=None,
        message_thread_id: int | None = None,
        reply_to_message_id: int | None = None,
    ) -> Message:
        msg = await self._send_message_with_fallback(
            chat_id,
            text,
            parse_mode=parse_mode,
            reply_markup=reply_markup,
            message_thread_id=message_thread_id,
            reply_to_message_id=reply_to_message_id,
        )
        await self._track_sent_async(chat_id, msg.message_id)
        return msg

    async def _edit_mdv2(self, msg: Message, text: str, reply_markup=None) -> None:
        try:
            await msg.edit_text(text, parse_mode="MarkdownV2", reply_markup=reply_markup)
        except TelegramBadRequest as exc:
            err_l = str(exc).lower()
            if "can't parse entities" in err_l:
                log.warning("MarkdownV2 parse failed on edit_text (%s); retrying plain text", exc)
                try:
                    await msg.edit_text(mdv2_to_plain_fallback(text), reply_markup=reply_markup)
                except TelegramBadRequest as exc2:
                    if _is_ignorable_edit_error(str(exc2).lower()):
                        return
                    raise
                return
            if _is_ignorable_edit_error(err_l):
                log.debug("Ignoring non-fatal edit_text error: %s", exc)
                return
            raise

    async def _edit_message_by_id_mdv2(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup=None,
    ) -> None:
        try:
            await self.bot.edit_message_text(
                text=text,
                chat_id=chat_id,
                message_id=message_id,
                parse_mode="MarkdownV2",
                reply_markup=reply_markup,
            )
        except TelegramBadRequest as exc:
            err_l = str(exc).lower()
            if "can't parse entities" in err_l:
                log.warning("MarkdownV2 parse failed on edit_message_text (%s); retrying plain text", exc)
                try:
                    await self.bot.edit_message_text(
                        text=mdv2_to_plain_fallback(text),
                        chat_id=chat_id,
                        message_id=message_id,
                        reply_markup=reply_markup,
                    )
                except TelegramBadRequest as exc2:
                    if _is_ignorable_edit_error(str(exc2).lower()):
                        return
                    log.debug("Ignoring edit_message_text fallback error: %s", exc2)
                return
            if _is_ignorable_edit_error(err_l):
                log.debug("Ignoring non-fatal edit_message_text error: %s", exc)
                return
            log.warning("edit_message_text failed for %s/%s: %s", chat_id, message_id, exc)
        except Exception as exc:
            log.debug("edit_message_text unexpected error for %s/%s: %s", chat_id, message_id, exc)

    async def _reply_mdv2(self, message: Message, text: str, reply_markup=None) -> Message:
        return await self._send_message_with_fallback(
            message.chat.id,
            text,
            parse_mode="MarkdownV2",
            reply_markup=reply_markup,
            reply_to_message_id=message.message_id,
            message_thread_id=message.message_thread_id,
        )

    async def clear_chat_history(self, chat_id: int, extra_ids: list[int] | None = None) -> int:
        if self.cfg.forum_chat_id and chat_id == self.cfg.forum_chat_id:
            return 0
        ids = self.state.pop_chat_messages(chat_id)
        if extra_ids:
            for mid in extra_ids:
                if mid not in ids:
                    ids.append(mid)
        await self._save_state()
        if not ids:
            return 0
        deleted = 0
        for i in range(0, len(ids), 100):
            batch = ids[i : i + 100]
            try:
                await self.bot.delete_messages(chat_id, batch)
                deleted += len(batch)
            except Exception:
                for mid in batch:
                    try:
                        await self.bot.delete_message(chat_id, mid)
                        deleted += 1
                    except Exception:
                        pass
        return deleted

    def _active_window_keys(self, windows: Iterable[IDEWindow] | None = None) -> list[str]:
        keys = set(self.state.window_topics.keys())
        if windows:
            keys.update(window_key_for(w) for w in windows)
        return list(keys)

    def _ensure_styles_for_windows(
        self, windows: list[IDEWindow], *, save: bool = True
    ) -> dict[str, WindowStyle]:
        active_keys = self._active_window_keys(windows)
        result: dict[str, WindowStyle] = {}
        dirty = False
        for w in windows:
            wk = window_key_for(w)
            st, changed = self.state.ensure_window_style(wk, active_keys=active_keys)
            result[wk] = st
            if changed:
                dirty = True
        if dirty and save:
            self.state.save()
        return result

    async def _ensure_styles_for_windows_async(
        self, windows: list[IDEWindow]
    ) -> dict[str, WindowStyle]:
        active_keys = self._active_window_keys(windows)
        result: dict[str, WindowStyle] = {}
        dirty = False
        for w in windows:
            wk = window_key_for(w)
            st, changed = self.state.ensure_window_style(wk, active_keys=active_keys)
            result[wk] = st
            if changed:
                dirty = True
        if dirty:
            await self._save_state()
        return result

    def _window_display(
        self,
        win: IDEWindow,
        styles_map: dict[str, WindowStyle] | None = None,
        *,
        include_icon: bool = True,
        active_keys: Iterable[str] | None = None,
    ) -> str:
        wk = window_key_for(win)
        style = styles_map.get(wk) if styles_map else None
        if style is None:
            keys = set(active_keys or self.state.window_topics.keys())
            keys.add(wk)
            style, changed = self.state.ensure_window_style(wk, active_keys=list(keys))
            if changed:
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    self.state.save()
                else:
                    self._spawn_bg(self._save_state(), name="save_style")
        prefix = f"#{win.index} 🗕 " if win.is_minimized else f"#{win.index} "
        if win.project_name:
            base = win.project_name if win.title == win.project_name else f"{win.project_name} ({win.title})"
        else:
            base = f"🪟 {win.title or 'Без названия'}"
        return f"{prefix}{format_window_badge(style, base, include_icon=include_icon)}"

    async def send_last_ide_messages(
        self,
        chat_id: int,
        win: IDEWindow | None,
        message_thread_id: int | None = None,
        *,
        windows: list[IDEWindow] | None = None,
    ) -> None:
        eff_tid = _normalize_thread_id(message_thread_id)
        proj_path = win.project_path if win else None
        proj_name = win.project_name if win else None
        conv = await asyncio.to_thread(
            self.watcher.find_conversation_for_project, proj_path, proj_name
        )
        if not conv or not _is_valid_conv_id(conv.conv_id):
            await self.send_temp_info(
                chat_id,
                escape_mdv2("ℹ️ Для этого окна пока не найдено сообщений чата."),
                message_thread_id=eff_tid,
            )
            return

        msgs = await asyncio.to_thread(self.watcher.get_last_messages, conv.conv_id, 5)
        if not msgs:
            await self.send_temp_info(
                chat_id,
                escape_mdv2("ℹ️ В найденном чате пока нет сообщений."),
                message_thread_id=eff_tid,
            )
            return

        if win:
            win_list = windows if windows is not None else await self.ide.list_windows()
            active_keys = self._active_window_keys(win_list or [win])
            wk = window_key_for(win)
            style, changed = self.state.ensure_window_style(wk, active_keys=active_keys)
            if changed:
                await self._save_state()
            base_label = proj_name if proj_name else f"🪟 {win.title}"
            label = format_window_badge(style, base_label)
            header = _cap_mdv2_lines(
                [
                    mdv2_bold(_truncate_plain_utf16(label, 200)),
                    mdv2_italic(
                        f"Чат: {_truncate_plain_utf16(conv.title, 120)} (последние {len(msgs)} сообщ.)"
                    ),
                ]
            )
        else:
            header = _cap_mdv2_lines(
                [
                    f"🗂 {mdv2_bold('Antigravity')}",
                    mdv2_italic(
                        f"Чат: {_truncate_plain_utf16(conv.title, 120)} (последние {len(msgs)} сообщ.)"
                    ),
                ]
            )
        await self.send_tracked_message(
            chat_id, header, parse_mode="MarkdownV2", message_thread_id=eff_tid
        )

        for m in msgs:
            if m.role == "user":
                for chunk in _split_mdv2_blockquote_chunks(m.text, max_utf16=_MDV2_BLOCKQUOTE_MAX_UTF16):
                    try:
                        await self.send_tracked_message(
                            chat_id,
                            mdv2_blockquote(chunk),
                            parse_mode="MarkdownV2",
                            message_thread_id=eff_tid,
                        )
                    except Exception:
                        log.exception("Failed sending user history chunk to %s", chat_id)
            else:
                for chunk in split_markdown_to_mdv2(
                    m.text, header_prefix_mdv2=f"🤖 {mdv2_bold('Antigravity:')}\n"
                ):
                    try:
                        await self.send_tracked_message(
                            chat_id,
                            chunk,
                            parse_mode="MarkdownV2",
                            message_thread_id=eff_tid,
                        )
                    except Exception:
                        log.exception("Failed sending history chunk to %s", chat_id)

    async def _panel_text_and_kb(
        self,
        *,
        target_title: str | None = None,
        target_index: int | None = None,
        conv_id: str | None = None,
    ) -> tuple[str, InlineKeyboardMarkup]:
        """Unified live Antigravity IDE Remote dashboard."""
        eff_title = self.state.target_window_title if target_title is None else target_title
        eff_index = self.state.target_window_index if target_title is None and target_index is None else target_index
        windows = await self.ide.list_windows()
        target = self.ide.resolve_target_window(windows, eff_title, eff_index)
        chat_state = await self.ide.read_chat_state(target.title if target else None)
        resolved_cid = await self._resolve_conv_id_for_context(target, explicit_conv_id=conv_id)

        lines = [mdv2_bold("🎛 Antigravity IDE Remote"), ""]
        if target:
            styles_map = await self._ensure_styles_for_windows_async(windows)
            t_label = self._window_display(target, styles_map)
            lines.append(
                f"🪟 {mdv2_bold('Окно:')} {escape_mdv2(_truncate_plain_utf16(t_label, 140))} "
                f"{mdv2_italic(f'({len(windows)} откр.)')}"
            )
            if target.project_path:
                lines.append(f"📁 {mdv2_bold('Путь:')} {mdv2_code(_truncate_plain_utf16(target.project_path, 220))}")
        else:
            lines.append(f"🪟 {mdv2_bold('Окно:')} {mdv2_italic('Antigravity IDE не запущен')}")

        conv_title = ""
        if conv_id and _is_valid_conv_id(conv_id):
            conv_title = await asyncio.to_thread(self.watcher.get_conversation_title, conv_id)
        if not conv_title:
            conv_title = chat_state.get("conversation") or ""
        if not conv_title and resolved_cid and _is_valid_conv_id(resolved_cid):
            conv_title = await asyncio.to_thread(self.watcher.get_conversation_title, resolved_cid)
        if conv_title:
            lines.append(f"💬 {mdv2_bold('Чат:')} {mdv2_italic(_truncate_plain_utf16(conv_title, 140))}")

        model_str = (chat_state.get("model") or "").split(".", 1)[0].strip()
        mode_str = (chat_state.get("permission_mode") or "").split(".", 1)[0].strip()
        if model_str or mode_str:
            parts = []
            if model_str:
                parts.append(f"🧠 {mdv2_bold(_truncate_plain_utf16(model_str, 80))}")
            if mode_str:
                parts.append(f"⚡ {mdv2_code(_truncate_plain_utf16(mode_str, 40))}")
            lines.append("  ·  ".join(parts))

        pulse = chat_state.get("status_pulse") or ""
        if pulse and not conv_id:
            m_ctx = re.search(r"context:\s*([0-9.]+[kKmM]?\s*/\s*[0-9.]+[kKmM]?)", pulse)
            m_pct = re.search(r"(\d+%)", pulse)
            m_q = re.search(r"Q\s*(\d+%)", pulse)
            parts_p = []
            if m_ctx:
                ctx_s = m_ctx.group(1)
                if m_pct:
                    ctx_s += f" ({m_pct.group(1)})"
                parts_p.append(ctx_s)
            if m_q:
                parts_p.append(f"Q {m_q.group(1)}")
            clean_pulse = (
                "  ·  ".join(parts_p)
                if parts_p
                else _truncate_plain_utf16(pulse.replace("pulse AGY ·", "").strip(), 60)
            )
            lines.append(f"📊 {mdv2_bold('Контекст:')} {mdv2_code(clean_pulse)}")
        elif resolved_cid and _is_valid_conv_id(resolved_cid):
            st = await asyncio.to_thread(self.watcher.get_conversation_context_stats, resolved_cid)
            if st and st["context_tokens"]:
                lines.append(
                    f"📊 {mdv2_bold('Контекст:')} {mdv2_code(_fmt_tokens(st['context_tokens']) + ' ток.')} "
                    f"\\({escape_mdv2(st['model'])}\\)"
                )

        badges = []
        if target and not chat_state.get("ok"):
            badges.append("🟡 Свёрнуто / другой рабочий стол")
        elif chat_state.get("is_running"):
            badges.append("🔄 Генерирует…")
        else:
            badges.append("🟢 Готов")
        if chat_state.get("has_accept_all"):
            badges.append("📝 Есть правки")
        lines.append(f"{mdv2_bold('Статус:')} {escape_mdv2('  ·  '.join(badges))}")
        submit_mode = escape_mdv2("авто-отправка" if self.state.auto_submit else "черновик")
        lines.append(
            f"{mdv2_italic('Ввод:')} {submit_mode} "
            f"\\({mdv2_code(self._active_submit_key())}\\) · "
            f"{mdv2_italic('Зеркало:')} {'вкл' if self.state.mirror_enabled else 'выкл'}"
        )

        rows: list[list[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton(text="✨ Новый чат", callback_data="ide:newchat"),
                InlineKeyboardButton(text="⏹ Стоп / Esc", callback_data="ide:stop"),
            ]
        ]
        if chat_state.get("has_accept_all"):
            rows.append(
                [
                    InlineKeyboardButton(text="✖️ Reject all", callback_data="ide:rejall"),
                    InlineKeyboardButton(text="✅ Accept all", callback_data="ide:accall"),
                ]
            )
        rows.extend(
            [
                [
                    InlineKeyboardButton(text="↩️ Undo", callback_data="ide:undo_ask"),
                    InlineKeyboardButton(text="🔀 Fork", callback_data="ide:fork"),
                    InlineKeyboardButton(text="🔍 Review", callback_data="ide:review"),
                ],
                [
                    InlineKeyboardButton(text="🧠 Модель", callback_data="act:models"),
                    InlineKeyboardButton(text="⚡ Режим", callback_data="act:modes"),
                ],
                [
                    InlineKeyboardButton(text="🪟 Окна", callback_data="act:windows"),
                    InlineKeyboardButton(text="💬 Чаты", callback_data="act:chats"),
                    InlineKeyboardButton(text="📂 Папка", callback_data="act:openmenu"),
                ],
                [
                    InlineKeyboardButton(text="📈 Квоты", callback_data="act:quota"),
                    InlineKeyboardButton(text="⚙️ Ещё", callback_data="act:settings"),
                ],
                [
                    InlineKeyboardButton(text="🔄 Обновить пульт", callback_data="act:panel"),
                ],
            ]
        )
        return _cap_mdv2_lines(lines, _MDV2_MAX_UTF16), InlineKeyboardMarkup(inline_keyboard=rows)

    def _back_row(self) -> list[InlineKeyboardButton]:
        return [InlineKeyboardButton(text="⬅️ К пульту", callback_data="act:panel")]

    def _fetch_quota_sync(self) -> tuple[bool, dict | str]:
        if not self.cfg.agy_cli.exists():
            return False, f"CLI не найден: {self.cfg.agy_cli.name}"
        env = dict(os.environ)
        for secret_key in _QUOTA_SCRUB_ENV_KEYS:
            env.pop(secret_key, None)
        try:
            proc = subprocess.run(
                [str(self.cfg.agy_cli), "usage", "--json"],
                capture_output=True,
                text=True,
                timeout=15,
                env=env,
            )
        except subprocess.TimeoutExpired:
            return False, "Таймаут запроса квот (agy usage)."
        except Exception as exc:
            return False, f"Ошибка вызова agy usage ({type(exc).__name__})."
        if proc.returncode != 0:
            err = self._scrub_secrets((proc.stderr or proc.stdout).strip())
            return False, f"agy usage завершился с ошибкой: {err[:200]}"
        try:
            data = json.loads(proc.stdout)
        except Exception as exc:
            return False, f"Не удалось разобрать JSON от agy usage ({type(exc).__name__})."
        return True, data

    async def _resolve_conv_id_for_context(
        self,
        target: IDEWindow | None,
        *,
        explicit_conv_id: str | None = None,
    ) -> str | None:
        if explicit_conv_id:
            return explicit_conv_id if _is_valid_conv_id(explicit_conv_id) else None
        # Respect manual mirror selection only in DM mode; in forum mode it is unused
        if not self.cfg.forum_chat_id and self.state.selected_conversation_id != "auto":
            sel = self.state.selected_conversation_id
            return sel if _is_valid_conv_id(sel) else None
        if target and target.project_path:
            ws_last = await self.ide.read_workspace_last_conversations()
            active_cid = ws_last.get(str(target.project_path).rstrip("/") or "/")
            if active_cid and _is_valid_conv_id(active_cid):
                return active_cid
        proj_path = target.project_path if target else None
        proj_name = target.project_name if target else None
        conv = await asyncio.to_thread(
            self.watcher.find_conversation_for_project, proj_path, proj_name
        )
        if conv and _is_valid_conv_id(conv.conv_id):
            return conv.conv_id
        return None

    async def _quota_and_context_text_and_kb(
        self,
        *,
        target_title: str | None = None,
        target_index: int | None = None,
        conv_id: str | None = None,
    ) -> tuple[str, InlineKeyboardMarkup]:
        eff_title = self.state.target_window_title if target_title is None else target_title
        eff_index = self.state.target_window_index if target_title is None and target_index is None else target_index
        windows = await self.ide.list_windows()
        target = self.ide.resolve_target_window(windows, eff_title, eff_index)
        resolved_conv_id = await self._resolve_conv_id_for_context(
            target, explicit_conv_id=conv_id
        )

        lines = [mdv2_bold("📈 Квоты моделей и контекст окна"), ""]
        if target:
            styles_map = await self._ensure_styles_for_windows_async(windows)
            lines.append(
                f"{mdv2_bold('Окно:')} {escape_mdv2(_truncate_plain_utf16(self._window_display(target, styles_map), 140))}"
            )
        else:
            lines.append(f"{mdv2_bold('Окно:')} {mdv2_italic('не определено')}")

        if resolved_conv_id and _is_valid_conv_id(resolved_conv_id):
            stats = await asyncio.to_thread(
                self.watcher.get_conversation_context_stats, resolved_conv_id
            )
            title = await asyncio.to_thread(
                self.watcher.get_conversation_title, resolved_conv_id
            )
            lines.append(f"{mdv2_bold('Чат:')} {mdv2_italic(_truncate_plain_utf16(title, 120))}")
            if stats:
                ctx = stats["context_tokens"]
                lines.append(f"{mdv2_bold('Модель:')} {mdv2_code(_truncate_plain_utf16(stats['model'], 80))}")
                lines.append(
                    f"{mdv2_bold('Контекст:')} {mdv2_bold(_fmt_tokens(ctx))} токенов "
                    f"\\({mdv2_code(_fmt_tokens(stats['input_tokens']))} новых \\+ "
                    f"{mdv2_code(_fmt_tokens(stats['cache_read_tokens']))} кэш\\)"
                )
                lines.append(
                    f"{mdv2_bold('Выход (посл./всего):')} {mdv2_code(_fmt_tokens(stats['last_output_tokens']))} / "
                    f"{mdv2_code(_fmt_tokens(stats['total_output_tokens']))}"
                )
                lines.append(
                    f"{mdv2_bold('Сообщений:')} {stats['user_messages']} 👤 / {stats['assistant_messages']} 🤖 "
                    f"\\(шагов: {stats['total_steps']}, лог: {escape_mdv2(format_size(stats['transcript_bytes']))}\\)"
                )
            else:
                lines.append(f"{mdv2_bold('Контекст:')} {mdv2_italic('нет данных о токенах')}")
        else:
            lines.append(f"{mdv2_bold('Контекст:')} {mdv2_italic('чат не найден')}")

        lines.extend(["", mdv2_bold("🔋 Оставшиеся квоты аккаунта")])
        ok, payload = await asyncio.to_thread(self._fetch_quota_sync)
        if not ok:
            lines.append(f"⚠️ {mdv2_italic(_truncate_plain_utf16(str(payload), 250))}")
        else:
            groups = (
                payload.get("command", {}).get("data", {}).get("groups", [])
                if isinstance(payload, dict)
                else []
            )
            if not groups:
                lines.append(mdv2_italic("Нет данных о квотах."))
            for g in groups:
                gname = _truncate_plain_utf16(str(g.get("name") or "Models"), 80)
                lines.append(f"\n{mdv2_bold(gname)}")
                for b in g.get("buckets") or []:
                    frac = float(b.get("remaining_fraction", 0.0))
                    pct = round(frac * 100)
                    window = b.get("window")
                    wlabel = "5ч" if window == "5h" else ("Неделя" if window == "weekly" else str(b.get("name", "")))
                    reset = _fmt_reset_time(b.get("reset_time"))
                    reset_part = f"  {mdv2_italic(f'(до {reset})')}" if reset else ""
                    lines.append(
                        f"  {escape_mdv2(_truncate_plain_utf16(wlabel, 30))}: "
                        f"{mdv2_code(f'{_progress_bar(frac)} {pct}%')}{reset_part}"
                    )

        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🔄 Обновить", callback_data="act:quota")],
                self._back_row(),
            ]
        )
        return _cap_mdv2_lines(lines, _MDV2_MAX_UTF16), kb

    def _forum_topic_url(self, thread_id: int) -> str | None:
        cid = self.cfg.forum_chat_id
        if not cid:
            return None
        s = str(cid)
        if s.startswith("-100"):
            internal = s[4:]
        elif s.startswith("-"):
            internal = s[1:]
        else:
            internal = s
        return f"https://t.me/c/{internal}/{int(thread_id)}"

    async def _windows_text_and_kb(
        self,
        *,
        windows: list[IDEWindow] | None = None,
    ) -> tuple[str, InlineKeyboardMarkup]:
        if windows is None and self.cfg.forum_chat_id and self.on_sync_topics:
            try:
                await self.on_sync_topics()
            except Exception:
                log.debug("on_sync_topics failed in _windows_text_and_kb", exc_info=True)
        win_list = windows if windows is not None else await self.ide.list_windows()
        target = self.ide.resolve_target_window(
            win_list, self.state.target_window_title, self.state.target_window_index
        )
        rows: list[list[InlineKeyboardButton]] = []
        subtitle = (
            mdv2_italic("Нажмите на окно — откроется его топик; 🎯 Фокус — сфокусировать окно IDE и выбрать его по умолчанию для ЛС/General.")
            if self.cfg.forum_chat_id
            else mdv2_italic("Нажмите на окно — переключить чат (очистит историю и загрузит 5 последних сообщений); 🎯 Фокус — сфокусировать окно IDE без очистки.")
        )
        lines = [
            mdv2_bold("🪟 Окна Antigravity IDE"),
            subtitle,
            "",
        ]
        if not win_list:
            lines.append(mdv2_italic("Нет открытых окон или Antigravity IDE не запущен."))
        else:
            styles_map = await self._ensure_styles_for_windows_async(win_list)
            for w in win_list:
                wkey = window_key_for(w)
                is_sel = bool(target and window_key_for(target) == wkey)
                mark = "✅ " if is_sel else ""
                w_label = self._window_display(w, styles_map)
                proj_info = (
                    f" — {mdv2_code(_truncate_plain_utf16(w.project_path, 160))}"
                    if w.project_path
                    else ""
                )
                lines.append(f"{mark}{escape_mdv2(_truncate_plain_utf16(w_label, 120))}{proj_info}")
                btn_label = _truncate_plain_utf16(f"{mark}{w_label}", 55)
                tok = uuid.uuid4().hex[:8]
                self.state.set_bounded_token(self._window_tokens, tok, wkey, max_size=_TOKEN_MAP_MAX_SIZE)
                if self.cfg.forum_chat_id:
                    winfo = self.state.window_topics.get(wkey)
                    if winfo and winfo.get("thread_id"):
                        url = self._forum_topic_url(int(winfo["thread_id"]))
                        if url:
                            rows.append(
                                [
                                    InlineKeyboardButton(text=btn_label, url=url),
                                    InlineKeyboardButton(text="🎯 Фокус", callback_data=f"win:{tok}"),
                                ]
                            )
                            continue
                    rows.append([InlineKeyboardButton(text=btn_label, callback_data=f"win:{tok}")])
                else:
                    rows.append(
                        [
                            InlineKeyboardButton(text=btn_label, callback_data=f"win:{tok}"),
                            InlineKeyboardButton(text="🎯 Фокус", callback_data=f"winf:{tok}"),
                        ]
                    )
        rows.append(
            [
                InlineKeyboardButton(text="➕ Новое окно", callback_data="act:newwin"),
                InlineKeyboardButton(text="📂 Открыть папку", callback_data="act:openmenu"),
            ]
        )
        rows.append([InlineKeyboardButton(text="🔄 Обновить список", callback_data="act:windows")])
        rows.append(self._back_row())
        return _cap_mdv2_lines(lines, _MDV2_MAX_UTF16), InlineKeyboardMarkup(inline_keyboard=rows)

    async def _open_menu_text_and_kb(self) -> tuple[str, InlineKeyboardMarkup]:
        projects = await asyncio.to_thread(self.ide.list_recent_projects, limit=14)
        rows: list[list[InlineKeyboardButton]] = []
        for p in projects:
            allowed, resolved = self._is_path_allowed(p)
            if not allowed or resolved is None:
                continue
            tok = uuid.uuid4().hex[:8]
            self.state.set_bounded_token(
                self.state.recent_folder_tokens, tok, str(resolved), max_size=_TOKEN_MAP_MAX_SIZE
            )
            label = _truncate_plain_utf16(f"📁 {resolved.name}", 55)
            rows.append(
                [
                    InlineKeyboardButton(text=label, callback_data=f"opn:{tok}:n"),
                    InlineKeyboardButton(text="в тек.", callback_data=f"opn:{tok}:r"),
                ]
            )

        rows.append(
            [
                InlineKeyboardButton(text="🗂 Обзор папок", callback_data="act:browse_root"),
                InlineKeyboardButton(text="⌨️ Ввести путь", callback_data="act:askpath"),
            ]
        )
        rows.append(self._back_row())
        text = (
            f"{mdv2_bold('📂 Открыть проект / папку')}\n\n"
            f"Нажмите на проект — откроется {mdv2_bold('в новом окне')}, "
            f"или {mdv2_bold('в тек.')} — в текущем\\.\n"
            f"Команда: {mdv2_code('/open /путь/к/папке')}"
        )
        return text, InlineKeyboardMarkup(inline_keyboard=rows)

    async def _browser_text_and_kb(self, directory: Path) -> tuple[str, InlineKeyboardMarkup]:
        allowed, resolved = self._is_path_allowed(directory)
        start_dir = resolved if (allowed and resolved is not None) else self._default_allowed_dir()
        cur, subdirs = await asyncio.to_thread(self.ide.browse_dir, start_dir, limit=20)
        cur_allowed, cur_resolved = self._is_path_allowed(cur)
        if not cur_allowed or cur_resolved is None:
            cur = self._default_allowed_dir()
            subdirs = []
        else:
            cur = cur_resolved

        cur_tok = uuid.uuid4().hex[:8]
        self.state.set_bounded_token(
            self.state.folder_browser_paths, cur_tok, str(cur), max_size=_TOKEN_MAP_MAX_SIZE
        )
        rows: list[list[InlineKeyboardButton]] = [
            [InlineKeyboardButton(text="✅ Открыть здесь (новое окно)", callback_data=f"opb:{cur_tok}:n")],
            [InlineKeyboardButton(text="↗️ Открыть здесь (текущее)", callback_data=f"opb:{cur_tok}:r")],
        ]
        if cur.parent != cur and self._is_path_allowed(cur.parent)[0]:
            par_tok = uuid.uuid4().hex[:8]
            self.state.set_bounded_token(
                self.state.folder_browser_paths, par_tok, str(cur.parent), max_size=_TOKEN_MAP_MAX_SIZE
            )
            rows.append([InlineKeyboardButton(text="⬆️ .. (наверх)", callback_data=f"br:{par_tok}")])

        pair: list[InlineKeyboardButton] = []
        for d in subdirs:
            d_allowed, d_resolved = self._is_path_allowed(d)
            if not d_allowed or d_resolved is None:
                continue
            tok = uuid.uuid4().hex[:8]
            self.state.set_bounded_token(
                self.state.folder_browser_paths, tok, str(d_resolved), max_size=_TOKEN_MAP_MAX_SIZE
            )
            label = _truncate_plain_utf16(f"📁 {d_resolved.name}", 26)
            pair.append(InlineKeyboardButton(text=label, callback_data=f"br:{tok}"))
            if len(pair) == 2:
                rows.append(pair)
                pair = []
        if pair:
            rows.append(pair)
        rows.append([InlineKeyboardButton(text="⬅️ К проектам", callback_data="act:openmenu")])

        text = f"{mdv2_bold('🗂 Обзор папок')}\n{mdv2_code(_truncate_plain_utf16(str(cur), 300))}"
        return text, InlineKeyboardMarkup(inline_keyboard=rows)

    async def _chats_text_and_kb(
        self,
        *,
        target_title: str | None = None,
        target_index: int | None = None,
        target_wkey: str | None = None,
    ) -> tuple[str, InlineKeyboardMarkup]:
        if self.cfg.forum_chat_id:
            windows = await self.ide.list_windows()
            target: IDEWindow | None = None
            if target_wkey:
                norm_wk = _norm_wkey_str(target_wkey)
                target = next(
                    (w for w in windows if _norm_wkey_str(window_key_for(w)) == norm_wk),
                    None,
                )
            if target is None:
                eff_title = self.state.target_window_title if target_title is None else target_title
                eff_index = (
                    self.state.target_window_index
                    if target_title is None and target_index is None
                    else target_index
                )
                target = self.ide.resolve_target_window(windows, eff_title, eff_index)
            if target is None and windows:
                target = windows[0]

            rows: list[list[InlineKeyboardButton]] = []
            if not target or not target.project_path:
                body = (
                    f"{mdv2_bold('💬 Чаты окна IDE')}\n\n"
                    f"{mdv2_italic('У выбранного окна нет открытой папки проекта — список чатов недоступен.')}"
                )
                rows.append(
                    [
                        InlineKeyboardButton(text="✨ Новый чат", callback_data="ide:newchat"),
                        InlineKeyboardButton(text="🪟 Окна", callback_data="act:windows"),
                    ]
                )
                rows.append(self._back_row())
                return body, InlineKeyboardMarkup(inline_keyboard=rows)

            styles_map = await self._ensure_styles_for_windows_async(windows)
            wkey = window_key_for(target)
            ws_path = str(target.project_path).rstrip("/") or "/"
            style = styles_map.get(wkey)
            w_badge = format_window_badge(style, target.project_name or target.title)
            convs = await asyncio.to_thread(
                self.watcher.list_project_conversations, ws_path, 20
            )
            ws_last = await self.ide.read_workspace_last_conversations()
            active_cid = ws_last.get(ws_path) or ""

            lines = [
                f"💬 {mdv2_bold('Чаты проекта')}: {escape_mdv2(_truncate_plain_utf16(w_badge, 120))}",
                mdv2_italic("🟢 активен · 💬 топик открыт · 🔒 закрыт · ➕ создать топик"),
                "",
            ]
            if not convs:
                lines.append(mdv2_italic("В этом проекте пока нет чатов."))
            for meta in convs:
                if not _is_valid_conv_id(meta.conv_id):
                    continue
                title = meta.title or await asyncio.to_thread(
                    self.watcher.get_conversation_title, meta.conv_id
                )
                if not title or title == meta.conv_id[:8]:
                    title = "Новый чат"
                active_mark = "🟢 " if meta.conv_id == active_cid else ("🔄 " if meta.is_running else "")
                cinfo = self.state.chat_topics.get(meta.conv_id)
                if cinfo and cinfo.get("thread_id"):
                    tid = int(cinfo["thread_id"])
                    url = self._forum_topic_url(tid)
                    t_mark = "🔒 " if cinfo.get("closed") else "💬 "
                    btn_label = _truncate_plain_utf16(f"{active_mark}{t_mark}{title}", 55)
                    if url:
                        rows.append([InlineKeyboardButton(text=btn_label, url=url)])
                        continue
                tok = uuid.uuid4().hex[:8]
                self.state.set_bounded_token(
                    self.state.chat_tokens, tok, meta.conv_id, max_size=_TOKEN_MAP_MAX_SIZE
                )
                btn_label = _truncate_plain_utf16(f"➕ {active_mark}{title}", 55)
                rows.append([InlineKeyboardButton(text=btn_label, callback_data=f"ctop:{tok}")])

            rows.append(
                [
                    InlineKeyboardButton(text="✨ Новый чат", callback_data="ide:newchat"),
                    InlineKeyboardButton(text="🔄 Обновить", callback_data="act:chats"),
                ]
            )
            rows.append(self._back_row())
            return _cap_mdv2_lines(lines, _MDV2_MAX_UTF16), InlineKeyboardMarkup(inline_keyboard=rows)

        # DM mode: pick mirror filter among top-level conversations only
        convs = await asyncio.to_thread(
            self.watcher.list_conversations, limit=10, top_level_only=True
        )
        sel = self.state.selected_conversation_id
        rows = [
            [
                InlineKeyboardButton(
                    text=("✅ " if sel == "auto" else "") + "🔄 Авто (все активные чаты)",
                    callback_data="chat:auto",
                )
            ]
        ]
        for c in convs:
            tok = uuid.uuid4().hex[:8]
            self.state.set_bounded_token(
                self.state.chat_tokens, tok, c.conv_id, max_size=_TOKEN_MAP_MAX_SIZE
            )
            mark = "✅ " if sel == c.conv_id else ""
            wkey = self.state.resolve_window_key_for_conv(c.conv_id)
            st = self.state.get_window_style(wkey)
            style_prefix = f"{st.color_emoji} " if st else ""
            label = _truncate_plain_utf16(f"{mark}{style_prefix}{c.title}", 55)
            rows.append([InlineKeyboardButton(text=label, callback_data=f"chat:{tok}")])

        rows.append(self._back_row())
        text = (
            f"{mdv2_bold('💬 Диалог для зеркалирования')}\n\n"
            f"В режиме {mdv2_bold('Авто')} пересылаются ответы, цитаты промптов, вопросы, "
            f"карточки изменений и вложения из всех обновляющихся чатов\\."
        )
        return text, InlineKeyboardMarkup(inline_keyboard=rows)

    async def _build_popup_menu(
        self,
        *,
        popup_re: str,
        skip_prefix: str,
        max_options: int,
        fallback_options: list[str],
        state_key: str,
        token_map: dict[str, str],
        cb_prefix: str,
        header: str,
        label: str,
        description: str,
        refresh_cb: str,
        target_title: str | None = None,
        target_index: int | None = None,
    ) -> tuple[str, InlineKeyboardMarkup]:
        eff_title = self.state.target_window_title if target_title is None else target_title
        eff_index = self.state.target_window_index if target_title is None and target_index is None else target_index
        resolved_title = eff_title
        resolved_index = eff_index
        if not resolved_title:
            windows = await self.ide.list_windows()
            target = self.ide.resolve_target_window(windows, eff_title, eff_index)
            if target:
                resolved_title = target.title
                resolved_index = target.index
        chat_state = await self.ide.read_chat_state(resolved_title)
        current = chat_state.get(state_key) or "неизвестно"

        ok, res = await self.ide.list_popup_options(
            popup_re,
            target_title=resolved_title,
            target_index=resolved_index,
        )
        if ok and isinstance(res, list) and res:
            options = [x for x in res if not x.lower().startswith(skip_prefix)][:max_options]
        else:
            options = list(fallback_options)

        rows: list[list[InlineKeyboardButton]] = []
        for opt in options:
            tok = uuid.uuid4().hex[:8]
            self.state.set_bounded_token(token_map, tok, opt, max_size=_TOKEN_MAP_MAX_SIZE)
            mark = "✅ " if current.lower() in opt.lower() or opt.lower() in current.lower() else ""
            btn_label = _truncate_plain_utf16(f"{mark}{opt}", 58)
            rows.append([InlineKeyboardButton(text=btn_label, callback_data=f"{cb_prefix}:{tok}")])
        rows.append([InlineKeyboardButton(text="🔄 Обновить", callback_data=refresh_cb)])
        rows.append(self._back_row())

        text = _cap_mdv2_lines(
            [
                mdv2_bold(header),
                "",
                f"{mdv2_bold(label)} {mdv2_code(_truncate_plain_utf16(current, 100))}",
                description,
            ]
        )
        return text, InlineKeyboardMarkup(inline_keyboard=rows)

    async def _models_text_and_kb(
        self,
        *,
        target_title: str | None = None,
        target_index: int | None = None,
    ) -> tuple[str, InlineKeyboardMarkup]:
        return await self._build_popup_menu(
            popup_re=MODEL_POPUP_RE,
            skip_prefix="select model",
            max_options=20,
            fallback_options=_DEFAULT_MODEL_FALLBACK,
            state_key="model",
            token_map=self.state.model_tokens,
            cb_prefix="mdl",
            header="🧠 Выбор модели в IDE",
            label="Текущая модель:",
            description="Нажмите на модель — бот переключит её прямо в окне Antigravity IDE\\.",
            refresh_cb="act:models",
            target_title=target_title,
            target_index=target_index,
        )

    async def _modes_text_and_kb(
        self,
        *,
        target_title: str | None = None,
        target_index: int | None = None,
    ) -> tuple[str, InlineKeyboardMarkup]:
        return await self._build_popup_menu(
            popup_re=MODE_POPUP_RE,
            skip_prefix="agent permissions",
            max_options=12,
            fallback_options=_DEFAULT_MODE_FALLBACK,
            state_key="permission_mode",
            token_map=self.state.mode_tokens,
            cb_prefix="mod",
            header="⚡ Режим разрешений агента",
            label="Текущий режим:",
            description="Выберите пресет, чтобы переключить его прямо в окне Antigravity IDE\\.",
            refresh_cb="act:modes",
            target_title=target_title,
            target_index=target_index,
        )

    async def _select_popup_option(
        self,
        callback: CallbackQuery,
        *,
        popup_re: str,
        token_map: dict[str, str],
        icon: str,
        label: str,
    ) -> None:
        raw_data = callback.data or ""
        parts = raw_data.split(":", 1)
        if len(parts) != 2 or not parts[1]:
            await self._answer_callback_safe(callback, "Некорректные данные", show_alert=True)
            return
        tok = parts[1]
        opt_name = token_map.get(tok)
        if not opt_name:
            await self._answer_callback_safe(callback, "Список устарел, откройте меню заново.", show_alert=True)
            return
        t_title, t_idx, notice = self._resolve_target_for_callback(callback)
        if notice:
            await self._answer_callback_safe(callback, notice[:180], show_alert=True)
            return
        ok, info = await self.ide.select_popup_option(
            popup_re,
            opt_name,
            t_title,
            t_idx,
        )
        if ok:
            await self._answer_callback_safe(callback, f"{label}: {info[:60]}")
            if callback.message:
                await self.send_temp_info(
                    callback.message.chat.id,
                    f"{icon} {escape_mdv2(label)} переключён: {mdv2_bold(info)}",
                    message_thread_id=callback.message.message_thread_id,
                )
                text, kb = await self._panel_text_and_kb(
                    target_title=t_title,
                    target_index=t_idx,
                    conv_id=self._resolve_conv_id_for_topic_message(callback.message),
                )
                await self._edit_mdv2(callback.message, text, reply_markup=kb)
        else:
            await self._answer_callback_safe(callback, f"Не удалось выбрать: {info[:140]}", show_alert=True)

    def _settings_text_and_kb(self) -> tuple[str, InlineKeyboardMarkup]:
        shortcut = self._active_focus_shortcut()
        skey = self._active_submit_key()
        rows = [
            [
                InlineKeyboardButton(
                    text=f"Авто-отправка: {'ВКЛ ✅' if self.state.auto_submit else 'ВЫКЛ ❌'}",
                    callback_data="set:autosubmit",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"Клавиша отправки: {skey} (сменить)",
                    callback_data="set:submitkey",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"Фокус ввода: {shortcut} (сменить)",
                    callback_data="set:shortcut",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"Зеркало чата: {'ВКЛ ✅' if self.state.mirror_enabled else 'ВЫКЛ ❌'}",
                    callback_data="set:mirror",
                ),
                InlineKeyboardButton(
                    text=f"tempMedia: {'ВКЛ ✅' if self.state.send_temp_media else 'ВЫКЛ ❌'}",
                    callback_data="set:tempmedia",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"Шаги под спойлером: {'ВКЛ ✅' if self.state.show_progress else 'ВЫКЛ ❌'}",
                    callback_data="set:progress",
                )
            ],
            [
                InlineKeyboardButton(text="📐 Панель чата IDE", callback_data="ide:sidepanel"),
                InlineKeyboardButton(text="🗂 Сайдбар IDE", callback_data="ide:sidebar"),
            ],
            [
                InlineKeyboardButton(text="📎 Последние файлы", callback_data="act:files"),
                InlineKeyboardButton(text="🧹 Очистить чат", callback_data="act:clearchat"),
            ],
            self._back_row(),
        ]
        text = (
            f"{mdv2_bold('⚙️ Настройки и доп. действия')}\n\n"
            f"• {mdv2_bold('Авто-отправка')} — отправлять промпт сразу после вставки\\.\n"
            f"• {mdv2_bold('Клавиша отправки')} — {mdv2_code('ctrl+enter')}, {mdv2_code('cmd+enter')} или {mdv2_code('enter')}\\.\n"
            f"• {mdv2_bold('Фокус ввода')} — {mdv2_code('cmd+l')}, {mdv2_code('cmd+shift+l')} или {mdv2_code('none')}\\.\n"
            f"• {mdv2_bold('Зеркало чата')} — дублирование сообщений, вопросов, правок и вложений\\.\n"
            f"• {mdv2_bold('Шаги под спойлером')} — мысли, вызовы инструментов и краткие результаты в сворачиваемом блоке\\."
        )
        return text, InlineKeyboardMarkup(inline_keyboard=rows)

    def _get_recent_existing_files(
        self,
        limit: int = 5,
        *,
        conv_id: str | None = None,
        window_key: str | None = None,
    ) -> list[Path]:
        allowed_cids: set[str] | None = None
        if conv_id:
            allowed_cids = {conv_id}
        elif window_key:
            norm_wk = _norm_wkey_str(window_key)
            allowed_cids = set()
            for cid, cinfo in self.state.chat_topics.items():
                if _norm_wkey_str(cinfo.get("window_key")) == norm_wk:
                    allowed_cids.add(cid)
            for cid, wk in self.state.conv_window_map.items():
                if _norm_wkey_str(wk) == norm_wk:
                    allowed_cids.add(cid)
            for sid, sinfo in self.state.subagent_topics.items():
                if _norm_wkey_str(sinfo.get("window_key")) == norm_wk:
                    allowed_cids.add(sid)

        brain_root = _safe_resolve_path(self.cfg.brain_dir)
        if brain_root is None:
            return []
        out: list[Path] = []
        for raw in reversed(list(self.state.last_attachments)):
            p_res = _safe_resolve_path(raw)
            if p_res is None:
                continue
            try:
                rel = p_res.relative_to(brain_root)
            except ValueError:
                continue
            if allowed_cids is not None and (not rel.parts or rel.parts[0] not in allowed_cids):
                continue
            try:
                if p_res.is_file():
                    out.append(p_res)
                    if len(out) >= limit:
                        break
            except OSError:
                continue
        return out

    async def _resend_recent_files(
        self,
        chat_id: int,
        message_thread_id: int | None = None,
    ) -> None:
        eff_tid = _normalize_thread_id(message_thread_id)
        conv_filter: str | None = None
        win_filter: str | None = None
        if self.cfg.forum_chat_id and chat_id == self.cfg.forum_chat_id and eff_tid is not None:
            sub_match = self.state.find_subagent_by_thread(eff_tid)
            chat_match = self.state.find_chat_topic_by_thread(eff_tid)
            win_match = self.state.find_window_topic_by_thread(eff_tid)
            if sub_match:
                conv_filter = sub_match[0]
            elif chat_match:
                conv_filter = chat_match[0]
            elif win_match:
                win_filter = win_match[0]
            else:
                await self.send_temp_info(
                    chat_id,
                    escape_mdv2("⚠️ Эта тема не привязана ни к одному окну или чату IDE."),
                    message_thread_id=eff_tid,
                    delay=3.0,
                )
                return
        files = await asyncio.to_thread(
            self._get_recent_existing_files,
            5,
            conv_id=conv_filter,
            window_key=win_filter,
        )
        if not files:
            scope = " для этого топика" if (conv_filter or win_filter) else ""
            await self.send_temp_info(
                chat_id,
                escape_mdv2(f"📎 Пока нет отправленных вложений{scope}."),
                message_thread_id=eff_tid,
            )
            return
        for fp in files:
            await self._send_file_to_chat(
                chat_id, fp, caption=f"📎 {fp.name}", message_thread_id=eff_tid
            )

    async def _send_file_to_chat(
        self,
        chat_id: int,
        file_path: Path,
        caption: str = "",
        message_thread_id: int | None = None,
        *,
        allow_outside_brain: bool = False,
    ) -> None:
        eff_tid = _normalize_thread_id(message_thread_id)
        safe_name = sanitize_filename(file_path.name, fallback="file")
        display_name = file_path.name or safe_name

        def _read_attachment_safe() -> tuple[str, int, bytes | None]:
            target = Path(file_path)
            if not allow_outside_brain:
                brain_root = _safe_resolve_path(self.cfg.brain_dir)
                p_res = _safe_resolve_path(target)
                if brain_root is None or p_res is None:
                    return "missing", 0, None
                try:
                    p_res.relative_to(brain_root)
                except ValueError:
                    return "outside", 0, None

            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = -1
            try:
                fd = os.open(str(target), flags)
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    return "missing", 0, None
                size_stat = int(st.st_size)
                if size_stat > _MAX_TELEGRAM_UPLOAD_BYTES:
                    return "oversize", size_stat, None
                if not allow_outside_brain:
                    brain_root = _safe_resolve_path(self.cfg.brain_dir)
                    recheck = _safe_resolve_path(target)
                    if brain_root is None or recheck is None:
                        return "missing", 0, None
                    try:
                        recheck.relative_to(brain_root)
                        st2 = os.stat(str(recheck))
                    except (ValueError, OSError):
                        return "outside", 0, None
                    if st2.st_dev != st.st_dev or st2.st_ino != st.st_ino:
                        return "missing", 0, None
                chunks: list[bytes] = []
                total = 0
                while True:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > _MAX_TELEGRAM_UPLOAD_BYTES:
                        return "oversize", total, None
                    chunks.append(chunk)
                return "ok", total, b"".join(chunks)
            except OSError:
                return "missing", 0, None
            finally:
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

        status, size, data = await asyncio.to_thread(_read_attachment_safe)
        if status != "ok" or data is None:
            if status == "oversize":
                kwargs = {"message_thread_id": eff_tid} if eff_tid is not None else {}
                msg = await self.bot.send_message(
                    chat_id,
                    f"📎 Файл слишком большой для Telegram ({format_size(size)}):\n{display_name}",
                    **kwargs,
                )
                await self._track_sent_async(chat_id, msg.message_id)
                return
            await self.send_temp_info(
                chat_id,
                escape_mdv2(f"⚠️ Файл не найден: {display_name}"),
                message_thread_id=eff_tid,
            )
            return

        kwargs = {"message_thread_id": eff_tid} if eff_tid is not None else {}
        cap = caption[:1000] if caption else None
        if is_image_path(Path(safe_name)) and size < 9 * 1024 * 1024:
            try:
                photo_doc = BufferedInputFile(data, filename=safe_name)
                sent = await self.bot.send_photo(chat_id, photo=photo_doc, caption=cap, **kwargs)
                await self._track_sent_async(chat_id, sent.message_id)
                return
            except Exception as exc:
                log.warning("send_photo failed for %s (%s), falling back to send_document", safe_name, exc)
        doc = BufferedInputFile(data, filename=safe_name)
        sent = await self.bot.send_document(chat_id, document=doc, caption=cap, **kwargs)
        await self._track_sent_async(chat_id, sent.message_id)

    def _resolve_chat_topic_for_message(self, message: Message) -> tuple[str, dict] | None:
        if self.cfg.forum_chat_id and message.chat and message.chat.id == self.cfg.forum_chat_id:
            tid = _normalize_thread_id(message.message_thread_id)
            if tid is not None:
                return self.state.find_chat_topic_by_thread(tid)
        return None

    def _resolve_pending_chat_topic_for_message(self, message: Message) -> tuple[str, dict] | None:
        if self.cfg.forum_chat_id and message.chat and message.chat.id == self.cfg.forum_chat_id:
            tid = _normalize_thread_id(message.message_thread_id)
            if tid is not None:
                return self.state.find_pending_chat_topic_by_thread(tid)
        return None

    def _resolve_target_window_key_for_message(self, message: Message) -> str | None:
        if self.cfg.forum_chat_id and message.chat and message.chat.id == self.cfg.forum_chat_id:
            tid = _normalize_thread_id(message.message_thread_id)
            if tid is not None:
                chat_match = self.state.find_chat_topic_by_thread(tid)
                if chat_match:
                    wk = str(chat_match[1].get("window_key") or "")
                    return wk or None
                pending_match = self.state.find_pending_chat_topic_by_thread(tid)
                if pending_match:
                    return str(pending_match[0] or pending_match[1].get("window_key") or "") or None
                win_match = self.state.find_window_topic_by_thread(tid)
                if win_match:
                    return str(win_match[0]) or None
        return None

    def _resolve_conv_id_for_topic_message(self, message: Message | None) -> str | None:
        if (
            not message
            or not self.cfg.forum_chat_id
            or not message.chat
            or message.chat.id != self.cfg.forum_chat_id
        ):
            return None
        tid = _normalize_thread_id(message.message_thread_id)
        if tid is None:
            return None
        sub_match = self.state.find_subagent_by_thread(tid)
        if sub_match:
            return sub_match[0] if _is_valid_conv_id(sub_match[0]) else None
        chat_match = self.state.find_chat_topic_by_thread(tid)
        if chat_match:
            return chat_match[0] if _is_valid_conv_id(chat_match[0]) else None
        return None

    def _resolve_window_info(
        self, wkey: str | None, closed_notice: str
    ) -> tuple[str | None, int | None, str | None]:
        if not wkey:
            return None, None, "⚠️ Окно для этого топика не найдено — откройте папку проекта."
        winfo = self.state.window_topics.get(wkey)
        if not winfo:
            return None, None, "⚠️ Окно проекта не найдено или закрыто — откройте папку проекта."
        if winfo.get("closed"):
            return None, None, closed_notice
        title = str(winfo.get("title") or "").strip()
        if not title:
            return None, None, "⚠️ Не удалось определить заголовок окна проекта."
        return title, None, None

    def _resolve_target_for_conv_id(self, conv_id: str | None) -> tuple[str | None, int | None, str | None]:
        if not conv_id:
            return None, None, None
        wkey = self.state.resolve_window_key_for_conv(conv_id)
        if wkey:
            return self._resolve_window_info(
                wkey, "⚠️ Окно проекта закрыто — откройте папку проекта, чтобы продолжить."
            )
        if conv_id in self.state.chat_topics or conv_id in self.state.subagent_topics:
            return None, None, "⚠️ Окно для этого чата не определено — откройте папку проекта."
        return None, None, None

    def _resolve_conv_for_activation(
        self, conv_id: str | None, message: Message | None = None
    ) -> tuple[str, dict] | None:
        if conv_id:
            cur = conv_id
            visited: set[str] = set()
            while cur and cur not in visited:
                visited.add(cur)
                cinfo = self.state.chat_topics.get(cur)
                if cinfo:
                    return cur, cinfo
                sinfo = self.state.subagent_topics.get(cur)
                if not sinfo:
                    break
                cur = str(sinfo.get("parent_conv_id") or "")
        if message is not None:
            return self._resolve_chat_topic_for_message(message)
        return None

    def _resolve_target_for_message(self, message: Message) -> tuple[str | None, int | None, str | None]:
        """Resolve (target_title, target_index, error_notice) considering forum window/chat/pending/subagent topics."""
        if self.cfg.forum_chat_id and message.chat and message.chat.id == self.cfg.forum_chat_id:
            tid = _normalize_thread_id(message.message_thread_id)
            if tid is not None:
                sub = self.state.find_subagent_by_thread(tid)
                if sub:
                    return None, None, "ℹ️ Это топик субагента — он закроется автоматически после завершения."
                chat_match = self.state.find_chat_topic_by_thread(tid)
                if chat_match:
                    _, cinfo = chat_match
                    wkey = str(cinfo.get("window_key") or "")
                    return self._resolve_window_info(
                        wkey,
                        "⚠️ Окно проекта закрыто — откройте папку проекта, чтобы писать в этот чат.",
                    )
                pending_match = self.state.find_pending_chat_topic_by_thread(tid)
                if pending_match:
                    wkey, pinfo = pending_match
                    wkey = str(pinfo.get("window_key") or wkey)
                    return self._resolve_window_info(
                        wkey,
                        "⚠️ Окно проекта закрыто — откройте папку проекта, чтобы писать в этот чат.",
                    )
                win_match = self.state.find_window_topic_by_thread(tid)
                if win_match:
                    wkey, _ = win_match
                    return self._resolve_window_info(
                        wkey,
                        "⚠️ Окно проекта закрыто — откройте папку проекта, чтобы писать в это окно.",
                    )
                return (
                    None,
                    None,
                    "⚠️ Этот топик не привязан ни к одному окну или чату IDE — сообщение не отправлено. "
                    "Перейдите в актуальный топик из /windows или /chats (либо выполните /sync_topics).",
                )
        return self.state.target_window_title, self.state.target_window_index, None

    def _resolve_target_for_callback(
        self, callback: CallbackQuery, conv_id: str | None = None
    ) -> tuple[str | None, int | None, str | None]:
        """Resolve (target_title, target_index, notice) for an inline button pressed inside a topic or DM."""
        msg = callback.message
        if msg and self.cfg.forum_chat_id and msg.chat and msg.chat.id == self.cfg.forum_chat_id:
            tid = _normalize_thread_id(msg.message_thread_id)
            if tid is not None:
                sub = self.state.find_subagent_by_thread(tid)
                if sub:
                    if not conv_id:
                        return None, None, "ℹ️ Это топик субагента — он закроется автоматически после завершения."
                    t_title, t_idx, notice = self._resolve_target_for_conv_id(conv_id)
                    if notice:
                        return None, None, notice
                    if t_title:
                        return t_title, t_idx, None
                    return None, None, "⚠️ Окно проекта для этого субагента не найдено или закрыто."
                if (
                    self.state.find_chat_topic_by_thread(tid)
                    or self.state.find_pending_chat_topic_by_thread(tid)
                    or self.state.find_window_topic_by_thread(tid)
                ):
                    return self._resolve_target_for_message(msg)
                if not conv_id:
                    return (
                        None,
                        None,
                        "⚠️ Этот топик не привязан ни к одному окну или чату IDE.",
                    )

        if conv_id:
            t_title, t_idx, notice = self._resolve_target_for_conv_id(conv_id)
            if notice or t_title:
                return t_title, t_idx, notice

        return self.state.target_window_title, self.state.target_window_index, None

    async def _ensure_pending_chat_active(
        self,
        wkey: str,
        pending: dict,
        t_title: str | None,
        t_idx: int | None,
        *,
        ignore_sending: bool = False,
    ) -> tuple[bool, str | None]:
        """Make sure the IDE window is still on a blank new chat before the first message of a pending topic."""
        if pending.get("has_sent_message") or (not ignore_sending and pending.get("sending")):
            return True, None
        ax_st = await self.ide.read_chat_state(t_title)
        if ax_st.get("ok") and str(ax_st.get("conversation") or "").strip():
            ok_btn, btn_err = await self.ide.press_ide_button(
                NEW_CHAT_RE, "Новый чат", target_title=t_title, target_index=t_idx
            )
            if not ok_btn:
                return (
                    False,
                    f"⚠️ Не удалось открыть новый чат в окне IDE ({btn_err}). "
                    f"Нажмите «New Conversation» в IDE и попробуйте снова.",
                )
        return True, None

    async def _ensure_chat_topic_active(
        self,
        chat_cid: str,
        cinfo: dict,
        t_title: str | None,
        t_idx: int | None,
    ) -> tuple[bool, str | None]:
        """If user writes inside a chat topic, make sure that exact chat is open in the IDE window."""
        wkey = str(cinfo.get("window_key") or "")
        meta = (
            await asyncio.to_thread(self.watcher.get_conversation_meta, chat_cid)
            if _is_valid_conv_id(chat_cid)
            else None
        )
        candidates: list[str] = []
        if meta and meta.title and meta.title.strip():
            candidates.append(meta.title.strip())
        saved_title = str(cinfo.get("title") or "").strip()
        if saved_title and saved_title not in candidates:
            candidates.append(saved_title)

        if not candidates:
            # No title available — only allow if workspaceStorage confirms this exact conversation.
            if wkey and not wkey.startswith("title:"):
                ws_last = await self.ide.read_workspace_last_conversations()
                if ws_last.get(wkey.rstrip("/")) == chat_cid:
                    return True, None
            return (
                False,
                "⚠️ Не удалось определить название чата для переключения в IDE. "
                "Выберите нужный чат в окне IDE и попробуйте снова.",
            )

        project_name = Path(wkey).name if (wkey and not wkey.startswith("title:")) else None
        last_err = ""
        for conv_title in candidates:
            ok_sw, sw_info = await self.ide.switch_to_conversation(
                t_title, t_idx, conv_title, project_name=project_name
            )
            if ok_sw:
                return True, None
            last_err = sw_info
        return (
            False,
            f"⚠️ Не удалось открыть чат «{candidates[0]}» в окне IDE ({last_err}). "
            f"Выберите его в окне IDE и попробуйте снова.",
        )

    async def _with_topic_activation_guard(
        self,
        *,
        chat_match: tuple[str, dict] | None,
        pending_match: tuple[str, dict] | None,
        t_title: str | None,
        t_idx: int | None,
        submit: bool,
        action: Callable[[], Awaitable[tuple[bool, str]]],
    ) -> tuple[bool, str, bool]:
        """Run chat/pending activation + action under per-pending-topic owner guard.

        Returns (ok, info_or_error, is_activation_error).
        """
        if chat_match:
            ok_act, act_err = await self._ensure_chat_topic_active(
                chat_match[0], chat_match[1], t_title, t_idx
            )
            if not ok_act:
                return False, act_err or "Чат не активен.", True
            ok, info = await action()
            return ok, info, False

        if pending_match:
            pwkey, pinfo = pending_match
            if pwkey in self._inflight_pending_tokens:
                return (
                    False,
                    "⏳ Дождитесь отправки предыдущего сообщения в новый чат и повторите.",
                    True,
                )
            owner = object()
            self._inflight_pending_tokens[pwkey] = owner
            pinfo["sending"] = True
            pinfo["sent_at"] = time.time()
            try:
                ok_act, act_err = await self._ensure_pending_chat_active(
                    pwkey, pinfo, t_title, t_idx, ignore_sending=True
                )
                if not ok_act:
                    return False, act_err or "Новый чат не открыт.", True
                ok, info = await action()
                if ok and submit and self.state.pending_chat_topics.get(pwkey) is pinfo:
                    pinfo["has_sent_message"] = True
                    pinfo["sent_at"] = time.time()
                    await self._save_state()
                return ok, info, False
            finally:
                if self._inflight_pending_tokens.get(pwkey) is owner:
                    self._inflight_pending_tokens.pop(pwkey, None)
                    if self.state.pending_chat_topics.get(pwkey) is pinfo:
                        pinfo.pop("sending", None)

        ok, info = await action()
        return ok, info, False

    def _prune_inbox(self, max_age_days: int = 7, max_files: int = 200) -> None:
        try:
            files = [p for p in self.cfg.inbox_dir.iterdir() if p.is_file()]
        except OSError:
            return
        cutoff = time.time() - max_age_days * 86400
        kept: list[tuple[float, Path]] = []
        for p in files:
            try:
                mt = p.stat().st_mtime
            except OSError:
                continue
            if mt < cutoff:
                try:
                    p.unlink()
                except OSError:
                    pass
            else:
                kept.append((mt, p))
        if len(kept) > max_files:
            kept.sort(key=lambda x: x[0], reverse=True)
            for _, p in kept[max_files:]:
                try:
                    p.unlink()
                except OSError:
                    pass

    async def _reject_if_ide_command(
        self,
        message: Message,
        text: str,
        entities: list[MessageEntity] | None = None,
    ) -> bool:
        matched = _find_ide_command(text, entities)
        if not matched:
            return False
        await self.send_temp_info(
            message.chat.id,
            f"ℹ️ Команда {mdv2_code(matched)} не отправляется как промпт в IDE\\.",
            reply_to_message_id=message.message_id,
            message_thread_id=message.message_thread_id,
            delay=3.0,
        )
        return True

    async def _open_folder_and_focus(
        self, path_str: str, *, new_window: bool
    ) -> tuple[bool, str]:
        allowed, resolved = self._is_path_allowed(path_str)
        if resolved is None:
            return False, "Некорректный путь к папке."
        if not allowed:
            return False, "Путь вне разрешённых папок проектов (PROJECTS_ROOTS)."

        ok, msg = await self.ide.open_folder(str(resolved), new_window=new_window)
        if not ok:
            return False, msg

        self._notify_poll("tg:open_folder")
        if self.on_sync_topics:
            try:
                await self.on_sync_topics()
            except Exception:
                log.debug("on_sync_topics failed in _open_folder_and_focus", exc_info=True)

        windows = await self.ide.list_windows()
        resolved_str = str(resolved).rstrip("/")
        folder_name = resolved.name
        matched = next(
            (w for w in windows if w.project_path and w.project_path.rstrip("/") == resolved_str),
            None,
        )
        if not matched:
            name_matches = [w for w in windows if w.project_name == folder_name]
            if len(name_matches) == 1:
                matched = name_matches[0]
        if matched:
            self.state.target_window_index = matched.index
            self.state.target_window_title = matched.title
            await self._save_state()
        return True, msg

    async def _create_new_window_and_focus(self) -> tuple[bool, str]:
        before_windows = await self.ide.list_windows()
        before_keys = {window_key_for(w) for w in before_windows}
        ok, msg = await self.ide.new_window()
        if not ok:
            return False, msg
        self._notify_poll("tg:new_window")
        after_windows = await self.ide.list_windows()
        new_wins = [w for w in after_windows if window_key_for(w) not in before_keys]
        if len(new_wins) == 1:
            chosen = new_wins[0]
            self.state.target_window_index = chosen.index
            self.state.target_window_title = chosen.title
            await self._save_state()
        return True, msg

    async def _stop_generation_for_target(
        self, t_title: str | None, t_idx: int | None
    ) -> tuple[bool, str, bool]:
        """Return (ok, info, used_escape)."""
        ok, info = await self.ide.press_ide_button(
            STOP_RE,
            "Остановка генерации",
            target_title=t_title,
            target_index=t_idx,
        )
        if ok:
            return True, info, False
        ok_esc, info_esc = await self.ide.send_escape(
            target_title=t_title,
            target_index=t_idx,
        )
        return ok_esc, info_esc, True

    async def _forward_text_to_ide(
        self,
        message: Message,
        text: str,
        submit_override: bool | None = None,
        allow_dm_in_forum_mode: bool = False,
        target_title_override: str | None = None,
        conv_id_hint: str | None = None,
    ) -> bool:
        if await self._reject_if_ide_command(
            message,
            text,
            entities=message.entities if message.text == text else None,
        ):
            return False
        if (
            self.cfg.forum_chat_id
            and message.chat
            and message.chat.type == "private"
            and not allow_dm_in_forum_mode
        ):
            await self.send_temp_info(
                message.chat.id,
                escape_mdv2(
                    "ℹ️ Сообщения и переписка с IDE перенесены в топики форума.\n"
                    "В этом чате — только управление и настройки IDE (/panel, /windows, /model, /mode, /stopgen)."
                ),
                reply_to_message_id=message.message_id,
                message_thread_id=message.message_thread_id,
                delay=4.0,
            )
            return False

        eff_tid = _normalize_thread_id(message.message_thread_id)
        if target_title_override and not conv_id_hint:
            t_title, t_idx, notice = target_title_override, None, None
        else:
            t_title, t_idx, notice = self._resolve_target_for_message(message)
            if not notice and conv_id_hint and not (
                self.cfg.forum_chat_id
                and message.chat
                and message.chat.id == self.cfg.forum_chat_id
                and eff_tid is not None
            ):
                ct_title, ct_idx, c_notice = self._resolve_target_for_conv_id(conv_id_hint)
                if c_notice:
                    notice = c_notice
                elif ct_title:
                    t_title, t_idx = ct_title, ct_idx
        if notice:
            await self.send_temp_info(
                message.chat.id,
                escape_mdv2(notice),
                reply_to_message_id=message.message_id,
                message_thread_id=eff_tid,
                delay=2.5,
            )
            return False

        chat_match = (
            self._resolve_conv_for_activation(conv_id_hint, message)
            if not target_title_override or conv_id_hint
            else None
        )
        pending_match = (
            self._resolve_pending_chat_topic_for_message(message)
            if (not chat_match and (not target_title_override or conv_id_hint))
            else None
        )
        submit = self.state.auto_submit if submit_override is None else submit_override

        ok, info, is_act_err = await self._with_topic_activation_guard(
            chat_match=chat_match,
            pending_match=pending_match,
            t_title=t_title,
            t_idx=t_idx,
            submit=submit,
            action=lambda: self.ide.paste_text_to_prompt(
                text=text,
                target_title=t_title,
                target_index=t_idx,
                submit=submit,
                focus_shortcut=self._active_focus_shortcut(),
                submit_key=self._active_submit_key(),
            ),
        )
        if ok:
            self.state.record_tg_forwarded(text, target_title=info, thread_id=eff_tid)
            self._notify_poll("tg:text")
            status = "отправлено" if submit else "вставлено (черновик)"
            await self.send_temp_info(
                message.chat.id,
                f"✅ {escape_mdv2(status)} в {mdv2_code(info)}",
                reply_to_message_id=message.message_id,
                message_thread_id=eff_tid,
            )
            return True

        err_msg = escape_mdv2(info) if is_act_err else f"❌ {escape_mdv2(info)}"
        sent = await self._reply_mdv2(message, err_msg)
        await self._track_sent_async(message.chat.id, sent.message_id)
        return False

    async def _download_and_paste_attachment(self, message: Message) -> None:
        caption = (message.caption or "").strip()
        if await self._reject_if_ide_command(
            message, message.caption or "", entities=message.caption_entities
        ):
            return
        if self.cfg.forum_chat_id and message.chat and message.chat.type == "private":
            await self.send_temp_info(
                message.chat.id,
                escape_mdv2(
                    "ℹ️ Отправляйте файлы и фото в топик нужного окна IDE в форуме.\n"
                    "В этом чате — только управление и настройки IDE."
                ),
                reply_to_message_id=message.message_id,
                delay=4.0,
            )
            return

        eff_tid = _normalize_thread_id(message.message_thread_id)
        t_title, t_idx, notice = self._resolve_target_for_message(message)
        if notice:
            await self.send_temp_info(
                message.chat.id,
                escape_mdv2(notice),
                reply_to_message_id=message.message_id,
                message_thread_id=eff_tid,
                delay=2.5,
            )
            return

        ts = time.strftime("%Y%m%d_%H%M%S")
        uniq = uuid.uuid4().hex[:8]
        file_id: str | None = None
        orig_name = "attachment"

        if message.photo:
            file_id = message.photo[-1].file_id
            orig_name = "photo.jpg"
        elif message.document:
            file_id = message.document.file_id
            orig_name = message.document.file_name or "document"
        elif message.video:
            file_id = message.video.file_id
            orig_name = message.video.file_name or "video.mp4"
        elif message.audio:
            file_id = message.audio.file_id
            orig_name = message.audio.file_name or "audio.mp3"
        elif message.voice:
            file_id = message.voice.file_id
            orig_name = "voice.ogg"
        elif message.sticker:
            file_id = message.sticker.file_id
            ext = ".webm" if message.sticker.is_video else ".webp"
            orig_name = f"sticker{ext}"

        if not file_id:
            await self.send_temp_info(
                message.chat.id,
                escape_mdv2("⚠️ Этот тип вложения пока не поддерживается."),
                message_thread_id=eff_tid,
            )
            return

        safe_name = sanitize_filename(orig_name, fallback="file")
        await asyncio.to_thread(self._prune_inbox)
        dest = self.cfg.inbox_dir / f"{ts}_{uniq}_{safe_name}"
        try:
            tg_file = await self.bot.get_file(file_id)
            if not tg_file.file_path:
                sent = await message.reply("❌ Не удалось получить путь к файлу в Telegram.")
                await self._track_sent_async(message.chat.id, sent.message_id)
                return
            await self.bot.download_file(tg_file.file_path, destination=dest)
        except Exception as exc:
            log.warning(
                "Attachment download failed for message %s in chat %s: %s",
                message.message_id,
                message.chat.id,
                self._scrub_secrets(str(exc)),
            )
            sent = await message.reply(f"❌ Ошибка скачивания файла ({type(exc).__name__}).")
            await self._track_sent_async(message.chat.id, sent.message_id)
            return

        t_title, t_idx, notice = self._resolve_target_for_message(message)
        if notice:
            await self.send_temp_info(
                message.chat.id,
                escape_mdv2(notice),
                reply_to_message_id=message.message_id,
                message_thread_id=eff_tid,
                delay=2.5,
            )
            return

        chat_match = self._resolve_chat_topic_for_message(message)
        pending_match = self._resolve_pending_chat_topic_for_message(message) if not chat_match else None
        submit = self.state.auto_submit

        ok, info, is_act_err = await self._with_topic_activation_guard(
            chat_match=chat_match,
            pending_match=pending_match,
            t_title=t_title,
            t_idx=t_idx,
            submit=submit,
            action=lambda: self.ide.paste_file_to_prompt(
                file_path=dest,
                caption=caption,
                target_title=t_title,
                target_index=t_idx,
                submit=submit,
                focus_shortcut=self._active_focus_shortcut(),
                submit_key=self._active_submit_key(),
            ),
        )
        if ok:
            if caption:
                self.state.record_tg_forwarded(caption, target_title=info, thread_id=eff_tid)
            self._notify_poll("tg:attachment")
            status = "вставлено и отправлено" if submit else "вставлено в поле ввода"
            await self.send_temp_info(
                message.chat.id,
                f"📎 {mdv2_code(dest.name)} {escape_mdv2(status)} в {mdv2_code(info)}",
                reply_to_message_id=message.message_id,
                message_thread_id=eff_tid,
            )
        elif is_act_err:
            sent = await self._reply_mdv2(message, escape_mdv2(info))
            await self._track_sent_async(message.chat.id, sent.message_id)
        else:
            sent = await self._reply_mdv2(
                message,
                f"❌ {escape_mdv2(info)}\nФайл сохранён локально: {mdv2_code(str(dest))}",
            )
            await self._track_sent_async(message.chat.id, sent.message_id)

    async def _send_new_chat_link(
        self,
        chat_id: int,
        origin_thread_id: int | None,
        reply_to_message_id: int | None,
        win: IDEWindow | None,
        style: WindowStyle | None,
        new_tid: int | None,
        url: str | None,
        reused: bool,
    ) -> None:
        prefix = f"{style.color_emoji} " if style else ""
        win_name = (win.project_name or win.title) if win else "текущего окна"
        eff_origin = _normalize_thread_id(origin_thread_id)
        if reused and eff_origin is not None and new_tid is not None and int(eff_origin) == int(new_tid):
            head = f"{escape_mdv2(prefix)}✨ Вы уже в новом чате для {mdv2_bold(win_name)}"
        elif reused:
            head = f"{escape_mdv2(prefix)}✨ Новый чат уже открыт для {mdv2_bold(win_name)}"
        else:
            head = f"{escape_mdv2(prefix)}✨ Создан новый чат для {mdv2_bold(win_name)}"
        link_part = (
            f" → {mdv2_link('перейти в топик', url)}"
            if url
            else (f" → {mdv2_code(f'topic #{new_tid}')}" if new_tid else "")
        )
        text = f"{head}{link_part}"
        kb = (
            InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="💬 Перейти в новый чат", url=url)]]
            )
            if url
            else None
        )
        await self._send_mdv2(
            chat_id,
            text,
            reply_markup=kb,
            reply_to_message_id=reply_to_message_id,
            message_thread_id=eff_origin,
        )

    async def _execute_new_chat(
        self,
        message: Message,
        *,
        is_callback: bool = False,
    ) -> tuple[bool, str]:
        eff_tid = _normalize_thread_id(message.message_thread_id)
        t_title, t_idx, notice = self._resolve_target_for_message(message)
        if notice:
            if not is_callback:
                await self.send_temp_info(
                    message.chat.id,
                    escape_mdv2(notice),
                    reply_to_message_id=message.message_id,
                    message_thread_id=eff_tid,
                    delay=2.5,
                )
            return False, notice

        t_wkey = self._resolve_target_window_key_for_message(message)
        if self.cfg.forum_chat_id and self.on_new_chat:
            ok, msg, new_tid, url, style, win, reused = await self.on_new_chat(
                target_title=t_title,
                target_index=t_idx,
                target_wkey=t_wkey,
                origin_thread_id=eff_tid,
            )
            if ok:
                self._notify_poll("tg:new_chat")
                self._notify_topic_sync("tg:new_chat")
                await self._send_new_chat_link(
                    chat_id=message.chat.id,
                    origin_thread_id=eff_tid,
                    reply_to_message_id=None if is_callback else message.message_id,
                    win=win,
                    style=style,
                    new_tid=new_tid,
                    url=url,
                    reused=reused,
                )
            elif not is_callback:
                sent = await self._reply_mdv2(message, f"❌ {escape_mdv2(msg)}")
                await self._track_sent_async(message.chat.id, sent.message_id)
            return ok, msg

        ok, msg = await self.ide.press_ide_button(
            NEW_CHAT_RE,
            "Новый чат",
            target_title=t_title,
            target_index=t_idx,
        )
        if ok:
            self._notify_poll("tg:new_chat")
            self._notify_topic_sync("tg:new_chat")
            if not is_callback:
                await self.send_temp_info(
                    message.chat.id,
                    f"✨ {escape_mdv2(msg)}",
                    reply_to_message_id=message.message_id,
                    message_thread_id=eff_tid,
                )
        elif not is_callback:
            sent = await self._reply_mdv2(message, f"❌ {escape_mdv2(msg)}")
            await self._track_sent_async(message.chat.id, sent.message_id)
        return ok, msg

    async def _edit_question_answered(
        self,
        q: PendingQuestion,
        answer_text: str,
        *,
        label: str,
        callback_message: Message | None = None,
    ) -> None:
        conv_title = (
            await asyncio.to_thread(self.watcher.get_conversation_title, q.conversation_id)
            if _is_valid_conv_id(q.conversation_id)
            else ""
        )
        base = format_question_text(q, conv_title)
        prefix = f"\n\n✅ {mdv2_bold(label)} "
        rem = max(64, _MDV2_MAX_UTF16 - utf16_len(base) - utf16_len(prefix))
        full_text = f"{base}{prefix}{_escape_mdv2_max_utf16(_sanitize_option_text(answer_text), rem)}"
        if callback_message is not None:
            await self._edit_mdv2(callback_message, full_text, reply_markup=None)
        elif q.chat_id is not None and q.message_id is not None:
            await self._edit_message_by_id_mdv2(
                int(q.chat_id), int(q.message_id), full_text, reply_markup=None
            )

    async def _send_question_confirm(
        self,
        callback: CallbackQuery,
        q: PendingQuestion,
        answer_text: str,
        *,
        poll_reason: str,
        answered_label: str,
        ok_toast: str,
    ) -> None:
        sanitized = _sanitize_option_text(answer_text)
        chat_id = callback.message.chat.id if callback.message else callback.from_user.id
        eff_tid = _normalize_thread_id(callback.message.message_thread_id) if callback.message else None
        tok = uuid.uuid4().hex[:12]
        self._set_qconfirm_token(
            tok,
            {
                "qid": q.qid,
                "answer_text": sanitized,
                "poll_reason": poll_reason,
                "answered_label": answered_label,
                "ok_toast": ok_toast,
                "chat_id": chat_id,
                "thread_id": eff_tid,
                "user_id": callback.from_user.id,
                "ts": time.time(),
            },
        )
        header = f"⚠️ {mdv2_bold('Подтвердите отправку полного текста варианта:')}\n\n"
        chunks = _split_mdv2_blockquote_chunks(sanitized, max_utf16=_MDV2_BLOCKQUOTE_MAX_UTF16)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="✅ Confirm submit", callback_data=f"qcf:{tok}"),
                    InlineKeyboardButton(text="✖️ Cancel", callback_data=f"qcx:{tok}"),
                ]
            ]
        )
        if not chunks:
            await self._send_mdv2(
                chat_id,
                f"{header}{mdv2_italic('(пустой ответ)')}",
                reply_markup=kb,
                message_thread_id=eff_tid,
            )
        elif (
            len(chunks) == 1
            and utf16_len(header) + utf16_len(mdv2_blockquote(chunks[0])) <= _MDV2_MAX_UTF16
        ):
            await self._send_mdv2(
                chat_id,
                f"{header}{mdv2_blockquote(chunks[0])}",
                reply_markup=kb,
                message_thread_id=eff_tid,
            )
        else:
            first_bq = mdv2_blockquote(chunks[0])
            if utf16_len(header) + utf16_len(first_bq) <= _MDV2_MAX_UTF16:
                await self._send_mdv2(
                    chat_id,
                    f"{header}{first_bq}",
                    message_thread_id=eff_tid,
                )
                middle = chunks[1:-1]
            else:
                await self._send_mdv2(chat_id, header.rstrip("\n"), message_thread_id=eff_tid)
                middle = chunks[:-1]
            for ch in middle:
                await self._send_mdv2(chat_id, mdv2_blockquote(ch), message_thread_id=eff_tid)
            await self._send_mdv2(
                chat_id,
                mdv2_blockquote(chunks[-1]),
                reply_markup=kb,
                message_thread_id=eff_tid,
            )
        await self._answer_callback_safe(callback, "Требуется подтверждение полного текста")

    async def _submit_question_answer(
        self,
        callback: CallbackQuery,
        q: PendingQuestion,
        answer_text: str,
        *,
        poll_reason: str,
        answered_label: str,
        ok_toast: str,
        edit_callback_message: bool = True,
    ) -> bool:
        clean_answer = _sanitize_option_text(answer_text)
        if q.qid in self._inflight_questions:
            await self._answer_callback_safe(callback, "Ответ уже отправляется…")
            return False
        if q.answered:
            await self._answer_callback_safe(callback, "Вопрос уже закрыт.", show_alert=True)
            return False

        self._inflight_questions.add(q.qid)
        try:
            t_title, t_idx, notice = self._resolve_target_for_callback(callback, q.conversation_id)
            if notice:
                await self._answer_callback_safe(callback, notice[:180], show_alert=True)
                return False

            eff_tid = _normalize_thread_id(callback.message.message_thread_id) if callback.message else None
            chat_match = self._resolve_conv_for_activation(q.conversation_id, callback.message)
            pending_match = (
                self._resolve_pending_chat_topic_for_message(callback.message)
                if (not chat_match and callback.message is not None)
                else None
            )

            ok, info, _ = await self._with_topic_activation_guard(
                chat_match=chat_match,
                pending_match=pending_match,
                t_title=t_title,
                t_idx=t_idx,
                submit=True,
                action=lambda: self.ide.paste_text_to_prompt(
                    text=clean_answer,
                    target_title=t_title,
                    target_index=t_idx,
                    submit=True,
                    focus_shortcut=self._active_focus_shortcut(),
                    submit_key=self._active_submit_key(),
                ),
            )
            if not ok:
                await self._answer_callback_safe(callback, info[:180], show_alert=True)
                return False

            self.state.record_tg_forwarded(clean_answer, target_title=info, thread_id=eff_tid)
            q.answered = True
            await self._save_state()
            self._notify_poll(poll_reason)
            await self._edit_question_answered(
                q,
                clean_answer,
                label=answered_label,
                callback_message=callback.message if edit_callback_message else None,
            )
            await self._answer_callback_safe(callback, ok_toast)
            return True
        finally:
            self._inflight_questions.discard(q.qid)

    def _register(self) -> None:
        r = self.router

        @r.message(Command("sync_topics", ignore_case=True))
        async def cmd_sync_topics(message: Message) -> None:
            if not await self._guard_message(message):
                return
            if not self.cfg.forum_chat_id:
                managed = os.getenv("AG_TG_MANAGED_BY_EXTENSION", "").strip().lower() in {"1", "true", "yes"}
                msg = (
                    "ℹ️ Forum Supergroup Chat ID не задан в настройках расширения."
                    if managed
                    else "ℹ️ FORUM_CHAT_ID не задан в .env."
                )
                sent = await self._reply_mdv2(message, escape_mdv2(msg))
                await self._track_sent_async(message.chat.id, sent.message_id)
                return
            if self.on_sync_topics:
                count = await self.on_sync_topics()
                await self.send_temp_info(
                    message.chat.id,
                    escape_mdv2(f"✅ Топики синхронизированы (активных окон: {count})."),
                    reply_to_message_id=message.message_id,
                    message_thread_id=message.message_thread_id,
                    delay=3.0,
                )
            else:
                sent = await self._reply_mdv2(message, escape_mdv2("⚠️ Синхронизация топиков недоступна."))
                await self._track_sent_async(message.chat.id, sent.message_id)

        @r.message(CommandStart(ignore_case=True))
        async def cmd_start(message: Message) -> None:
            if not await self._guard_message(message):
                return
            eff_tid = _normalize_thread_id(message.message_thread_id)
            text, kb = await self._panel_text_and_kb()
            m1 = await self._send_mdv2(
                message.chat.id,
                f"👋 {mdv2_bold('Antigravity IDE Remote подключён.')}\n"
                "Пишите текст или кидайте файлы прямо сюда — они улетят в IDE\\.",
                reply_markup=main_reply_keyboard(),
                message_thread_id=eff_tid,
                track=False,
            )
            await self._track_sent_async(message.chat.id, m1.message_id, save=False)
            await self.send_tracked_message(
                message.chat.id,
                text,
                parse_mode="MarkdownV2",
                reply_markup=kb,
                message_thread_id=eff_tid,
            )

        @r.message(Command("panel", ignore_case=True))
        @r.message(Command("status", ignore_case=True))
        @r.message(F.text.in_({BTN_PANEL, OLD_BTN_STATUS}))
        async def cmd_panel(message: Message) -> None:
            if not await self._guard_message(message):
                return
            t_title, t_idx, notice = self._resolve_target_for_message(message)
            topic_cid = self._resolve_conv_id_for_topic_message(message)
            text, kb = await self._panel_text_and_kb(
                target_title=None if notice else t_title,
                target_index=None if notice else t_idx,
                conv_id=topic_cid,
            )
            await self.send_tracked_message(
                message.chat.id,
                text,
                parse_mode="MarkdownV2",
                reply_markup=kb,
                message_thread_id=message.message_thread_id,
            )

        @r.message(Command("windows", ignore_case=True))
        @r.message(F.text == BTN_WINDOWS)
        async def cmd_windows(message: Message) -> None:
            if not await self._guard_message(message):
                return
            text, kb = await self._windows_text_and_kb()
            await self.send_tracked_message(
                message.chat.id,
                text,
                parse_mode="MarkdownV2",
                reply_markup=kb,
                message_thread_id=message.message_thread_id,
            )

        @r.message(Command("new_chat", ignore_case=True))
        @r.message(F.text == BTN_NEW_CHAT)
        async def cmd_new_chat(message: Message) -> None:
            if not await self._guard_message(message):
                return
            await self._execute_new_chat(message, is_callback=False)

        @r.message(Command("new_window", ignore_case=True))
        @r.message(F.text == OLD_BTN_NEW_WINDOW)
        async def cmd_new_window(message: Message) -> None:
            if not await self._guard_message(message):
                return
            eff_tid = _normalize_thread_id(message.message_thread_id)
            ok, msg = await self._create_new_window_and_focus()
            if not ok:
                await self._send_mdv2(
                    message.chat.id, f"❌ {escape_mdv2(msg)}", message_thread_id=eff_tid
                )
                return
            await self.send_temp_info(
                message.chat.id, f"✅ {escape_mdv2(msg)}", message_thread_id=eff_tid
            )
            text, kb = await self._windows_text_and_kb()
            await self.send_tracked_message(
                message.chat.id,
                text,
                parse_mode="MarkdownV2",
                reply_markup=kb,
                message_thread_id=eff_tid,
            )

        @r.message(Command("model", ignore_case=True))
        @r.message(F.text == BTN_MODEL)
        async def cmd_model(message: Message) -> None:
            if not await self._guard_message(message):
                return
            t_title, t_idx, notice = self._resolve_target_for_message(message)
            if notice:
                await self.send_temp_info(
                    message.chat.id,
                    escape_mdv2(notice),
                    reply_to_message_id=message.message_id,
                    message_thread_id=message.message_thread_id,
                    delay=2.5,
                )
                return
            text, kb = await self._models_text_and_kb(target_title=t_title, target_index=t_idx)
            await self.send_tracked_message(
                message.chat.id,
                text,
                parse_mode="MarkdownV2",
                reply_markup=kb,
                message_thread_id=message.message_thread_id,
            )

        @r.message(Command("mode", ignore_case=True))
        @r.message(F.text == BTN_MODE)
        async def cmd_mode(message: Message) -> None:
            if not await self._guard_message(message):
                return
            t_title, t_idx, notice = self._resolve_target_for_message(message)
            if notice:
                await self.send_temp_info(
                    message.chat.id,
                    escape_mdv2(notice),
                    reply_to_message_id=message.message_id,
                    message_thread_id=message.message_thread_id,
                    delay=2.5,
                )
                return
            text, kb = await self._modes_text_and_kb(target_title=t_title, target_index=t_idx)
            await self.send_tracked_message(
                message.chat.id,
                text,
                parse_mode="MarkdownV2",
                reply_markup=kb,
                message_thread_id=message.message_thread_id,
            )

        @r.message(Command("open", ignore_case=True))
        @r.message(F.text.in_({BTN_OPEN_FOLDER, OLD_BTN_OPEN_FOLDER}))
        async def cmd_open(message: Message, command: CommandObject | None = None) -> None:
            if not await self._guard_message(message):
                return
            eff_tid = _normalize_thread_id(message.message_thread_id)
            arg = (command.args or "").strip() if command is not None else ""
            if arg:
                reuse = False
                parts = arg.split(None, 1)
                if parts[0].lower() == "--reuse":
                    reuse = True
                    arg = parts[1].strip() if len(parts) > 1 else ""
                if reuse and not arg:
                    await self.send_temp_info(
                        message.chat.id,
                        f"Использование: {mdv2_code('/open [--reuse] /путь/к/папке')}",
                        message_thread_id=eff_tid,
                    )
                    return
                ok, msg = await self._open_folder_and_focus(arg, new_window=not reuse)
                if ok:
                    await self.send_temp_info(
                        message.chat.id, f"✅ {escape_mdv2(msg)}", message_thread_id=eff_tid
                    )
                else:
                    await self._send_mdv2(
                        message.chat.id, f"❌ {escape_mdv2(msg)}", message_thread_id=eff_tid
                    )
                return
            text, kb = await self._open_menu_text_and_kb()
            await self.send_tracked_message(
                message.chat.id,
                text,
                parse_mode="MarkdownV2",
                reply_markup=kb,
                message_thread_id=eff_tid,
            )

        @r.message(Command("chats", ignore_case=True))
        @r.message(F.text == BTN_CHATS)
        async def cmd_chats(message: Message) -> None:
            if not await self._guard_message(message):
                return
            t_wkey = self._resolve_target_window_key_for_message(message)
            t_title, t_idx, notice = self._resolve_target_for_message(message)
            text, kb = await self._chats_text_and_kb(
                target_title=None if notice else t_title,
                target_index=None if notice else t_idx,
                target_wkey=t_wkey,
            )
            await self.send_tracked_message(
                message.chat.id,
                text,
                parse_mode="MarkdownV2",
                reply_markup=kb,
                message_thread_id=message.message_thread_id,
            )

        @r.message(Command("files", ignore_case=True))
        @r.message(F.text == OLD_BTN_FILES)
        async def cmd_files(message: Message) -> None:
            if not await self._guard_message(message):
                return
            await self._resend_recent_files(message.chat.id, message.message_thread_id)

        @r.message(Command("quota", ignore_case=True))
        @r.message(Command("context", ignore_case=True))
        @r.message(F.text.in_({BTN_QUOTA, OLD_BTN_QUOTA}))
        async def cmd_quota(message: Message) -> None:
            if not await self._guard_message(message):
                return
            t_title, t_idx, notice = self._resolve_target_for_message(message)
            topic_cid = self._resolve_conv_id_for_topic_message(message)
            text, kb = await self._quota_and_context_text_and_kb(
                target_title=None if notice else t_title,
                target_index=None if notice else t_idx,
                conv_id=topic_cid,
            )
            await self.send_tracked_message(
                message.chat.id,
                text,
                parse_mode="MarkdownV2",
                reply_markup=kb,
                message_thread_id=message.message_thread_id,
            )

        @r.message(Command("settings", ignore_case=True))
        @r.message(F.text.in_({BTN_MORE, OLD_BTN_SETTINGS}))
        async def cmd_settings(message: Message) -> None:
            if not await self._guard_message(message):
                return
            text, kb = self._settings_text_and_kb()
            await self.send_tracked_message(
                message.chat.id,
                text,
                parse_mode="MarkdownV2",
                reply_markup=kb,
                message_thread_id=message.message_thread_id,
            )

        @r.message(Command("stopgen", ignore_case=True))
        @r.message(Command("stop", ignore_case=True))
        @r.message(Command("esc", ignore_case=True))
        @r.message(F.text == OLD_BTN_ESCAPE)
        async def cmd_stop(message: Message) -> None:
            if not await self._guard_message(message):
                return
            eff_tid = _normalize_thread_id(message.message_thread_id)
            t_title, t_idx, notice = self._resolve_target_for_message(message)
            if notice:
                await self.send_temp_info(
                    message.chat.id,
                    escape_mdv2(notice),
                    reply_to_message_id=message.message_id,
                    message_thread_id=eff_tid,
                    delay=2.5,
                )
                return
            chat_match = self._resolve_chat_topic_for_message(message)
            pending_match = self._resolve_pending_chat_topic_for_message(message) if not chat_match else None
            stop_result: list[bool] = [False]

            async def _do_stop() -> tuple[bool, str]:
                ok_s, info_s, used_esc_s = await self._stop_generation_for_target(t_title, t_idx)
                stop_result[0] = used_esc_s
                return ok_s, info_s

            ok, info, is_act_err = await self._with_topic_activation_guard(
                chat_match=chat_match,
                pending_match=pending_match,
                t_title=t_title,
                t_idx=t_idx,
                submit=False,
                action=_do_stop,
            )
            used_esc = stop_result[0]
            if ok:
                label = (
                    f"⏹ Генерация отменена \\(Esc\\) в {mdv2_code(info)}"
                    if used_esc
                    else f"⏹ {escape_mdv2(info)}"
                )
                await self.send_temp_info(
                    message.chat.id,
                    label,
                    reply_to_message_id=message.message_id,
                    message_thread_id=eff_tid,
                )
            else:
                msg_text = escape_mdv2(info) if is_act_err else f"❌ {escape_mdv2(info)}"
                sent = await self._reply_mdv2(message, msg_text)
                await self._track_sent_async(message.chat.id, sent.message_id)

        @r.message(Command("draft", ignore_case=True))
        async def cmd_draft(message: Message, command: CommandObject) -> None:
            if not await self._guard_message(message):
                return
            text = (command.args or "").strip()
            if not text:
                await self.send_temp_info(
                    message.chat.id,
                    f"Использование: {mdv2_code('/draft текст')}",
                    message_thread_id=message.message_thread_id,
                )
                return
            await self._forward_text_to_ide(
                message,
                text,
                submit_override=False,
                allow_dm_in_forum_mode=False,
            )

        @r.message(Command("clear", ignore_case=True))
        async def cmd_clear(message: Message) -> None:
            if not await self._guard_message(message):
                return
            if self.cfg.forum_chat_id and message.chat and message.chat.id == self.cfg.forum_chat_id:
                await self.send_temp_info(
                    message.chat.id,
                    escape_mdv2("ℹ️ Очистка истории работает только в личном чате с ботом (в форуме сообщения хранятся в топиках)."),
                    reply_to_message_id=message.message_id,
                    message_thread_id=message.message_thread_id,
                    delay=3.5,
                )
                return
            await self.clear_chat_history(message.chat.id, extra_ids=[message.message_id])
            await self.send_temp_info(
                message.chat.id,
                escape_mdv2("🧹 Чат очищен"),
                message_thread_id=message.message_thread_id,
            )

        @r.message(Command("help", ignore_case=True))
        async def cmd_help(message: Message) -> None:
            if not await self._guard_message(message):
                return
            chat_note = (
                mdv2_italic(
                    "Переписка, шаги модели и субагенты отображаются в топиках форума.\n"
                    "Для открытого проекта топики чатов держатся открытыми; для других проектов создаются по мере открытия чатов."
                )
                + "\n\n"
                if self.cfg.forum_chat_id
                else ""
            )
            help_body = escape_mdv2(
                "• /panel — живой пульт управления IDE\n"
                "• /windows — окна IDE и топики проектов\n"
                "• /chats — чаты текущего окна и ссылки на топики\n"
                "• /sync_topics — синхронизировать топики окон и чатов\n"
                "• /new_chat — новый чат в окне\n"
                "• /stop — остановить генерацию / Esc\n"
                "• /model — сменить модель в IDE\n"
                "• /mode — режим разрешений (Turbo/Auto/Ask)\n"
                "• /quota — квоты моделей и размер контекста\n"
                "• /open [путь] — открыть проект или папку\n"
                "• /new_window — открыть новое окно IDE\n"
                "• /files — последние вложения\n"
                "• /draft <текст> — вставить без отправки (в топике)\n"
                "• /clear — очистить личный чат бота\n"
                "• /settings — настройки\n\n"
                "Короткие алиасы: /status (→ /panel), /context (→ /quota), /stopgen и /esc (→ /stop)"
            )
            await self.send_tracked_message(
                message.chat.id,
                f"{mdv2_bold('🎛 Antigravity IDE Remote — команды')}\n\n{chat_note}{help_body}",
                parse_mode="MarkdownV2",
                message_thread_id=message.message_thread_id,
            )

        # ---- Panel & navigation callbacks ----
        @r.callback_query(F.data.in_({"act:panel", "act:status"}))
        async def cb_panel(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            await self._answer_callback_safe(callback)
            t_title, t_idx, notice = self._resolve_target_for_callback(callback)
            topic_cid = self._resolve_conv_id_for_topic_message(callback.message)
            text, kb = await self._panel_text_and_kb(
                target_title=None if notice else t_title,
                target_index=None if notice else t_idx,
                conv_id=topic_cid,
            )
            if callback.message:
                await self._edit_mdv2(callback.message, text, reply_markup=kb)

        @r.callback_query(F.data == "act:quota")
        async def cb_quota(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            await self._answer_callback_safe(callback, "Обновляю квоты…")
            t_title, t_idx, notice = self._resolve_target_for_callback(callback)
            topic_cid = self._resolve_conv_id_for_topic_message(callback.message)
            text, kb = await self._quota_and_context_text_and_kb(
                target_title=None if notice else t_title,
                target_index=None if notice else t_idx,
                conv_id=topic_cid,
            )
            if callback.message:
                await self._edit_mdv2(callback.message, text, reply_markup=kb)

        @r.callback_query(F.data == "act:windows")
        async def cb_windows(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            await self._answer_callback_safe(callback)
            text, kb = await self._windows_text_and_kb()
            if callback.message:
                await self._edit_mdv2(callback.message, text, reply_markup=kb)

        @r.callback_query(F.data == "act:chats")
        async def cb_chats(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            await self._answer_callback_safe(callback)
            t_wkey = (
                self._resolve_target_window_key_for_message(callback.message)
                if callback.message
                else None
            )
            t_title, t_idx, notice = self._resolve_target_for_callback(callback)
            text, kb = await self._chats_text_and_kb(
                target_title=None if notice else t_title,
                target_index=None if notice else t_idx,
                target_wkey=t_wkey,
            )
            if callback.message:
                await self._edit_mdv2(callback.message, text, reply_markup=kb)

        @r.callback_query(F.data == "act:models")
        async def cb_models(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            t_title, t_idx, notice = self._resolve_target_for_callback(callback)
            if notice:
                await self._answer_callback_safe(callback, notice[:180], show_alert=True)
                return
            await self._answer_callback_safe(callback, "Читаю модели…")
            text, kb = await self._models_text_and_kb(target_title=t_title, target_index=t_idx)
            if callback.message:
                await self._edit_mdv2(callback.message, text, reply_markup=kb)

        @r.callback_query(F.data == "act:modes")
        async def cb_modes(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            t_title, t_idx, notice = self._resolve_target_for_callback(callback)
            if notice:
                await self._answer_callback_safe(callback, notice[:180], show_alert=True)
                return
            await self._answer_callback_safe(callback, "Читаю режимы…")
            text, kb = await self._modes_text_and_kb(target_title=t_title, target_index=t_idx)
            if callback.message:
                await self._edit_mdv2(callback.message, text, reply_markup=kb)

        @r.callback_query(F.data == "act:settings")
        async def cb_settings_open(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            text, kb = self._settings_text_and_kb()
            if callback.message:
                await self._edit_mdv2(callback.message, text, reply_markup=kb)
            await self._answer_callback_safe(callback)

        @r.callback_query(F.data == "act:files")
        async def cb_files(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            await self._answer_callback_safe(callback)
            chat_id = callback.message.chat.id if callback.message else callback.from_user.id
            eff_tid = _normalize_thread_id(callback.message.message_thread_id) if callback.message else None
            await self._resend_recent_files(chat_id, eff_tid)

        @r.callback_query(F.data == "act:clearchat")
        async def cb_clearchat(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            chat_id = callback.message.chat.id if callback.message else callback.from_user.id
            eff_tid = _normalize_thread_id(callback.message.message_thread_id) if callback.message else None
            if self.cfg.forum_chat_id and chat_id == self.cfg.forum_chat_id:
                await self._answer_callback_safe(
                    callback,
                    "Очистка истории работает только в личном чате с ботом.",
                    show_alert=True,
                )
                return
            await self._answer_callback_safe(callback, "Очищаю…")
            extra = [callback.message.message_id] if callback.message else None
            await self.clear_chat_history(chat_id, extra_ids=extra)
            await self.send_temp_info(chat_id, escape_mdv2("🧹 Чат очищен"), message_thread_id=eff_tid)

        @r.callback_query(F.data == "act:newwin")
        async def cb_newwin(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            ok, msg = await self._create_new_window_and_focus()
            text, kb = await self._windows_text_and_kb()
            if callback.message:
                eff_tid = _normalize_thread_id(callback.message.message_thread_id)
                if not ok:
                    await self._edit_mdv2(
                        callback.message,
                        f"❌ {escape_mdv2(msg)}\n\n{text}",
                        reply_markup=kb,
                    )
                else:
                    await self._edit_mdv2(callback.message, text, reply_markup=kb)
                    await self.send_temp_info(
                        callback.message.chat.id, f"✅ {escape_mdv2(msg)}", message_thread_id=eff_tid
                    )
            await self._answer_callback_safe(callback, msg[:180], show_alert=not ok)

        @r.callback_query(F.data == "act:openmenu")
        async def cb_openmenu(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            text, kb = await self._open_menu_text_and_kb()
            if callback.message:
                await self._edit_mdv2(callback.message, text, reply_markup=kb)
            await self._answer_callback_safe(callback)

        @r.callback_query(F.data == "act:browse_root")
        async def cb_browse_root(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            text, kb = await self._browser_text_and_kb(self.cfg.browser_default_dir)
            if callback.message:
                await self._edit_mdv2(callback.message, text, reply_markup=kb)
            await self._answer_callback_safe(callback)

        @r.callback_query(F.data == "act:askpath")
        async def cb_askpath(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            uid = callback.from_user.id
            chat_id = callback.message.chat.id if callback.message else uid
            eff_tid = _normalize_thread_id(callback.message.message_thread_id) if callback.message else None
            self._sweep_expired_prompts()
            self.state.awaiting_custom_answer_for.pop(uid, None)
            self.state.awaiting_folder_path_for[uid] = {
                "chat_id": chat_id,
                "thread_id": eff_tid,
                "ts": time.time(),
            }
            await self._answer_callback_safe(callback)
            if callback.message:
                await self._send_mdv2(
                    chat_id,
                    "⌨️ Отправьте абсолютный путь к папке для открытия в Antigravity IDE\\.\n"
                    f"Например: {mdv2_code('~/Documents/repos/my-project')}",
                    message_thread_id=eff_tid,
                )

        # ---- Direct IDE chat actions ----
        @r.callback_query(F.data.startswith("ide:"))
        async def cb_ide_action(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            act = (callback.data or "").split(":", 1)[1]
            chat_id = callback.message.chat.id if callback.message else callback.from_user.id
            eff_tid = _normalize_thread_id(callback.message.message_thread_id) if callback.message else None

            if act == "undo_ask":
                _, _, ask_notice = self._resolve_target_for_callback(callback)
                if ask_notice:
                    await self._answer_callback_safe(callback, ask_notice[:180], show_alert=True)
                    return
                kb = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(text="↩️ Да, откатить", callback_data="ide:undo_confirm"),
                            InlineKeyboardButton(text="Отмена", callback_data="act:panel"),
                        ]
                    ]
                )
                if callback.message:
                    await self._edit_mdv2(
                        callback.message,
                        f"↩️ {mdv2_bold('Откатить чат к последнему чекпоинту в IDE?')}\n"
                        f"Будет нажата последняя кнопка {mdv2_code('Undo to this point')}\\.",
                        reply_markup=kb,
                    )
                await self._answer_callback_safe(callback)
                return

            t_title, t_idx, notice = self._resolve_target_for_callback(callback)
            if notice:
                await self._answer_callback_safe(callback, notice[:180], show_alert=True)
                return

            chat_match = self._resolve_chat_topic_for_message(callback.message) if callback.message else None
            pending_match = (
                self._resolve_pending_chat_topic_for_message(callback.message)
                if (callback.message and not chat_match)
                else None
            )

            async def _guarded(fn: Callable[[], Awaitable[tuple[bool, str]]]) -> tuple[bool, str]:
                ok_g, info_g, _ = await self._with_topic_activation_guard(
                    chat_match=chat_match,
                    pending_match=pending_match,
                    t_title=t_title,
                    t_idx=t_idx,
                    submit=False,
                    action=fn,
                )
                return ok_g, info_g

            already_notified = False
            if act == "newchat":
                if callback.message:
                    ok, info = await self._execute_new_chat(callback.message, is_callback=True)
                    already_notified = True
                else:
                    ok, info = await self.ide.press_ide_button(
                        NEW_CHAT_RE, "Новый чат", target_title=t_title, target_index=t_idx
                    )
            elif act == "stop":
                used_esc_flag = [False]

                async def _do_stop_cb() -> tuple[bool, str]:
                    ok_s, info_s, used_esc_s = await self._stop_generation_for_target(t_title, t_idx)
                    used_esc_flag[0] = used_esc_s
                    return ok_s, info_s

                ok, info = await _guarded(_do_stop_cb)
                if ok and used_esc_flag[0]:
                    info = f"Esc отправлен в «{info}»"
            elif act == "accall":
                ok, info = await _guarded(
                    lambda: self.ide.press_changes_button("accept", t_title, t_idx)
                )
            elif act == "rejall":
                ok, info = await _guarded(
                    lambda: self.ide.press_changes_button("reject", t_title, t_idx)
                )
            elif act == "undo_confirm":
                ok, info = await _guarded(
                    lambda: self.ide.press_ide_button(
                        UNDO_RE, "Undo", t_title, t_idx, pick_last=True
                    )
                )
            elif act == "fork":
                ok, info = await _guarded(
                    lambda: self.ide.press_ide_button(
                        FORK_RE, "Fork", t_title, t_idx, pick_last=True
                    )
                )
            elif act == "review":
                ok, info = await _guarded(
                    lambda: self.ide.press_ide_button(
                        REVIEW_RE, "Review", t_title, t_idx, pick_last=True
                    )
                )
            elif act == "sidepanel":
                ok, info = await self.ide.press_ide_button(
                    TOGGLE_SIDE_PANEL_RE, "Панель чата", t_title, t_idx
                )
            elif act == "sidebar":
                ok, info = await self.ide.press_ide_button(
                    TOGGLE_SIDEBAR_RE, "Сайдбар", t_title, t_idx
                )
            else:
                await self._answer_callback_safe(callback, "Неизвестное действие", show_alert=True)
                return

            if ok:
                if not already_notified:
                    if act in {"newchat", "accall", "rejall", "undo_confirm", "fork"}:
                        self._notify_poll(f"tg:ide:{act}")
                    if act == "newchat":
                        self._notify_topic_sync("tg:ide:newchat")
                await self._answer_callback_safe(callback, info[:180])
                if not (act == "newchat" and self.cfg.forum_chat_id and self.on_new_chat):
                    await self.send_temp_info(
                        chat_id, f"✅ {escape_mdv2(info)}", message_thread_id=eff_tid
                    )
                if callback.message and act in {"newchat", "accall", "rejall", "undo_confirm", "fork"}:
                    topic_cid = self._resolve_conv_id_for_topic_message(callback.message)
                    text, kb = await self._panel_text_and_kb(
                        target_title=t_title, target_index=t_idx, conv_id=topic_cid
                    )
                    await self._edit_mdv2(callback.message, text, reply_markup=kb)
            else:
                await self._answer_callback_safe(callback, info[:180], show_alert=True)

        # ---- Model & permission mode selection ----
        @r.callback_query(F.data.startswith("mdl:"))
        async def cb_select_model(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            await self._select_popup_option(
                callback,
                popup_re=MODEL_POPUP_RE,
                token_map=self.state.model_tokens,
                icon="🧠",
                label="Модель",
            )

        @r.callback_query(F.data.startswith("mod:"))
        async def cb_select_mode(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            await self._select_popup_option(
                callback,
                popup_re=MODE_POPUP_RE,
                token_map=self.state.mode_tokens,
                icon="⚡",
                label="Режим",
            )

        # ---- Window switching / focusing ----
        @r.callback_query(F.data.startswith("win:") | F.data.startswith("winf:"))
        async def cb_switch_win(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            data = callback.data or ""
            focus_only = data.startswith("winf:")
            parts = data.split(":", 1)
            if len(parts) != 2 or not parts[1]:
                await self._answer_callback_safe(callback, "Некорректные данные", show_alert=True)
                return
            tok = parts[1]
            wkey = self._window_tokens.get(tok)
            if not wkey:
                await self._answer_callback_safe(
                    callback, "Список окон устарел, обновите его.", show_alert=True
                )
                return

            windows = await self.ide.list_windows()
            target_win = next((w for w in windows if window_key_for(w) == wkey), None)
            if not target_win:
                await self._answer_callback_safe(callback, "Окно больше не открыто.", show_alert=True)
                return

            bring_to_front = focus_only or bool(self.cfg.forum_chat_id)
            ok, title = await self.ide.focus_window(
                index=target_win.index,
                title=target_win.title,
                restore_focus=(not bring_to_front),
            )
            if not ok:
                await self._answer_callback_safe(callback, title[:180], show_alert=True)
                return

            styles_map = await self._ensure_styles_for_windows_async(windows)
            label = self._window_display(target_win, styles_map)
            refreshed = await self.ide.list_windows()
            active_win = next((w for w in refreshed if window_key_for(w) == wkey), None) or target_win
            self.state.target_window_index = active_win.index
            self.state.target_window_title = active_win.title
            await self._save_state()
            await self._answer_callback_safe(
                callback,
                f"Фокус: {title[:60]}" if bring_to_front else f"Выбрано: {title[:60]}",
            )

            chat_id = callback.message.chat.id if callback.message else callback.from_user.id
            eff_tid = _normalize_thread_id(callback.message.message_thread_id) if callback.message else None

            if self.cfg.forum_chat_id or focus_only:
                if callback.message:
                    text, kb = await self._windows_text_and_kb(windows=refreshed)
                    await self._edit_mdv2(callback.message, text, reply_markup=kb)
                await self.send_temp_info(
                    chat_id, f"🎯 Фокус на окне: {mdv2_code(label)}", message_thread_id=eff_tid
                )
                return

            extra_ids = [callback.message.message_id] if callback.message else None
            await self.clear_chat_history(chat_id, extra_ids=extra_ids)
            await self.send_temp_info(
                chat_id, f"🎯 Активное окно: {mdv2_code(label)}", message_thread_id=eff_tid
            )
            await self.send_last_ide_messages(
                chat_id, active_win, message_thread_id=eff_tid, windows=refreshed
            )

        # ---- Folders & browser ----
        @r.callback_query(F.data.startswith("opn:") | F.data.startswith("opb:"))
        async def cb_open_folder(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            parts = (callback.data or "").split(":")
            if len(parts) != 3 or parts[2] not in {"n", "r"} or not parts[1]:
                await self._answer_callback_safe(callback, "Некорректные данные", show_alert=True)
                return
            kind, tok, mode = parts
            mapping = self.state.recent_folder_tokens if kind == "opn" else self.state.folder_browser_paths
            path_str = mapping.get(tok)
            if not path_str:
                await self._answer_callback_safe(
                    callback, "Кнопка устарела, откройте меню заново.", show_alert=True
                )
                return
            ok, msg = await self._open_folder_and_focus(path_str, new_window=(mode == "n"))
            if callback.message:
                eff_tid = _normalize_thread_id(callback.message.message_thread_id)
                text, kb = await self._panel_text_and_kb()
                if not ok:
                    await self._edit_mdv2(
                        callback.message,
                        f"❌ {escape_mdv2(msg)}\n\n{text}",
                        reply_markup=kb,
                    )
                else:
                    await self._edit_mdv2(callback.message, text, reply_markup=kb)
                    await self.send_temp_info(
                        callback.message.chat.id, f"✅ {escape_mdv2(msg)}", message_thread_id=eff_tid
                    )
            await self._answer_callback_safe(callback, msg[:180], show_alert=not ok)

        @r.callback_query(F.data.startswith("br:"))
        async def cb_browse_dir(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            parts = (callback.data or "").split(":", 1)
            if len(parts) != 2 or not parts[1]:
                await self._answer_callback_safe(callback, "Некорректные данные", show_alert=True)
                return
            tok = parts[1]
            path_str = self.state.folder_browser_paths.get(tok)
            if not path_str:
                await self._answer_callback_safe(callback, "Кнопка устарела", show_alert=True)
                return
            allowed, resolved = self._is_path_allowed(path_str)
            if not allowed or resolved is None:
                await self._answer_callback_safe(
                    callback, "⛔ Путь вне разрешённых папок проектов.", show_alert=True
                )
                return
            text, kb = await self._browser_text_and_kb(resolved)
            if callback.message:
                await self._edit_mdv2(callback.message, text, reply_markup=kb)
            await self._answer_callback_safe(callback)

        @r.callback_query(F.data.startswith("ctop:"))
        async def cb_open_chat_topic(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            if not self.cfg.forum_chat_id or not self.on_open_chat_topic:
                await self._answer_callback_safe(callback, "Доступно только в форум-режиме.", show_alert=True)
                return
            parts = (callback.data or "").split(":", 1)
            if len(parts) != 2 or not parts[1]:
                await self._answer_callback_safe(callback, "Некорректные данные", show_alert=True)
                return
            conv_id = self.state.chat_tokens.get(parts[1])
            if not conv_id or not _is_valid_conv_id(conv_id):
                await self._answer_callback_safe(callback, "Список устарел, обновите /chats.", show_alert=True)
                return
            t_wkey = (
                self._resolve_target_window_key_for_message(callback.message)
                if callback.message
                else None
            )
            tid, url, created = await self.on_open_chat_topic(conv_id, t_wkey or "")
            if not tid:
                await self._answer_callback_safe(callback, "Не удалось создать топик для чата.", show_alert=True)
                return
            await self._answer_callback_safe(
                callback,
                "Топик создан!" if created else "Топик уже существует.",
            )
            if callback.message:
                t_title, t_idx, notice = self._resolve_target_for_callback(callback)
                text, kb = await self._chats_text_and_kb(
                    target_title=None if notice else t_title,
                    target_index=None if notice else t_idx,
                    target_wkey=t_wkey,
                )
                await self._edit_mdv2(callback.message, text, reply_markup=kb)
                if url:
                    await self.send_temp_info(
                        callback.message.chat.id,
                        f"💬 Топик готов → {mdv2_link('перейти в топик', url)}",
                        message_thread_id=callback.message.message_thread_id,
                        delay=8.0,
                    )

        @r.callback_query(F.data.startswith("chat:"))
        async def cb_select_chat(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            if self.cfg.forum_chat_id:
                await self._answer_callback_safe(
                    callback, "Список устарел — откройте /chats заново.", show_alert=True
                )
                return
            parts = (callback.data or "").split(":", 1)
            if len(parts) != 2 or not parts[1]:
                await self._answer_callback_safe(callback, "Некорректные данные", show_alert=True)
                return
            tok = parts[1]
            if tok == "auto":
                self.state.selected_conversation_id = "auto"
            else:
                conv_id = self.state.chat_tokens.get(tok)
                if not conv_id or not _is_valid_conv_id(conv_id):
                    await self._answer_callback_safe(callback, "Кнопка устарела", show_alert=True)
                    return
                self.state.selected_conversation_id = conv_id
            await self._save_state()
            text, kb = await self._chats_text_and_kb()
            if callback.message:
                await self._edit_mdv2(callback.message, text, reply_markup=kb)
            await self._answer_callback_safe(callback, "Обновлено")

        @r.callback_query(F.data.startswith("set:"))
        async def cb_settings(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            parts = (callback.data or "").split(":", 1)
            if len(parts) != 2 or not parts[1]:
                await self._answer_callback_safe(callback, "Некорректные данные", show_alert=True)
                return
            key = parts[1]
            if key == "autosubmit":
                self.state.auto_submit = not self.state.auto_submit
            elif key == "mirror":
                self.state.mirror_enabled = not self.state.mirror_enabled
            elif key == "progress":
                self.state.show_progress = not self.state.show_progress
            elif key == "tempmedia":
                self.state.send_temp_media = not self.state.send_temp_media
            elif key == "shortcut":
                order = ["cmd+l", "cmd+shift+l", "none"]
                cur = self._active_focus_shortcut()
                self.state.focus_shortcut = order[(order.index(cur) + 1) % len(order)] if cur in order else order[0]
            elif key == "submitkey":
                order = ["ctrl+enter", "cmd+enter", "enter"]
                cur = self._active_submit_key()
                self.state.submit_key = order[(order.index(cur) + 1) % len(order)] if cur in order else order[0]
            else:
                await self._answer_callback_safe(callback, "Некорректная настройка", show_alert=True)
                return
            await self._save_state()
            text, kb = self._settings_text_and_kb()
            if callback.message:
                await self._edit_mdv2(callback.message, text, reply_markup=kb)
            await self._answer_callback_safe(callback, "Сохранено")

        # ---- File changes card callbacks ----
        @r.callback_query(F.data.startswith("chg:"))
        async def cb_file_changes(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            parts = (callback.data or "").split(":")
            if len(parts) != 3 or parts[1] not in _CHANGES_ACTION_MAP or not parts[2]:
                await self._answer_callback_safe(callback, "Некорректные данные", show_alert=True)
                return
            act_code, cid = parts[1], parts[2]
            action = _CHANGES_ACTION_MAP[act_code]
            changes = self.state.pending_changes.get(cid)
            if not changes:
                await self._answer_callback_safe(callback, "Карточка изменений устарела.", show_alert=True)
                return
            if changes.resolved:
                await self._answer_callback_safe(callback, "Уже обработано.")
                return
            if cid in self._inflight_changes:
                await self._answer_callback_safe(callback, "Уже обрабатывается…")
                return

            items = list(self.state.pending_changes.items())
            cur_pos = next((i for i, (k, _) in enumerate(items) if k == cid), -1)
            has_newer = any(
                k != cid
                and not other.resolved
                and other.conversation_id == changes.conversation_id
                and (
                    other.created_at > changes.created_at
                    or (other.created_at == changes.created_at and i > cur_pos)
                )
                for i, (k, other) in enumerate(items)
            )
            if has_newer:
                changes.resolved = True
                changes.action = "superseded"
                await self._save_state()
                if callback.message:
                    await self._edit_mdv2(
                        callback.message,
                        format_changes_card(changes),
                        reply_markup=None,
                    )
                await self._answer_callback_safe(
                    callback,
                    "Эта карточка устарела — используйте самую свежую карточку изменений.",
                    show_alert=True,
                )
                return

            self._inflight_changes.add(cid)
            try:
                t_title, t_idx, notice = self._resolve_target_for_callback(
                    callback, changes.conversation_id
                )
                if notice:
                    await self._answer_callback_safe(callback, notice[:180], show_alert=True)
                    return

                chat_match = self._resolve_conv_for_activation(
                    changes.conversation_id, callback.message
                )
                pending_match = (
                    self._resolve_pending_chat_topic_for_message(callback.message)
                    if (not chat_match and callback.message is not None)
                    else None
                )
                ok, info, _ = await self._with_topic_activation_guard(
                    chat_match=chat_match,
                    pending_match=pending_match,
                    t_title=t_title,
                    t_idx=t_idx,
                    submit=False,
                    action=lambda: self.ide.press_changes_button(
                        action=action,
                        target_title=t_title,
                        target_index=t_idx,
                    ),
                )
                if not ok:
                    await self._answer_callback_safe(callback, info[:180], show_alert=True)
                    return

                changes.resolved = True
                changes.action = "accepted" if action == "accept" else "rejected"
                await self._save_state()
                self._notify_poll(f"tg:changes:{action}")
                if callback.message:
                    eff_tid = _normalize_thread_id(callback.message.message_thread_id)
                    await self._edit_mdv2(callback.message, format_changes_card(changes))
                    await self.send_temp_info(
                        callback.message.chat.id, f"✅ {escape_mdv2(info)}", message_thread_id=eff_tid
                    )
                await self._answer_callback_safe(callback, info[:180])
            finally:
                self._inflight_changes.discard(cid)

        # ---- Question callbacks ----
        @r.callback_query(F.data.startswith("qopt:"))
        async def cb_qopt(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            parts = (callback.data or "").split(":")
            if len(parts) != 3 or not parts[1]:
                await self._answer_callback_safe(callback, "Некорректные данные", show_alert=True)
                return
            qid, idx_str = parts[1], parts[2]
            try:
                idx = int(idx_str)
            except ValueError:
                await self._answer_callback_safe(callback, "Некорректные данные", show_alert=True)
                return
            q = self.state.pending_questions.get(qid)
            if not q or q.answered:
                await self._answer_callback_safe(callback, "Вопрос уже закрыт или устарел.", show_alert=True)
                return
            if idx < 0 or idx >= len(q.options):
                await self._answer_callback_safe(callback, "Некорректные данные", show_alert=True)
                return

            if q.is_multi_select:
                if qid in self._inflight_questions:
                    await self._answer_callback_safe(callback, "Ответ уже отправляется…")
                    return
                if idx in q.selected_indices:
                    q.selected_indices.remove(idx)
                else:
                    q.selected_indices.append(idx)
                await self._save_state()
                if callback.message:
                    try:
                        await callback.message.edit_reply_markup(
                            reply_markup=build_question_keyboard(q)
                        )
                    except TelegramBadRequest as exc:
                        if not _is_ignorable_edit_error(str(exc).lower()):
                            log.warning("edit_reply_markup failed on qopt: %s", exc)
                await self._answer_callback_safe(callback)
                return

            if qid in self._inflight_questions:
                await self._answer_callback_safe(callback, "Ответ уже отправляется…")
                return
            answer_text = _sanitize_option_text(q.options[idx])
            if _question_answer_needs_confirm(q, [idx], answer_text):
                _, _, notice = self._resolve_target_for_callback(callback, q.conversation_id)
                if notice:
                    await self._answer_callback_safe(callback, notice[:180], show_alert=True)
                    return
                await self._send_question_confirm(
                    callback,
                    q,
                    answer_text,
                    poll_reason="tg:qopt",
                    answered_label="Отправлен ответ:",
                    ok_toast="Ответ отправлен в Antigravity",
                )
                return

            await self._submit_question_answer(
                callback,
                q,
                answer_text,
                poll_reason="tg:qopt",
                answered_label="Отправлен ответ:",
                ok_toast="Ответ отправлен в Antigravity",
            )

        @r.callback_query(F.data.startswith("qsub:"))
        async def cb_qsub(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            parts = (callback.data or "").split(":", 1)
            if len(parts) != 2 or not parts[1]:
                await self._answer_callback_safe(callback, "Некорректные данные", show_alert=True)
                return
            qid = parts[1]
            q = self.state.pending_questions.get(qid)
            if not q or q.answered:
                await self._answer_callback_safe(callback, "Вопрос уже закрыт.", show_alert=True)
                return
            if qid in self._inflight_questions:
                await self._answer_callback_safe(callback, "Ответ уже отправляется…")
                return
            if not q.selected_indices:
                await self._answer_callback_safe(
                    callback, "Сначала выберите хотя бы один вариант.", show_alert=True
                )
                return
            selected_indices = sorted({i for i in q.selected_indices if 0 <= i < len(q.options)})
            if not selected_indices:
                await self._answer_callback_safe(callback, "Некорректные данные", show_alert=True)
                return
            selected = [_sanitize_option_text(q.options[i]) for i in selected_indices]
            answer_text = "; ".join(selected)
            if _question_answer_needs_confirm(q, selected_indices, answer_text):
                _, _, notice = self._resolve_target_for_callback(callback, q.conversation_id)
                if notice:
                    await self._answer_callback_safe(callback, notice[:180], show_alert=True)
                    return
                await self._send_question_confirm(
                    callback,
                    q,
                    answer_text,
                    poll_reason="tg:qsub",
                    answered_label="Отправлен выбор:",
                    ok_toast="Отправлено!",
                )
                return
            await self._submit_question_answer(
                callback,
                q,
                answer_text,
                poll_reason="tg:qsub",
                answered_label="Отправлен выбор:",
                ok_toast="Отправлено!",
            )

        @r.callback_query(F.data.startswith("qcf:"))
        async def cb_qcf(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            parts = (callback.data or "").split(":", 1)
            if len(parts) != 2 or not parts[1]:
                await self._answer_callback_safe(callback, "Некорректные данные", show_alert=True)
                return
            tok = parts[1]
            self._sweep_expired_qconfirms()
            entry = self._qconfirm_tokens.get(tok)
            if not entry:
                if callback.message:
                    await self._edit_mdv2(
                        callback.message,
                        f"⌛ {mdv2_bold('Подтверждение истекло или уже использовано.')}",
                        reply_markup=None,
                    )
                await self._answer_callback_safe(
                    callback, "Подтверждение истекло или уже использовано.", show_alert=True
                )
                return
            if entry.get("user_id") != callback.from_user.id:
                await self._answer_callback_safe(
                    callback, "Это подтверждение запросил другой пользователь.", show_alert=True
                )
                return
            if callback.message:
                eff_tid = _normalize_thread_id(callback.message.message_thread_id)
                if (
                    entry.get("chat_id") != callback.message.chat.id
                    or _normalize_thread_id(entry.get("thread_id")) != eff_tid
                ):
                    await self._answer_callback_safe(callback, "Некорректный контекст подтверждения.", show_alert=True)
                    return
            qid = str(entry.get("qid") or "")
            q = self.state.pending_questions.get(qid)
            if not q or q.answered:
                self._qconfirm_tokens.pop(tok, None)
                if callback.message:
                    await self._edit_mdv2(
                        callback.message,
                        f"ℹ️ {mdv2_bold('Вопрос уже закрыт или устарел.')}",
                        reply_markup=None,
                    )
                await self._answer_callback_safe(callback, "Вопрос уже закрыт или устарел.", show_alert=True)
                return
            if qid in self._inflight_questions:
                await self._answer_callback_safe(callback, "Ответ уже отправляется…")
                return
            ok = await self._submit_question_answer(
                callback,
                q,
                str(entry.get("answer_text") or ""),
                poll_reason=str(entry.get("poll_reason") or "tg:qcf"),
                answered_label=str(entry.get("answered_label") or "Отправлен ответ:"),
                ok_toast=str(entry.get("ok_toast") or "Отправлено!"),
                edit_callback_message=False,
            )
            if ok:
                self._qconfirm_tokens.pop(tok, None)
                if callback.message:
                    await self._edit_mdv2(
                        callback.message,
                        f"✅ {mdv2_bold('Отправка подтверждена')}",
                        reply_markup=None,
                    )

        @r.callback_query(F.data.startswith("qcx:"))
        async def cb_qcx(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            parts = (callback.data or "").split(":", 1)
            if len(parts) != 2 or not parts[1]:
                await self._answer_callback_safe(callback, "Некорректные данные", show_alert=True)
                return
            tok = parts[1]
            self._sweep_expired_qconfirms()
            entry = self._qconfirm_tokens.get(tok)
            if entry and entry.get("user_id") != callback.from_user.id:
                await self._answer_callback_safe(
                    callback, "Это подтверждение запросил другой пользователь.", show_alert=True
                )
                return
            self._qconfirm_tokens.pop(tok, None)
            if callback.message:
                await self._edit_mdv2(
                    callback.message,
                    f"✖️ {mdv2_bold('Отправка отменена')}",
                    reply_markup=None,
                )
            await self._answer_callback_safe(callback, "Отменено")

        @r.callback_query(F.data.startswith("qcus:"))
        async def cb_qcus(callback: CallbackQuery) -> None:
            if not await self._guard_callback(callback):
                return
            parts = (callback.data or "").split(":", 1)
            if len(parts) != 2 or not parts[1]:
                await self._answer_callback_safe(callback, "Некорректные данные", show_alert=True)
                return
            qid = parts[1]
            q = self.state.pending_questions.get(qid)
            if not q or q.answered:
                await self._answer_callback_safe(callback, "Вопрос уже закрыт.", show_alert=True)
                return
            _, _, notice = self._resolve_target_for_callback(callback, q.conversation_id)
            if notice:
                await self._answer_callback_safe(callback, notice[:180], show_alert=True)
                return
            uid = callback.from_user.id
            chat_id = callback.message.chat.id if callback.message else uid
            eff_tid = _normalize_thread_id(callback.message.message_thread_id) if callback.message else None
            self._sweep_expired_prompts()
            self.state.awaiting_folder_path_for.pop(uid, None)
            self.state.awaiting_custom_answer_for[uid] = {
                "qid": qid,
                "chat_id": chat_id,
                "thread_id": eff_tid,
                "ts": time.time(),
            }
            await self._answer_callback_safe(callback)
            if callback.message:
                header = "✍️ Введите свой ответ на вопрос:\n"
                budget = max(80, _MDV2_MAX_UTF16 - utf16_len(header) - 2)
                body = _escape_mdv2_max_utf16(_sanitize_option_text(q.question_text), budget)
                prompt_text = f"{header}_{body}_" if body else header.rstrip("\n")
                await self._send_mdv2(chat_id, prompt_text, message_thread_id=eff_tid)

        # ---- User messages & attachments forwarded to IDE ----
        @r.message(F.photo | F.document | F.video | F.audio | F.voice | F.sticker)
        async def handle_attachment(message: Message) -> None:
            if not await self._guard_message(message):
                return
            await self._download_and_paste_attachment(message)

        @r.message(F.text)
        async def handle_text(message: Message) -> None:
            if not await self._guard_message(message):
                return
            uid = message.from_user.id if message.from_user else 0
            text = (message.text or "").strip()
            if not text:
                return
            if await self._reject_if_ide_command(
                message, message.text or "", entities=message.entities
            ):
                return

            now_ts = time.time()
            self._sweep_expired_prompts(now_ts)
            eff_tid = _normalize_thread_id(message.message_thread_id)

            fp_meta = self.state.awaiting_folder_path_for.get(uid)
            if fp_meta:
                same_place = (
                    fp_meta.get("chat_id") == message.chat.id
                    and _normalize_thread_id(fp_meta.get("thread_id")) == eff_tid
                )
                if same_place:
                    self.state.awaiting_folder_path_for.pop(uid, None)
                    ok, msg = await self._open_folder_and_focus(text, new_window=True)
                    if ok:
                        await self.send_temp_info(
                            message.chat.id,
                            f"✅ {escape_mdv2(msg)}",
                            reply_to_message_id=message.message_id,
                            message_thread_id=eff_tid,
                        )
                    else:
                        sent = await self._reply_mdv2(message, f"❌ {escape_mdv2(msg)}")
                        await self._track_sent_async(message.chat.id, sent.message_id)
                    return

            ca_meta = self.state.awaiting_custom_answer_for.get(uid)
            if ca_meta:
                same_place = (
                    ca_meta.get("chat_id") == message.chat.id
                    and _normalize_thread_id(ca_meta.get("thread_id")) == eff_tid
                )
                if same_place:
                    self.state.awaiting_custom_answer_for.pop(uid, None)
                    custom_qid = str(ca_meta.get("qid") or "")
                    q = self.state.pending_questions.get(custom_qid)
                    if q:
                        if q.answered:
                            await self.send_temp_info(
                                message.chat.id,
                                escape_mdv2("ℹ️ Вопрос уже закрыт."),
                                reply_to_message_id=message.message_id,
                                message_thread_id=eff_tid,
                                delay=2.5,
                            )
                            return
                        if custom_qid in self._inflight_questions:
                            await self.send_temp_info(
                                message.chat.id,
                                escape_mdv2("⏳ Ответ уже отправляется…"),
                                reply_to_message_id=message.message_id,
                                message_thread_id=eff_tid,
                                delay=2.5,
                            )
                            return
                        self._inflight_questions.add(custom_qid)
                        try:
                            ok = await self._forward_text_to_ide(
                                message,
                                text,
                                submit_override=True,
                                allow_dm_in_forum_mode=True,
                                conv_id_hint=q.conversation_id,
                            )
                            if ok:
                                q.answered = True
                                await self._save_state()
                                await self._edit_question_answered(
                                    q,
                                    text,
                                    label="Отправлен ответ:",
                                )
                        finally:
                            self._inflight_questions.discard(custom_qid)
                        return

                    await self.send_temp_info(
                        message.chat.id,
                        escape_mdv2("⚠️ Вопрос истёк или недоступен — ответ не отправлен."),
                        reply_to_message_id=message.message_id,
                        message_thread_id=eff_tid,
                        delay=3.5,
                    )
                    return

            await self._forward_text_to_ide(message, text)
