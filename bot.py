from __future__ import annotations

import asyncio
from collections import deque
import logging
import os
import re
import signal
import sys
import time
from pathlib import Path
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import GetUpdates
from aiogram.types import BotCommand
from aiogram.utils.backoff import BackoffConfig

from config import Config, is_valid_bot_token, load_config
from formatting import (
    escape_mdv2,
    is_image_path,
    mdv2_blockquote,
    mdv2_bold,
    mdv2_code,
    mdv2_expandable_blockquote,
    mdv2_italic,
    mdv2_link,
    mdv2_to_plain_fallback,
    split_markdown_to_mdv2,
    split_text,
    utf16_len,
)
from handlers import (
    NEW_CHAT_RE,
    BotHandlers,
    build_changes_keyboard,
    build_question_keyboard,
    format_changes_card,
    format_question_text,
)
from hook_server import HookServer
from ide_controller import IDEController, IDEWindow
from realtime_sync import RealtimeSync
from state import BridgeState
from styles import (
    WindowStyle,
    format_chat_topic_name,
    format_subagent_topic_name,
    format_window_badge,
    format_window_topic_name,
    get_icon_custom_emoji_id,
    resolve_custom_emoji_ids,
    window_key_for,
)
from watcher import TranscriptWatcher, WatchEvent

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logging.getLogger("watchfiles").setLevel(logging.WARNING)
log = logging.getLogger("antigravity-tg-bridge")

_SECRET_PATTERNS = (
    re.compile(r"(?<![0-9])\d{6,}:[A-Za-z0-9_-]{30,}(?![A-Za-z0-9_-])"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
)
_LOG_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[@-Z\\-_]")
_LOG_CTRL_NO_NL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_LOG_CTRL_ALL_RE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")
_SAFE_CONV_ID_RE = re.compile(r"^[0-9A-Za-z_-]{1,128}$")
_MAX_CHUNKS_PER_EVENT = 15
_TOPIC_SYNC_MIN_INTERVAL_SEC = 1.0
_FORUM_RATE_WINDOW_SEC = 60.0
_FORUM_RATE_MAX_OPS = 18
_FORUM_RATE_LOW_MAX_OPS = 12
_FORUM_STEP_CARD_MIN_INTERVAL_SEC = 2.0
_MAX_CHAIN_DELETE_FALLBACK = 10
_MAX_GET_UPDATES_RETRY_AFTER_SEC = 120.0
_POLLING_BACKOFF_CONFIG = BackoffConfig(min_delay=1.0, max_delay=30.0, factor=1.5, jitter=0.1)


class _ForumRateLimitedError(RuntimeError):
    """Raised when a forum API call is deferred by local rate limit or Telegram cooldown."""


class _GetUpdatesRetryAfterMiddleware(BaseRequestMiddleware):
    """Wait TelegramRetryAfter.retry_after on GetUpdates before letting dispatcher backoff retry."""

    async def __call__(
        self,
        make_request: Any,
        bot: Bot,
        method: Any,
    ) -> Any:
        if not isinstance(method, GetUpdates):
            return await make_request(bot, method)
        try:
            return await make_request(bot, method)
        except TelegramRetryAfter as exc:
            wait = min(max(1.0, float(exc.retry_after) + 0.5), _MAX_GET_UPDATES_RETRY_AFTER_SEC)
            log.warning(
                "Telegram flood limit on GetUpdates: sleeping %.1fs before retry",
                wait,
            )
            await asyncio.sleep(wait)
            return await make_request(bot, method)
_KNOWN_HOOK_EVENTS = frozenset(
    {"SessionStart", "PreInvocation", "PostInvocation", "PreToolUse", "PostToolUse", "Stop"}
)
_TOPIC_SYNC_HOOK_EVENTS = frozenset(
    {"SessionStart", "PreInvocation", "PostInvocation", "Stop", "PostToolUse"}
)


def _safe_log_str(value: Any, max_len: int = 200) -> str:
    s = str(value if value is not None else "")
    s = _LOG_ANSI_RE.sub("", s)
    s = s.replace("\r", "\\r").replace("\n", "\\n")
    s = _LOG_CTRL_ALL_RE.sub(lambda m: f"\\x{ord(m.group(0)):02x}", s)
    if max_len > 0 and len(s) > max_len:
        return s[:max_len] + "…"
    return s


def _is_safe_conv_id(conv_id: str | None) -> bool:
    return bool(conv_id) and bool(_SAFE_CONV_ID_RE.fullmatch(conv_id))


def _safe_brain_subdir(brain_dir: Path, conv_id: str) -> Path | None:
    if not _is_safe_conv_id(conv_id):
        return None
    try:
        root = brain_dir.resolve()
        candidate = (root / conv_id).resolve()
        candidate.relative_to(root)
    except Exception:
        return None
    return candidate if candidate != root else None


def _escape_log_ctrl(text: str, *, preserve_newlines: bool = False) -> str:
    out = _LOG_ANSI_RE.sub("", text)
    out = out.replace("\r", "\\r")
    if not preserve_newlines:
        out = out.replace("\n", "\\n")
        return _LOG_CTRL_ALL_RE.sub(lambda m: f"\\x{ord(m.group(0)):02x}", out)
    return _LOG_CTRL_NO_NL_RE.sub(lambda m: f"\\x{ord(m.group(0)):02x}", out)


class _SecretScrubFilter(logging.Filter):
    """Ensure bot/hook/GitHub tokens, sensitive IDs, and control chars never pollute logs."""

    def __init__(
        self,
        secrets: tuple[str, ...] = (),
        sensitive_ids: tuple[int | str | None, ...] = (),
    ) -> None:
        super().__init__()
        self._secrets = tuple(s for s in secrets if s and len(s) >= 6)
        id_patterns: list[re.Pattern[str]] = []
        seen_ids: set[str] = set()
        for raw_id in sensitive_ids:
            if raw_id is None:
                continue
            sid = str(raw_id).strip()
            if len(sid) >= 5 and re.fullmatch(r"-?\d+", sid) and sid not in seen_ids:
                seen_ids.add(sid)
                id_patterns.append(re.compile(rf"(?<!\d){re.escape(sid)}(?!\d)"))
        self._id_patterns = tuple(id_patterns)

    def _scrub(self, text: str, *, preserve_newlines: bool = False) -> str:
        out = text
        for sec in self._secrets:
            if sec in out:
                out = out.replace(sec, "[REDACTED]")
        for pat in _SECRET_PATTERNS:
            out = pat.sub("[REDACTED]", out)
        for pat in self._id_patterns:
            out = pat.sub("[REDACTED]", out)
        return _escape_log_ctrl(out, preserve_newlines=preserve_newlines)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            scrubbed = self._scrub(rendered, preserve_newlines=False)
            if scrubbed != rendered:
                record.msg = scrubbed
                record.args = ()
            if record.exc_info:
                fmt = logging.Formatter()
                exc_text = fmt.formatException(record.exc_info)
                scrubbed_exc = self._scrub(exc_text, preserve_newlines=True)
                if scrubbed_exc != exc_text:
                    record.exc_info = None
                    record.exc_text = scrubbed_exc
        except Exception:
            pass
        return True


def _is_topic_gone_error(err: Exception) -> bool:
    s = str(err).lower()
    return (
        "message thread not found" in s
        or "topic_id_invalid" in s
        or "topic not found" in s
        or "thread not found" in s
    )


def _is_custom_emoji_error(err: Exception) -> bool:
    s = str(err).lower()
    return (
        "custom_emoji" in s
        or "custom emoji" in s
        or "document_invalid" in s
        or "icon_custom_emoji" in s
        or "sticker" in s
    )


def _window_key(w: IDEWindow) -> str:
    return window_key_for(w)


def _norm_wkey(wkey: str | None) -> str:
    s = str(wkey or "").strip()
    if not s or s.startswith("title:"):
        return s
    return s.rstrip("/") or "/"


def _window_topic_name(w: IDEWindow, style: WindowStyle | None = None) -> str:
    return format_window_topic_name(w.title, w.project_name, style)


def _topic_name_from_info(info: dict[str, Any], style: WindowStyle | None) -> str:
    return format_window_topic_name(
        str(info.get("title") or ""),
        info.get("project_name") or None,
        style,
    )


def _cap_formatted_chunks(
    chunks: list[tuple[str, str | None]],
) -> list[tuple[str, str | None]]:
    if len(chunks) <= _MAX_CHUNKS_PER_EVENT:
        return chunks
    orig_count = len(chunks)
    capped = list(chunks[:_MAX_CHUNKS_PER_EVENT])
    notice = mdv2_italic(
        f"… (обрезано: показано {_MAX_CHUNKS_PER_EVENT} из {orig_count} частей)"
    )
    last_text, last_mode = capped[-1]
    if last_mode == "MarkdownV2" and utf16_len(last_text) + utf16_len(notice) + 2 <= 4000:
        capped[-1] = (f"{last_text}\n\n{notice}", "MarkdownV2")
    else:
        capped[-1] = (notice, "MarkdownV2")
    return capped


def _format_assistant_chunks(text: str, header_prefix: str = "") -> list[tuple[str, str | None]]:
    """Format assistant reply in Telegram MarkdownV2; wrap > 50 lines in expandable blockquote."""
    raw = text.strip()
    if not raw:
        return []
    line_count = len(raw.splitlines())
    if line_count <= 50:
        hdr_mdv2 = f"{escape_mdv2(header_prefix.strip())}\n\n" if header_prefix.strip() else ""
        chunks = split_markdown_to_mdv2(raw, header_prefix_mdv2=hdr_mdv2)
        return _cap_formatted_chunks([(chunk, "MarkdownV2") for chunk in chunks])

    # Wrap long replies (> 50 lines) in collapsible MarkdownV2 expandable blockquotes
    parts = split_text(raw, limit=2600)
    safe_parts: list[str] = []
    for p in parts:
        cur = p
        while cur and utf16_len(mdv2_expandable_blockquote(cur)) > 3650:
            cut = cur.rfind("\n", 0, max(400, int(len(cur) * 0.7)))
            if cut <= 0:
                cut = max(400, int(len(cur) * 0.7))
            safe_parts.append(cur[:cut].rstrip())
            cur = cur[cut:].lstrip()
        if cur:
            safe_parts.append(cur)

    orig_total = len(safe_parts)
    truncated = orig_total > _MAX_CHUNKS_PER_EVENT
    if truncated:
        safe_parts = safe_parts[:_MAX_CHUNKS_PER_EVENT]
    total = len(safe_parts)
    out: list[tuple[str, str | None]] = []
    for i, part in enumerate(safe_parts, start=1):
        prefix_hdr = f"{escape_mdv2(header_prefix.strip())}\n" if (i == 1 and header_prefix.strip()) else ""
        if total == 1:
            label = f"📄 {mdv2_bold('Ответ')} {mdv2_italic(f'({line_count} стр.)')}"
        else:
            label = f"📄 {mdv2_bold(f'Ответ ({i}/{orig_total}, {line_count} стр.)')}"
        mdv2_text = f"{prefix_hdr}{label}\n{mdv2_expandable_blockquote(part)}"
        if truncated and i == total:
            notice = mdv2_italic(
                f"… (обрезано: показано {_MAX_CHUNKS_PER_EVENT} из {orig_total} частей)"
            )
            if utf16_len(mdv2_text) + utf16_len(notice) + 2 <= 4000:
                mdv2_text = f"{mdv2_text}\n{notice}"
        out.append((mdv2_text, "MarkdownV2"))
    return out


class BridgeApp:
    def __init__(self, cfg: Config | None = None) -> None:
        self.cfg = cfg if cfg is not None else load_config()
        scrub_filter = _SecretScrubFilter(
            (self.cfg.bot_token, self.cfg.hook_server_token),
            sensitive_ids=(*self.cfg.allowed_user_ids, self.cfg.forum_chat_id),
        )
        root_logger = logging.getLogger()
        root_logger.addFilter(scrub_filter)
        for handler in root_logger.handlers:
            handler.addFilter(scrub_filter)
        if not is_valid_bot_token(self.cfg.bot_token):
            managed = os.getenv("AG_TG_MANAGED_BY_EXTENSION", "").strip().lower() in {"1", "true", "yes"}
            if managed:
                print(
                    "\n[!] Error: TELEGRAM_BOT_TOKEN is missing or invalid.\n"
                    "    Open 'Antigravity Telegram Bridge: Open Settings' in Antigravity IDE\n"
                    "    and enter your @BotFather token.\n",
                    file=sys.stderr,
                )
            else:
                print(
                    "\n[!] Ошибка: не задан или некорректный TELEGRAM_BOT_TOKEN в файле .env.\n"
                    "    Получите токен у @BotFather в Telegram (формат: 123456789:ABCdef...)\n"
                    "    Скопируйте .env.example в .env и заполните TELEGRAM_BOT_TOKEN.\n",
                    file=sys.stderr,
                )
            sys.exit(1)

        self.state = BridgeState(
            self.cfg.state_file,
            default_auto_submit=self.cfg.auto_submit,
            default_mirror=self.cfg.mirror_enabled,
            default_show_progress=self.cfg.show_progress,
            default_send_temp_media=self.cfg.send_temp_media,
        )
        allowed_ids = set(self.cfg.allowed_user_ids)
        pruned_chat_ids = self.state.chat_ids & allowed_ids
        if pruned_chat_ids != self.state.chat_ids:
            self.state.chat_ids = pruned_chat_ids
            self.state.save()
        self._progress_messages: dict[tuple[int, str, str], int] = {}
        self._progress_last_edit: dict[tuple[int, str, str], float] = {}
        # Forum step-chain state
        self._step_card_msg: dict[str, int] = {}  # step_id -> message_id
        self._step_card_last_edit: dict[str, float] = {}
        self._chain_last_msg: dict[tuple[str, int | None], int] = {}  # (conv_id, thread_id) -> last msg id
        self._chain_msg_ids: dict[tuple[str, int | None], list[int]] = {}  # (conv_id, thread_id) -> step card msg ids
        self._turn_user_msg_id: dict[tuple[str, int | None], int] = {}  # (conv_id, thread_id) -> user prompt msg id
        self._topic_lock = asyncio.Lock()
        self._topic_sync_lock = asyncio.Lock()
        self._window_missing_ticks: dict[str, int] = {}
        self._chat_inactive_ticks: dict[str, int] = {}
        self._topic_icon_emoji_map: dict[str, str] = {}
        self._topic_icons_loaded: bool = False
        self._topic_icons_retry_after: float = 0.0
        self._forum_flood_until: float = 0.0
        self._forum_op_timestamps: deque[float] = deque()
        self._forum_last_step_card_at: float = 0.0
        self._deferred_topic_deletes: deque[int] = deque()
        self._last_topic_sync_at: float | None = None
        self._reopen_cooldown_until: dict[int, float] = {}
        self._topic_style_edit_skip: set[tuple[int, str, str]] = set()
        self._topic_sync_event = asyncio.Event()
        self._stop_bg = asyncio.Event()

        self.bot = Bot(token=self.cfg.bot_token)
        self.bot.session.middleware(_GetUpdatesRetryAfterMiddleware())
        self.dp = Dispatcher()
        self.ide = IDEController(self.cfg)
        self.watcher = TranscriptWatcher(self.cfg, self.state, self.on_watch_event)
        self.handlers = BotHandlers(
            self.bot,
            self.cfg,
            self.state,
            self.ide,
            self.watcher,
            on_sync_topics=self.sync_window_topics,
            on_trigger_poll=self.watcher.trigger_poll,
            on_new_chat=self.create_new_chat_for_target,
            on_open_chat_topic=self.ensure_chat_topic_for_conv,
        )
        self.dp.include_router(self.handlers.router)
        self.hook_server = (
            HookServer(self.cfg, self.on_hook_event) if self.cfg.hook_server_enabled else None
        )
        self.realtime_sync = (
            RealtimeSync(
                self.cfg,
                on_transcript_event=self._on_realtime_transcript,
                on_chat_event=self._on_realtime_chat,
                on_window_event=self._on_realtime_window,
                debounce_ms=self.cfg.realtime_debounce_ms,
            )
            if self.cfg.realtime_sync_enabled
            else None
        )

    def trigger_topic_sync(self, reason: str = "") -> None:
        if not self.cfg.forum_chat_id:
            return
        if reason:
            log.debug("Triggering topic sync (%s)", _safe_log_str(reason, max_len=128))
        try:
            self._topic_sync_event.set()
        except Exception:
            pass

    def _on_realtime_transcript(self, reason: str) -> None:
        self.watcher.trigger_poll(reason)

    def _on_realtime_chat(self, reason: str) -> None:
        self.watcher.trigger_poll(reason)
        self.trigger_topic_sync(reason)

    def _on_realtime_window(self, reason: str) -> None:
        self.trigger_topic_sync(reason)

    def _in_forum_flood_cooldown(self) -> bool:
        return time.monotonic() < self._forum_flood_until

    def _forum_rate_queue(self) -> deque[float]:
        dq = getattr(self, "_forum_op_timestamps", None)
        if dq is None:
            dq = deque()
            self._forum_op_timestamps = dq
        return dq

    def _prune_forum_rate_queue(self, now: float) -> deque[float]:
        dq = self._forum_rate_queue()
        cutoff = now - _FORUM_RATE_WINDOW_SEC
        while dq and dq[0] <= cutoff:
            dq.popleft()
        return dq

    @staticmethod
    def _forum_limit_for_priority(priority: str) -> int:
        return _FORUM_RATE_LOW_MAX_OPS if priority == "low" else _FORUM_RATE_MAX_OPS

    def _forum_has_budget(self, priority: str = "high") -> bool:
        if not self.cfg.forum_chat_id or self._in_forum_flood_cooldown():
            return False
        dq = self._prune_forum_rate_queue(time.monotonic())
        return len(dq) < self._forum_limit_for_priority(priority)

    def _try_acquire_forum_slot(self, priority: str = "high") -> bool:
        if not self.cfg.forum_chat_id or self._in_forum_flood_cooldown():
            return False
        now = time.monotonic()
        dq = self._prune_forum_rate_queue(now)
        if len(dq) >= self._forum_limit_for_priority(priority):
            return False
        dq.append(now)
        return True

    async def _wait_for_forum_slot(self, priority: str = "high", max_wait: float = 60.0) -> bool:
        if not self.cfg.forum_chat_id:
            return True
        deadline = time.monotonic() + max(0.0, max_wait)
        limit = self._forum_limit_for_priority(priority)
        while True:
            if self._in_forum_flood_cooldown():
                return False
            stop_bg = getattr(self, "_stop_bg", None)
            if stop_bg is not None and stop_bg.is_set():
                return False
            now = time.monotonic()
            dq = self._prune_forum_rate_queue(now)
            if len(dq) < limit:
                dq.append(now)
                return True
            if now >= deadline:
                return False
            wait = max(0.05, (dq[0] + _FORUM_RATE_WINDOW_SEC) - now)
            remaining = deadline - now
            sleep_for = min(wait, remaining)
            if stop_bg is not None:
                try:
                    await asyncio.wait_for(stop_bg.wait(), timeout=sleep_for)
                    return False
                except asyncio.TimeoutError:
                    pass
            else:
                await asyncio.sleep(sleep_for)

    def _allow_step_card_now(self) -> bool:
        if not self._forum_has_budget("low"):
            return False
        last_at = float(getattr(self, "_forum_last_step_card_at", 0.0))
        return (time.monotonic() - last_at) >= _FORUM_STEP_CARD_MIN_INTERVAL_SEC

    def _enqueue_deferred_topic_delete(self, tid: int, max_size: int = 200) -> None:
        dq = getattr(self, "_deferred_topic_deletes", None)
        if dq is None:
            dq = deque()
            self._deferred_topic_deletes = dq
        if tid in dq:
            return
        while len(dq) >= max_size:
            dq.popleft()
        dq.append(tid)

    async def _drain_deferred_topic_deletes(self) -> None:
        if not self.cfg.forum_chat_id:
            return
        dq = getattr(self, "_deferred_topic_deletes", None)
        if not dq:
            return
        remaining: deque[int] = deque()
        while dq:
            tid = dq.popleft()
            if self._in_forum_flood_cooldown() or not self._try_acquire_forum_slot("high"):
                remaining.append(tid)
                remaining.extend(dq)
                break
            try:
                await self.bot.delete_forum_topic(
                    chat_id=self.cfg.forum_chat_id,
                    message_thread_id=tid,
                )
                log.info("Deleted deferred forum topic thread_id=%s", tid)
            except TelegramRetryAfter as exc:
                self._record_forum_flood(exc, f"delete_deferred_topic {tid}")
                remaining.append(tid)
                remaining.extend(dq)
                break
            except TelegramBadRequest as exc:
                if not _is_topic_gone_error(exc):
                    log.warning("Failed deleting deferred topic %s: %s", tid, exc)
            except Exception:
                log.exception("Failed deleting deferred topic %s", tid)
        self._deferred_topic_deletes = remaining

    def _record_forum_flood(self, exc: TelegramRetryAfter, context: str = "") -> float:
        wait = max(1.0, float(exc.retry_after) + 0.5)
        self._forum_flood_until = max(self._forum_flood_until, time.monotonic() + wait)
        log.warning(
            "Telegram forum flood limit%s: cooling down for %.1fs",
            f" ({context})" if context else "",
            wait,
        )
        return wait

    async def _save_state_async(self) -> None:
        await asyncio.to_thread(self.state.save)

    async def _list_windows_checked(self) -> tuple[list[IDEWindow], bool]:
        fn = getattr(self.ide, "list_windows_checked", None)
        if callable(fn):
            return await fn()
        wins = await self.ide.list_windows()
        return wins, bool(getattr(self.ide, "last_list_ok", False))

    @staticmethod
    def _prune_bounded_dict(d: dict[Any, Any], max_size: int = 500) -> None:
        while len(d) > max_size:
            oldest = next(iter(d))
            d.pop(oldest, None)

    def _add_topic_style_skip(self, key: tuple[int, str, str], max_size: int = 2000) -> None:
        skip_set = getattr(self, "_topic_style_edit_skip", None)
        if skip_set is None:
            return
        if len(skip_set) >= max_size:
            target = max_size - max(1, max_size // 4)
            while len(skip_set) >= target:
                skip_set.pop()
        skip_set.add(key)

    def _set_reopen_cooldown(self, tid: int, until: float, max_size: int = 500) -> None:
        cooldowns = getattr(self, "_reopen_cooldown_until", None)
        if cooldowns is None:
            return
        now = time.monotonic()
        if len(cooldowns) >= max_size:
            for k in [k for k, ts in cooldowns.items() if ts <= now]:
                cooldowns.pop(k, None)
            self._prune_bounded_dict(cooldowns, max_size - 1)
        cooldowns[tid] = until

    def _cleanup_conv_runtime_state(self, conv_id: str, tid_int: int | None = None) -> None:
        inactive = getattr(self, "_chat_inactive_ticks", None)
        if inactive is not None:
            inactive.pop(conv_id, None)
        if tid_int is not None:
            cooldowns = getattr(self, "_reopen_cooldown_until", None)
            if cooldowns is not None:
                cooldowns.pop(tid_int, None)
            skip_set = getattr(self, "_topic_style_edit_skip", None)
            if skip_set is not None:
                self._topic_style_edit_skip = {k for k in skip_set if k[0] != tid_int}
        step_msg = getattr(self, "_step_card_msg", None)
        step_ts = getattr(self, "_step_card_last_edit", None)
        if step_msg is not None:
            for k in [k for k in step_msg if k.startswith(f"{conv_id}:")]:
                step_msg.pop(k, None)
                if step_ts is not None:
                    step_ts.pop(k, None)
        for attr in ("_chain_last_msg", "_chain_msg_ids", "_turn_user_msg_id"):
            mapping = getattr(self, attr, None)
            if mapping is not None:
                for k in [k for k in mapping if k[0] == conv_id]:
                    mapping.pop(k, None)
        prog_msg = getattr(self, "_progress_messages", None)
        prog_ts = getattr(self, "_progress_last_edit", None)
        if prog_msg is not None:
            for k in [k for k in prog_msg if k[1] == conv_id]:
                prog_msg.pop(k, None)
                if prog_ts is not None:
                    prog_ts.pop(k, None)
        ck_suffix = f":{conv_id}"
        for k in [k for k in self.state.checklist_messages if k.endswith(ck_suffix)]:
            self.state.checklist_messages.pop(k, None)

    def _target_chat_ids(self) -> list[int]:
        allowed = set(self.cfg.allowed_user_ids)
        if not allowed:
            return []
        ids = set(self.state.chat_ids) & allowed
        if self.cfg.forum_chat_id:
            ids.discard(self.cfg.forum_chat_id)
        if not ids:
            ids.update(allowed)
            if self.cfg.forum_chat_id:
                ids.discard(self.cfg.forum_chat_id)
        return sorted(ids)

    async def _send_msg_safe(
        self,
        chat_id: int,
        text: str,
        parse_mode: str | None = None,
        reply_markup: Any = None,
        message_thread_id: int | None = None,
        reply_to_message_id: int | None = None,
        priority: str = "high",
    ):
        is_forum_chat = bool(self.cfg.forum_chat_id and chat_id == self.cfg.forum_chat_id)
        if is_forum_chat:
            if self._in_forum_flood_cooldown():
                log.debug("Skipping forum message send to chat_id=%s during flood cooldown", chat_id)
                return None
            if priority == "low":
                if not self._try_acquire_forum_slot("low"):
                    log.debug("Deferring low-priority forum send to chat_id=%s (rate limit)", chat_id)
                    return None
            elif not await self._wait_for_forum_slot(priority):
                log.debug("Skipping forum message send to chat_id=%s (cooldown/rate limit)", chat_id)
                return None

        kwargs: dict[str, Any] = {}
        if parse_mode:
            kwargs["parse_mode"] = parse_mode
        if reply_markup is not None:
            kwargs["reply_markup"] = reply_markup
        if message_thread_id is not None and not reply_to_message_id:
            kwargs["message_thread_id"] = message_thread_id
        if reply_to_message_id is not None:
            kwargs["reply_to_message_id"] = reply_to_message_id

        for attempt in range(3):
            try:
                return await self.bot.send_message(chat_id, text, **kwargs)
            except TelegramRetryAfter as exc:
                if is_forum_chat:
                    self._record_forum_flood(exc, "send_message")
                    return None
                wait = float(exc.retry_after) + 0.5
                log.warning("Telegram flood limit (send, attempt %d/3): sleeping %.1fs", attempt + 1, min(wait, 60.0))
                if attempt == 2:
                    break
                await asyncio.sleep(min(wait, 60.0))
            except TelegramBadRequest as exc:
                err_l = str(exc).lower()
                if _is_topic_gone_error(exc) and "message_thread_id" in kwargs:
                    raise
                if "can't parse entities" in err_l and kwargs.get("parse_mode"):
                    log.warning("MarkdownV2 parse failed on send (%s); retrying plain text", exc)
                    kwargs.pop("parse_mode", None)
                    text = mdv2_to_plain_fallback(text)
                    continue
                if ("to be replied not found" in err_l or "replied message not found" in err_l) and "reply_to_message_id" in kwargs:
                    kwargs.pop("reply_to_message_id", None)
                    if message_thread_id is not None:
                        kwargs["message_thread_id"] = message_thread_id
                    continue
                raise
        log.warning("Failed sending message to chat_id=%s after retries (flood limit)", chat_id)
        return None

    async def _edit_msg_result(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        parse_mode: str | None = "MarkdownV2",
        priority: str = "low",
    ) -> str:
        """Edit a message, returning 'ok', 'missing', or 'deferred' (flood/rate limit)."""
        is_forum_chat = bool(self.cfg.forum_chat_id and chat_id == self.cfg.forum_chat_id)
        if is_forum_chat:
            if self._in_forum_flood_cooldown():
                log.debug("Skipping forum edit %s during flood cooldown", message_id)
                return "deferred"
            if not self._try_acquire_forum_slot(priority):
                log.debug("Deferring forum edit %s (rate limit, priority=%s)", message_id, priority)
                return "deferred"

        for _ in range(2):
            try:
                await self.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=text,
                    parse_mode=parse_mode,
                )
                return "ok"
            except TelegramRetryAfter as exc:
                if is_forum_chat:
                    self._record_forum_flood(exc, "edit_message_text")
                    return "deferred"
                wait = float(exc.retry_after) + 0.5
                log.warning("Telegram flood limit (edit): sleeping %.1fs", min(wait, 60.0))
                await asyncio.sleep(min(wait, 60.0))
            except TelegramBadRequest as exc:
                err_l = str(exc).lower()
                if "not modified" in err_l:
                    return "ok"
                if "can't parse entities" in err_l and parse_mode:
                    log.warning("MarkdownV2 parse failed on edit %s (%s); retrying plain text", message_id, exc)
                    parse_mode = None
                    text = mdv2_to_plain_fallback(text)
                    continue
                if "message to edit not found" in err_l or "message can't be edited" in err_l:
                    return "missing"
                log.warning("Failed editing message %s: %s", message_id, exc)
                return "ok"
            except Exception:
                log.exception("Unexpected error editing message %s", message_id)
                return "ok"
        return "deferred"

    async def _edit_msg_safe(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        parse_mode: str | None = "MarkdownV2",
        priority: str = "low",
    ) -> bool:
        return (
            await self._edit_msg_result(
                chat_id,
                message_id,
                text,
                parse_mode=parse_mode,
                priority=priority,
            )
            != "missing"
        )

    async def _delete_chain_messages_safe(self, chat_id: int, msg_ids: list[int]) -> None:
        is_forum_chat = bool(self.cfg.forum_chat_id and chat_id == self.cfg.forum_chat_id)
        for i in range(0, len(msg_ids), 100):
            batch = msg_ids[i : i + 100]
            if is_forum_chat:
                if self._in_forum_flood_cooldown():
                    log.debug("Skipping step-card batch delete during flood cooldown")
                    return
                if not self._try_acquire_forum_slot("high"):
                    log.debug("Skipping step-card batch delete (forum rate limit)")
                    return
            try:
                await self.bot.delete_messages(chat_id, batch)
                continue
            except TelegramRetryAfter as exc:
                if is_forum_chat:
                    self._record_forum_flood(exc, "delete_messages")
                else:
                    log.warning("Telegram flood limit (delete_messages): retry in %.1fs", float(exc.retry_after))
                return
            except TelegramBadRequest as exc:
                log.debug("Bulk delete_messages failed (%s); falling back to bounded single deletes", exc)
            except Exception:
                log.debug("Bulk delete_messages failed; skipping fallback to avoid flood", exc_info=True)
                return

            for mid in batch[:_MAX_CHAIN_DELETE_FALLBACK]:
                if is_forum_chat and (
                    self._in_forum_flood_cooldown() or not self._try_acquire_forum_slot("low")
                ):
                    return
                try:
                    await self.bot.delete_message(chat_id, mid)
                except TelegramRetryAfter as exc:
                    if is_forum_chat:
                        self._record_forum_flood(exc, "delete_message")
                    return
                except Exception:
                    pass

    async def _pin_msg_safe(self, chat_id: int, message_id: int) -> bool:
        is_forum_chat = bool(self.cfg.forum_chat_id and chat_id == self.cfg.forum_chat_id)
        if is_forum_chat and (
            self._in_forum_flood_cooldown() or not self._try_acquire_forum_slot("low")
        ):
            return False
        for _ in range(2):
            try:
                await self.bot.pin_chat_message(
                    chat_id=chat_id,
                    message_id=message_id,
                    disable_notification=True,
                )
                return True
            except TelegramRetryAfter as exc:
                wait = float(exc.retry_after) + 0.5
                if is_forum_chat:
                    self._record_forum_flood(exc, "pin_chat_message")
                    return False
                log.warning("Telegram flood limit (pin): sleeping %.1fs", min(wait, 60.0))
                await asyncio.sleep(min(wait, 60.0))
            except TelegramBadRequest as exc:
                err_l = str(exc).lower()
                if "already pinned" in err_l or "not modified" in err_l:
                    return True
                log.warning("Failed pinning message %s in %s: %s", message_id, chat_id, exc)
                return False
            except Exception:
                log.exception("Unexpected error pinning message %s in %s", message_id, chat_id)
                return False
        return False

    async def _unpin_msg_safe(self, chat_id: int, message_id: int) -> None:
        is_forum_chat = bool(self.cfg.forum_chat_id and chat_id == self.cfg.forum_chat_id)
        if is_forum_chat and (
            self._in_forum_flood_cooldown() or not self._try_acquire_forum_slot("low")
        ):
            return
        for _ in range(2):
            try:
                await self.bot.unpin_chat_message(chat_id=chat_id, message_id=message_id)
                return
            except TelegramRetryAfter as exc:
                wait = float(exc.retry_after) + 0.5
                if is_forum_chat:
                    self._record_forum_flood(exc, "unpin_chat_message")
                    return
                log.warning("Telegram flood limit (unpin): sleeping %.1fs", min(wait, 60.0))
                await asyncio.sleep(min(wait, 60.0))
            except TelegramBadRequest as exc:
                log.debug("Could not unpin message %s in %s: %s", message_id, chat_id, exc)
                return
            except Exception:
                log.warning("Unexpected error unpinning message %s in %s", message_id, chat_id)
                return

    @staticmethod
    def _should_replace_checklist(
        prev: dict[str, Any],
        thread_id: int | None,
        new_steps: list[dict[str, str]],
    ) -> bool:
        prev_tid = prev.get("thread_id")
        if prev_tid != thread_id:
            return True
        if prev.get("turn_closed"):
            if prev.get("all_terminal"):
                return True
            prev_titles = {
                str(s.get("title") or "").strip().lower()
                for s in (prev.get("steps") or [])
                if isinstance(s, dict) and str(s.get("title") or "").strip()
            }
            new_titles = {
                str(s.get("title") or "").strip().lower()
                for s in new_steps
                if str(s.get("title") or "").strip()
            }
            has_progress = any(
                s.get("status") in {"done", "skipped", "failed"} for s in new_steps
            )
            if prev_titles and new_titles and not (prev_titles & new_titles) and not has_progress:
                return True
        return False

    async def _upsert_checklist_message(
        self,
        chat_id: int,
        conv_id: str,
        thread_id: int | None,
        text: str,
        steps: list[dict[str, str]],
        is_final: bool,
        *,
        is_forum: bool,
    ) -> None:
        ckey = f"{chat_id}:{conv_id}"
        prev = self.state.checklist_messages.get(ckey)
        replace = bool(prev and self._should_replace_checklist(prev, thread_id, steps))

        if prev and not replace and prev.get("message_id"):
            old_mid = int(prev["message_id"])
            if prev.get("last_text") == text:
                dirty = False
                if prev.get("steps") != steps:
                    prev["steps"] = steps
                    dirty = True
                if bool(prev.get("all_terminal")) != bool(is_final):
                    prev["all_terminal"] = bool(is_final)
                    dirty = True
                if prev.get("turn_closed"):
                    prev["turn_closed"] = False
                    dirty = True
                if not prev.get("pinned"):
                    prev["pinned"] = await self._pin_msg_safe(chat_id, old_mid)
                    dirty = True
                if dirty:
                    prev["updated_at"] = time.time()
                    await self._save_state_async()
                return

            status = await self._edit_msg_result(
                chat_id,
                old_mid,
                text,
                parse_mode="MarkdownV2",
                priority="high" if is_final else "low",
            )
            if status == "deferred":
                return
            if status == "ok":
                prev["steps"] = steps
                prev["all_terminal"] = bool(is_final)
                prev["turn_closed"] = False
                prev["last_text"] = text
                prev["updated_at"] = time.time()
                if not prev.get("pinned"):
                    prev["pinned"] = await self._pin_msg_safe(chat_id, old_mid)
                await self._save_state_async()
                return

        if replace and prev and prev.get("pinned") and prev.get("message_id") and prev.get("thread_id") == thread_id:
            await self._unpin_msg_safe(chat_id, int(prev["message_id"]))

        if is_forum:
            sent = await self._send_to_forum(
                conv_id,
                text,
                parse_mode="MarkdownV2",
                use_chain_reply=False,
                update_chain=False,
            )
            actual_tid = (
                getattr(sent, "message_thread_id", thread_id) if sent else thread_id
            )
        else:
            sent = await self._send_msg_safe(chat_id, text, parse_mode="MarkdownV2")
            actual_tid = None
            if sent:
                self.handlers.track_sent(chat_id, sent.message_id, save=False)

        if not sent:
            return
        pinned = await self._pin_msg_safe(chat_id, sent.message_id)
        self.state.checklist_messages[ckey] = {
            "chat_id": int(chat_id),
            "thread_id": int(actual_tid) if actual_tid is not None else None,
            "message_id": int(sent.message_id),
            "pinned": bool(pinned),
            "steps": steps,
            "all_terminal": bool(is_final),
            "turn_closed": False,
            "last_text": text,
            "updated_at": time.time(),
        }
        await self._save_state_async()

    async def _ensure_topic_icons_loaded(self) -> None:
        if self._topic_icons_loaded or not self.cfg.forum_chat_id:
            return
        now = time.monotonic()
        if now < self._topic_icons_retry_after or self._in_forum_flood_cooldown():
            return
        try:
            stickers = await self.bot.get_forum_topic_icon_stickers()
            self._topic_icon_emoji_map = resolve_custom_emoji_ids(stickers)
            self._topic_icons_loaded = True
            self._topic_icons_retry_after = 0.0
            log.info("Loaded %d forum topic icon stickers", len(self._topic_icon_emoji_map))
        except TelegramRetryAfter as exc:
            wait = self._record_forum_flood(exc, "get_forum_topic_icon_stickers")
            self._topic_icons_retry_after = now + wait
        except Exception as exc:
            self._topic_icons_retry_after = now + 60.0
            log.warning("Could not load forum topic icon stickers (%s); will retry in 60s", exc)

    def _custom_emoji_id_for_style(self, style: WindowStyle | None) -> str:
        if style is None:
            return ""
        return get_icon_custom_emoji_id(style, self._topic_icon_emoji_map)

    async def _create_forum_topic_styled(
        self,
        name: str,
        style: WindowStyle | None,
        *,
        priority: str = "high",
    ) -> tuple[Any, str]:
        assert self.cfg.forum_chat_id is not None
        await self._ensure_topic_icons_loaded()
        kwargs: dict[str, Any] = {
            "chat_id": self.cfg.forum_chat_id,
            "name": name,
        }
        applied_emoji_id = ""
        if style is not None:
            kwargs["icon_color"] = style.icon_color
            emoji_id = self._custom_emoji_id_for_style(style)
            if emoji_id:
                kwargs["icon_custom_emoji_id"] = emoji_id
                applied_emoji_id = emoji_id

        if self._in_forum_flood_cooldown():
            raise _ForumRateLimitedError("Telegram forum flood cooldown active")
        if not self._try_acquire_forum_slot(priority):
            raise _ForumRateLimitedError(
                f"Telegram forum rate limit reached (priority={priority})"
            )
        for attempt in range(3):
            try:
                topic = await self.bot.create_forum_topic(**kwargs)
                return topic, applied_emoji_id
            except TelegramRetryAfter as exc:
                self._record_forum_flood(exc, "create_forum_topic")
                raise
            except TelegramBadRequest as exc:
                if "icon_custom_emoji_id" in kwargs and _is_custom_emoji_error(exc):
                    log.warning("Custom topic emoji rejected (%s); retrying with icon_color only", exc)
                    kwargs.pop("icon_custom_emoji_id", None)
                    applied_emoji_id = ""
                    continue
                raise
        raise RuntimeError("Failed creating forum topic after retries")

    async def _sync_topic_style(
        self,
        wkey: str,
        info: dict[str, Any],
        desired_name: str,
        style: WindowStyle | None,
    ) -> bool:
        """Apply persistent style metadata and edit an existing forum topic if name/icon differs."""
        if not self.cfg.forum_chat_id:
            return False
        dirty = False
        if style is not None:
            if info.get("style_id") != style.style_id:
                info["style_id"] = style.style_id
                dirty = True
            if info.get("icon_color") != style.icon_color:
                info["icon_color"] = style.icon_color
                dirty = True
            if info.get("color_emoji") != style.color_emoji:
                info["color_emoji"] = style.color_emoji
                dirty = True
            if info.get("icon_emoji") != style.icon_emoji:
                info["icon_emoji"] = style.icon_emoji
                dirty = True

        tid = info.get("thread_id")
        if not tid:
            return dirty
        tid_int = int(tid)
        desired_emoji_id = self._custom_emoji_id_for_style(style)
        need_name = info.get("topic_name") != desired_name
        need_icon = bool(style is not None) and (info.get("icon_custom_emoji_id") or "") != desired_emoji_id
        if not need_name and not need_icon:
            return dirty

        skip_key = (tid_int, desired_name, desired_emoji_id)
        if skip_key in self._topic_style_edit_skip:
            return dirty

        # If we already attempted and fell back to no custom emoji for this style/name, don't retry emoji
        emoji_fallback_key = (tid_int, desired_name, "")
        use_emoji = bool(desired_emoji_id) and need_icon
        if use_emoji and info.get("icon_custom_emoji_id") == "" and info.get("icon_emoji_failed"):
            use_emoji = False
            if not need_name:
                return dirty

        kwargs: dict[str, Any] = {
            "chat_id": self.cfg.forum_chat_id,
            "message_thread_id": tid_int,
        }
        if need_name:
            kwargs["name"] = desired_name
        if use_emoji:
            kwargs["icon_custom_emoji_id"] = desired_emoji_id

        if self._in_forum_flood_cooldown() or not self._try_acquire_forum_slot("low"):
            return dirty
        for _ in range(2):
            try:
                await self.bot.edit_forum_topic(**kwargs)
                if need_name:
                    info["topic_name"] = desired_name
                if use_emoji:
                    info["icon_custom_emoji_id"] = desired_emoji_id
                    info.pop("icon_emoji_failed", None)
                elif not desired_emoji_id:
                    info["icon_custom_emoji_id"] = ""
                log.info(
                    "Styled forum topic '%s' (thread_id=%s, style=%s)",
                    _safe_log_str(desired_name),
                    tid_int,
                    style.style_id if style else "default",
                )
                return True
            except TelegramRetryAfter as exc:
                self._record_forum_flood(exc, "edit_forum_topic")
                return dirty
            except TelegramBadRequest as exc:
                err_l = str(exc).lower()
                if "not modified" in err_l:
                    if need_name:
                        info["topic_name"] = desired_name
                    if use_emoji:
                        info["icon_custom_emoji_id"] = desired_emoji_id
                    return True
                if "icon_custom_emoji_id" in kwargs and _is_custom_emoji_error(exc):
                    log.warning(
                        "Failed setting custom emoji for topic %s (%s); updating name only",
                        tid_int,
                        exc,
                    )
                    kwargs.pop("icon_custom_emoji_id", None)
                    use_emoji = False
                    info["icon_custom_emoji_id"] = ""
                    info["icon_emoji_failed"] = True
                    dirty = True
                    if "name" not in kwargs:
                        self._add_topic_style_skip(skip_key)
                        return dirty
                    continue
                if _is_topic_gone_error(exc):
                    self._add_topic_style_skip(skip_key)
                    return dirty
                log.warning("Could not restyle topic %s for %s: %s", tid_int, _safe_log_str(wkey), exc)
                self._add_topic_style_skip(skip_key)
                if emoji_fallback_key != skip_key and not use_emoji:
                    self._add_topic_style_skip(emoji_fallback_key)
                return dirty
            except Exception:
                log.exception("Unexpected error restyling topic %s for %s", tid_int, _safe_log_str(wkey))
                self._add_topic_style_skip(skip_key)
                return dirty
        return dirty

    async def _create_window_topic(
        self,
        w: IDEWindow,
        active_keys: list[str] | None = None,
    ) -> dict[str, Any] | None:
        if not self.cfg.forum_chat_id:
            return None
        wkey = _window_key(w)
        scope_keys = active_keys if active_keys is not None else list(self.state.window_topics.keys())
        style, _ = self.state.ensure_window_style(wkey, active_keys=scope_keys)
        name = _window_topic_name(w, style)
        try:
            topic, applied_emoji_id = await self._create_forum_topic_styled(name, style)
        except _ForumRateLimitedError as exc:
            log.info(
                "Deferred forum topic creation for window %s (%s)",
                _safe_log_str(w.title),
                exc,
            )
            return None
        except Exception:
            log.exception("Failed creating forum topic for window %s", _safe_log_str(w.title))
            return None

        info = {
            "thread_id": int(topic.message_thread_id),
            "title": w.title,
            "project_name": w.project_name,
            "project_path": w.project_path,
            "has_folder": bool(w.project_path),
            "closed": False,
            "topic_name": name,
            "style_id": style.style_id,
            "icon_color": style.icon_color,
            "color_emoji": style.color_emoji,
            "icon_emoji": style.icon_emoji,
            "icon_custom_emoji_id": applied_emoji_id,
        }
        self.state.window_topics[wkey] = info
        await self._save_state_async()

        base_label = w.project_name or w.title or "Antigravity IDE"
        intro_lines = [mdv2_bold(format_window_badge(style, base_label))]
        if w.project_path:
            intro_lines.append(mdv2_code(w.project_path))
        elif w.title:
            intro_lines.append(mdv2_italic(w.title))
        intro_lines.append(mdv2_italic(f"Цвет окна: {style.name} · пишите сюда для отправки в это окно IDE."))
        try:
            await self._send_msg_safe(
                self.cfg.forum_chat_id,
                "\n".join(intro_lines),
                parse_mode="MarkdownV2",
                message_thread_id=info["thread_id"],
                priority="low",
            )
        except Exception:
            pass
        log.info(
            "Created forum topic '%s' (thread_id=%s, style=%s) for %s",
            _safe_log_str(name),
            info["thread_id"],
            style.style_id,
            _safe_log_str(wkey),
        )
        return info

    async def sync_window_topics(self, force_close: bool = False) -> int:
        """Keep forum window topics in sync with open IDE windows.

        - Open window with no topic -> create topic.
        - Open window whose project folder had a closed topic -> reopen that topic.
        - Closed window with an open folder -> close topic (preserve history for reopen).
        - Closed window with NO open folder -> delete topic.
        - Every window topic gets a persistent per-window color and custom icon.
        """
        if not self.cfg.forum_chat_id:
            return 0
        async with self._topic_sync_lock:
            windows, list_ok = await self._list_windows_checked()
            async with self._topic_lock:
                await self._ensure_topic_icons_loaded()
                dirty = False
                open_keys: set[str] = set()
                all_scope_keys = list({_window_key(w) for w in windows} | set(self.state.window_topics.keys()))

                for w in windows:
                    wkey = _window_key(w)
                    open_keys.add(wkey)
                    self._window_missing_ticks.pop(wkey, None)

                    existing = self.state.window_topics.get(wkey)
                    if not existing or not existing.get("thread_id"):
                        if not self._in_forum_flood_cooldown():
                            await self._create_window_topic(w, active_keys=all_scope_keys)
                        continue

                    style, st_changed = self.state.ensure_window_style(wkey, active_keys=all_scope_keys)
                    if st_changed:
                        dirty = True

                    if existing.get("closed"):
                        tid = int(existing["thread_id"])
                        if (
                            self._in_forum_flood_cooldown()
                            or time.monotonic() < self._reopen_cooldown_until.get(tid, 0.0)
                            or not self._try_acquire_forum_slot("high")
                        ):
                            continue
                        reopened = False
                        try:
                            await self.bot.reopen_forum_topic(
                                chat_id=self.cfg.forum_chat_id,
                                message_thread_id=tid,
                            )
                            reopened = True
                        except TelegramRetryAfter as exc:
                            wait = self._record_forum_flood(exc, f"reopen_window_topic {tid}")
                            self._set_reopen_cooldown(tid, time.monotonic() + wait)
                        except TelegramBadRequest as exc:
                            err_l = str(exc).lower()
                            if "not modified" in err_l:
                                reopened = True
                            elif _is_topic_gone_error(exc):
                                log.info("Closed topic thread_id=%s was deleted; recreating for %s", tid, _safe_log_str(wkey))
                                self._reopen_cooldown_until.pop(tid, None)
                                self._topic_style_edit_skip = {
                                    k for k in self._topic_style_edit_skip if k[0] != tid
                                }
                                await self._create_window_topic(w, active_keys=all_scope_keys)
                                continue
                            else:
                                self._set_reopen_cooldown(tid, time.monotonic() + 30.0)
                                log.warning("Failed reopening topic %s for %s: %s", tid, _safe_log_str(wkey), exc)
                        except Exception:
                            self._set_reopen_cooldown(tid, time.monotonic() + 30.0)
                            log.exception("Failed reopening topic %s for %s", tid, _safe_log_str(wkey))

                        if reopened:
                            self._reopen_cooldown_until.pop(tid, None)
                            self._topic_style_edit_skip = {
                                k for k in self._topic_style_edit_skip if k[0] != tid
                            }
                            existing["closed"] = False
                            existing["title"] = w.title
                            existing["project_name"] = w.project_name
                            existing["project_path"] = w.project_path
                            existing["has_folder"] = bool(w.project_path)
                            dirty = True
                            if await self._sync_topic_style(wkey, existing, _window_topic_name(w, style), style):
                                dirty = True
                            try:
                                await self._send_msg_safe(
                                    self.cfg.forum_chat_id,
                                    f"{style.color_emoji} ♻️ Окно проекта снова открыто — топик возобновлён.",
                                    message_thread_id=tid,
                                    priority="low",
                                )
                            except Exception:
                                pass
                            log.info("Reopened forum topic '%s' (thread_id=%s)", existing.get("topic_name"), tid)
                    else:
                        if existing.get("title") != w.title:
                            existing["title"] = w.title
                            dirty = True
                        if existing.get("project_name") != w.project_name:
                            existing["project_name"] = w.project_name
                            dirty = True
                        if existing.get("project_path") != w.project_path:
                            existing["project_path"] = w.project_path
                            dirty = True
                        has_f = bool(w.project_path)
                        if existing.get("has_folder") != has_f:
                            existing["has_folder"] = has_f
                            dirty = True
                        if await self._sync_topic_style(wkey, existing, _window_topic_name(w, style), style):
                            dirty = True

                # Reconcile closed / deleted windows only if list_windows succeeded cleanly
                if list_ok:
                    deleted_window_keys: set[str] = set()
                    closed_window_keys: set[str] = set()
                    for wkey in list(self.state.window_topics.keys()):
                        if wkey in open_keys:
                            continue
                        info = self.state.window_topics[wkey]
                        tid = info.get("thread_id")
                        if not tid:
                            self.state.window_topics.pop(wkey, None)
                            dirty = True
                            continue

                        ticks = self._window_missing_ticks.get(wkey, 0) + 1
                        self._window_missing_ticks[wkey] = ticks
                        has_folder = bool(info.get("project_path")) or bool(info.get("has_folder"))
                        tid_int = int(tid)
                        if has_folder:
                            style, st_changed = self.state.ensure_window_style(wkey, active_keys=all_scope_keys)
                            if st_changed:
                                dirty = True
                            if await self._sync_topic_style(
                                wkey, info, _topic_name_from_info(info, style), style
                            ):
                                dirty = True
                        else:
                            style = self.state.get_window_style(wkey)

                        if not force_close and ticks < 2:
                            continue
                        if self._in_forum_flood_cooldown() or not self._try_acquire_forum_slot("high"):
                            continue

                        if not has_folder:
                            # Window without an open folder -> delete its topic completely
                            try:
                                await self.bot.delete_forum_topic(
                                    chat_id=self.cfg.forum_chat_id,
                                    message_thread_id=tid_int,
                                )
                                log.info("Deleted topic thread_id=%s for folderless window '%s'", tid_int, wkey)
                            except TelegramRetryAfter as exc:
                                self._record_forum_flood(exc, f"delete_window_topic {tid_int}")
                                continue
                            except TelegramBadRequest as exc:
                                if not _is_topic_gone_error(exc):
                                    log.warning("Failed deleting folderless topic %s: %s", tid_int, exc)
                            except Exception:
                                log.exception("Failed deleting folderless topic %s", tid_int)
                            self.state.window_topics.pop(wkey, None)
                            self.state.window_styles.pop(wkey, None)
                            pend = self.state.pending_chat_topics.pop(wkey, None)
                            if pend and pend.get("thread_id"):
                                pend_tid = int(pend["thread_id"])
                                if self._in_forum_flood_cooldown() or not self._try_acquire_forum_slot("high"):
                                    self._enqueue_deferred_topic_delete(pend_tid)
                                    log.info("Deferred deleting pending topic thread_id=%s for folderless window '%s'", pend_tid, _safe_log_str(wkey))
                                else:
                                    try:
                                        await self.bot.delete_forum_topic(
                                            chat_id=self.cfg.forum_chat_id,
                                            message_thread_id=pend_tid,
                                        )
                                        log.info("Deleted pending topic thread_id=%s for folderless window '%s'", pend_tid, _safe_log_str(wkey))
                                    except TelegramRetryAfter as exc:
                                        self._record_forum_flood(exc, f"delete_pending_topic {pend_tid}")
                                        self._enqueue_deferred_topic_delete(pend_tid)
                                    except TelegramBadRequest as exc:
                                        if not _is_topic_gone_error(exc):
                                            log.warning("Failed deleting pending topic %s: %s", pend_tid, exc)
                                    except Exception:
                                        log.exception("Failed deleting pending topic %s", pend_tid)
                                self._reopen_cooldown_until.pop(pend_tid, None)
                                self._topic_style_edit_skip = {
                                    k for k in self._topic_style_edit_skip if k[0] != pend_tid
                                }
                            self._reopen_cooldown_until.pop(tid_int, None)
                            self._topic_style_edit_skip = {
                                k for k in self._topic_style_edit_skip if k[0] != tid_int
                            }
                            self._window_missing_ticks.pop(wkey, None)
                            deleted_window_keys.add(wkey)
                            for cid in [c for c, wk in self.state.conv_window_map.items() if wk == wkey and c not in self.state.chat_topics]:
                                self.state.conv_window_map.pop(cid, None)
                            dirty = True
                        elif not info.get("closed"):
                            # Window with an open folder -> close topic so reopening that folder resumes it
                            prefix = f"{style.color_emoji} " if style else ""
                            try:
                                await self._send_msg_safe(
                                    self.cfg.forum_chat_id,
                                    f"{prefix}🔒 Окно IDE закрыто — топик закрыт. Откройте эту папку снова, чтобы возобновить.",
                                    message_thread_id=tid_int,
                                    priority="low",
                                )
                            except Exception:
                                pass
                            closed_ok = False
                            try:
                                await self.bot.close_forum_topic(
                                    chat_id=self.cfg.forum_chat_id,
                                    message_thread_id=tid_int,
                                )
                                closed_ok = True
                            except TelegramRetryAfter as exc:
                                self._record_forum_flood(exc, f"close_window_topic {tid_int}")
                            except TelegramBadRequest as exc:
                                err_l = str(exc).lower()
                                if "not modified" in err_l:
                                    closed_ok = True
                                elif _is_topic_gone_error(exc):
                                    self.state.window_topics.pop(wkey, None)
                                    self._window_missing_ticks.pop(wkey, None)
                                    self._reopen_cooldown_until.pop(tid_int, None)
                                    self._topic_style_edit_skip = {
                                        k for k in self._topic_style_edit_skip if k[0] != tid_int
                                    }
                                    deleted_window_keys.add(wkey)
                                    dirty = True
                                else:
                                    log.warning("Failed closing topic %s: %s", tid_int, exc)
                            except Exception:
                                log.exception("Failed closing topic %s", tid_int)
                            if closed_ok:
                                info["closed"] = True
                                closed_window_keys.add(wkey)
                                dirty = True
                                log.info("Closed forum topic '%s' (thread_id=%s)", info.get("topic_name"), tid_int)
                                pend = self.state.pending_chat_topics.get(wkey)
                                if (
                                    pend
                                    and pend.get("thread_id")
                                    and not pend.get("closed")
                                    and not pend.get("has_sent_message")
                                    and not pend.get("sending")
                                    and not self._in_forum_flood_cooldown()
                                    and self._try_acquire_forum_slot("high")
                                ):
                                    pend_tid = int(pend["thread_id"])
                                    try:
                                        await self.bot.close_forum_topic(
                                            chat_id=self.cfg.forum_chat_id,
                                            message_thread_id=pend_tid,
                                        )
                                        pend["closed"] = True
                                        dirty = True
                                        log.info("Closed unused pending chat topic thread_id=%s for '%s'", pend_tid, wkey)
                                    except TelegramRetryAfter as exc:
                                        self._record_forum_flood(exc, f"close_pending_topic {pend_tid}")
                                    except TelegramBadRequest as exc:
                                        err_l = str(exc).lower()
                                        if "not modified" in err_l:
                                            pend["closed"] = True
                                            dirty = True
                                        elif _is_topic_gone_error(exc):
                                            self.state.pending_chat_topics.pop(wkey, None)
                                            self._reopen_cooldown_until.pop(pend_tid, None)
                                            self._topic_style_edit_skip = {
                                                k for k in self._topic_style_edit_skip if k[0] != pend_tid
                                            }
                                            dirty = True
                                        else:
                                            log.warning("Failed closing pending topic %s: %s", pend_tid, exc)
                                    except Exception:
                                        log.exception("Failed closing pending topic %s", pend_tid)

                await self._drain_deferred_topic_deletes()

                if await self._sync_chat_topics_locked(
                    windows=windows,
                    list_ok=list_ok,
                    open_keys=open_keys,
                    all_scope_keys=all_scope_keys,
                    suppress_window_notify=(deleted_window_keys | closed_window_keys) if list_ok else set(),
                    force_close=force_close,
                ):
                    dirty = True

                if dirty:
                    await self._save_state_async()
                return len(windows)

    def _topic_url(self, thread_id: int | None) -> str | None:
        if not thread_id or not self.cfg.forum_chat_id:
            return None
        s = str(self.cfg.forum_chat_id)
        if s.startswith("-100"):
            internal = s[4:]
        elif s.startswith("-"):
            internal = s[1:]
        else:
            internal = s
        return f"https://t.me/c/{internal}/{int(thread_id)}"

    def _window_label_for_key(self, wkey: str) -> str:
        if not wkey:
            return ""
        winfo = self.state.window_topics.get(wkey) or {}
        lbl = str(winfo.get("project_name") or winfo.get("title") or "").strip()
        if lbl:
            return lbl
        return wkey[6:] if wkey.startswith("title:") else Path(wkey).name

    async def _reopen_chat_topic(self, conv_id: str, cinfo: dict[str, Any]) -> bool:
        if not self.cfg.forum_chat_id or not cinfo.get("thread_id"):
            return False
        tid = int(cinfo["thread_id"])
        now = time.monotonic()
        if (
            self._in_forum_flood_cooldown()
            or now < self._reopen_cooldown_until.get(tid, 0.0)
            or not self._try_acquire_forum_slot("high")
        ):
            return False
        reopened = False
        try:
            await self.bot.reopen_forum_topic(
                chat_id=self.cfg.forum_chat_id,
                message_thread_id=tid,
            )
            reopened = True
        except TelegramRetryAfter as exc:
            wait = self._record_forum_flood(exc, f"reopen_chat_topic {tid}")
            self._set_reopen_cooldown(tid, now + wait)
        except TelegramBadRequest as exc:
            err_l = str(exc).lower()
            if "not modified" in err_l:
                reopened = True
            elif _is_topic_gone_error(exc):
                log.info("Chat topic thread_id=%s (%s) no longer exists in Telegram", tid, conv_id[:8])
                self._reopen_cooldown_until.pop(tid, None)
                self._topic_style_edit_skip = {
                    k for k in self._topic_style_edit_skip if k[0] != tid
                }
                cinfo["_topic_gone"] = True
                return False
            else:
                self._set_reopen_cooldown(tid, now + 30.0)
                log.warning("Failed reopening chat topic %s (%s): %s", tid, conv_id[:8], exc)
        except Exception:
            self._set_reopen_cooldown(tid, now + 30.0)
            log.exception("Failed reopening chat topic %s (%s)", tid, conv_id[:8])
        if reopened:
            self._reopen_cooldown_until.pop(tid, None)
            self._topic_style_edit_skip = {
                k for k in self._topic_style_edit_skip if k[0] != tid
            }
            self._chat_inactive_ticks.pop(conv_id, None)
            cinfo["closed"] = False
            wkey = str(cinfo.get("window_key") or "")
            st = self.state.get_window_style(wkey)
            prefix = f"{st.color_emoji} " if st else (f"{cinfo['color_emoji']} " if cinfo.get("color_emoji") else "")
            try:
                await self._send_msg_safe(
                    self.cfg.forum_chat_id,
                    f"{prefix}♻️ Чат снова открыт — топик возобновлён.",
                    message_thread_id=tid,
                    priority="low",
                )
            except Exception:
                pass
            log.info("Reopened chat topic '%s' (thread_id=%s)", cinfo.get("topic_name"), tid)
        return reopened

    async def _create_chat_topic_locked(
        self,
        conv_id: str,
        wkey: str,
        style: WindowStyle | None,
        meta: Any | None = None,
        *,
        notify_window: bool = True,
    ) -> dict[str, Any] | None:
        if not self.cfg.forum_chat_id:
            return None
        title = (getattr(meta, "title", "") or "").strip() if meta is not None else ""
        if not title:
            title = await asyncio.to_thread(self.watcher.get_conversation_title, conv_id)
        if not title or title == conv_id[:8]:
            title = "Новый чат"
        topic_name = format_chat_topic_name(title, style)
        try:
            topic, applied_emoji_id = await self._create_forum_topic_styled(topic_name, style)
        except _ForumRateLimitedError as exc:
            log.info("Deferred chat topic creation for %s (%s)", _safe_log_str(conv_id), exc)
            return None
        except Exception:
            log.exception("Failed creating chat topic for %s", conv_id)
            return None

        tid = int(topic.message_thread_id)
        entry: dict[str, Any] = {
            "thread_id": tid,
            "window_key": wkey,
            "title": title,
            "topic_name": topic_name,
            "closed": False,
            "seen_in_db": meta is not None,
            "created_at": time.time(),
        }
        if style is not None:
            entry.update(
                {
                    "style_id": style.style_id,
                    "icon_color": style.icon_color,
                    "color_emoji": style.color_emoji,
                    "icon_emoji": style.icon_emoji,
                    "icon_custom_emoji_id": applied_emoji_id,
                }
            )
        self.state.chat_topics[conv_id] = entry
        if wkey:
            self.state.conv_window_map[conv_id] = wkey
        self._chat_inactive_ticks.pop(conv_id, None)
        await self._save_state_async()

        window_label = self._window_label_for_key(wkey)
        prefix = f"{style.color_emoji} " if style else ""
        header = (
            mdv2_bold(format_window_badge(style, title))
            if style
            else f"💬 {mdv2_bold(title)}"
        )
        intro_lines = [header]
        if window_label:
            win_badge = format_window_badge(style, window_label) if style else window_label
            intro_lines.append(f"{mdv2_italic('Окно:')} {escape_mdv2(win_badge)}")
        intro_lines.append(f"{mdv2_italic('ID:')} {mdv2_code(conv_id[:8])}")
        intro_lines.append(
            mdv2_italic("Этот топик остаётся открытым, пока открыто окно проекта (закроется при архивации/удалении чата или закрытии окна).")
        )
        try:
            await self._send_msg_safe(
                self.cfg.forum_chat_id,
                "\n".join(intro_lines),
                parse_mode="MarkdownV2",
                message_thread_id=tid,
                priority="low",
            )
        except Exception:
            pass

        if notify_window and wkey and wkey in self.state.window_topics:
            win_tid = int(self.state.window_topics[wkey]["thread_id"])
            url = self._topic_url(tid)
            link_part = (
                f" → {mdv2_link('перейти в топик', url)}"
                if url
                else escape_mdv2(" → создан отдельный топик")
            )
            try:
                await self._send_msg_safe(
                    self.cfg.forum_chat_id,
                    f"{escape_mdv2(prefix)}💬 Открыт новый чат {mdv2_bold(title)}{link_part}",
                    parse_mode="MarkdownV2",
                    message_thread_id=win_tid,
                    priority="low",
                )
            except Exception:
                pass

        log.info(
            "Created chat topic '%s' (thread_id=%s, style=%s, window=%s) for %s",
            _safe_log_str(topic_name),
            tid,
            style.style_id if style else "default",
            _safe_log_str(wkey or "none"),
            _safe_log_str(conv_id[:8]),
        )
        return entry

    def _pending_matches_conv_locked(
        self,
        pinfo: dict[str, Any],
        conv_id: str = "",
        meta: Any | None = None,
    ) -> bool:
        prev_cid = str(pinfo.get("prev_last_conv_id") or "")
        if conv_id and prev_cid and conv_id == prev_cid:
            return False
        has_send = bool(pinfo.get("has_sent_message") or pinfo.get("sending"))
        if not has_send and conv_id and conv_id in self.state.conv_window_map:
            return False
        if not has_send and meta is not None and conv_id:
            if getattr(meta, "non_top_level", False):
                return False
        return True

    def _find_pending_for_window_locked(
        self,
        mkey: str,
        *,
        conv_id: str = "",
        meta: Any | None = None,
    ) -> tuple[str, dict[str, Any]] | None:
        if mkey:
            norm = _norm_wkey(mkey)
            if mkey in self.state.pending_chat_topics:
                pinfo = self.state.pending_chat_topics[mkey]
                return (
                    (mkey, pinfo)
                    if self._pending_matches_conv_locked(pinfo, conv_id=conv_id, meta=meta)
                    else None
                )
            for pk, pinfo in self.state.pending_chat_topics.items():
                if _norm_wkey(pk) == norm:
                    return (
                        (pk, pinfo)
                        if self._pending_matches_conv_locked(pinfo, conv_id=conv_id, meta=meta)
                        else None
                    )
            return None

        # Fallback when transcript.jsonl arrives before DB/workspaceStorage flush:
        # match only if there is a single pending topic with a recent Telegram send.
        now = time.time()
        candidates = [
            (pk, pinfo)
            for pk, pinfo in self.state.pending_chat_topics.items()
            if (pinfo.get("has_sent_message") or pinfo.get("sending"))
            and (now - float(pinfo.get("sent_at") or 0.0)) < 60.0
            and self._pending_matches_conv_locked(pinfo, conv_id=conv_id, meta=meta)
        ]
        if len(candidates) == 1:
            return candidates[0]
        return None

    async def ensure_chat_topic_for_conv(
        self,
        conv_id: str,
        target_wkey: str = "",
    ) -> tuple[int | None, str | None, bool]:
        """Ensure a forum topic exists and is open for a specific top-level conversation.

        Returns (thread_id, topic_url, created).
        """
        if not self.cfg.forum_chat_id or not conv_id:
            return None, None, False
        async with self._topic_lock:
            await self._ensure_topic_icons_loaded()
            existing = self.state.chat_topics.get(conv_id)
            if existing and existing.get("thread_id"):
                tid = int(existing["thread_id"])
                if existing.get("closed"):
                    reopened = await self._reopen_chat_topic(conv_id, existing)
                    if reopened:
                        await self._save_state_async()
                    elif existing.pop("_topic_gone", False):
                        self.state.chat_topics.pop(conv_id, None)
                        existing = None
                if existing and existing.get("thread_id"):
                    return int(existing["thread_id"]), self._topic_url(int(existing["thread_id"])), False

            meta = await asyncio.to_thread(self.watcher.get_conversation_meta, conv_id)
            if meta is not None and (meta.non_top_level or meta.killed):
                return None, None, False

            wkey = ""
            if meta is not None and meta.workspace_path:
                wkey = _norm_wkey(meta.workspace_path)
            elif target_wkey:
                wkey = _norm_wkey(target_wkey)
            else:
                wkey = _norm_wkey(self.state.conv_window_map.get(conv_id) or "")

            style: WindowStyle | None = None
            if wkey:
                scope_keys = list(self.state.window_topics.keys())
                if wkey not in scope_keys:
                    scope_keys.append(wkey)
                style, _ = self.state.ensure_window_style(wkey, active_keys=scope_keys)

            entry = await self._create_chat_topic_locked(
                conv_id, wkey, style, meta, notify_window=False
            )
            if not entry or not entry.get("thread_id"):
                return None, None, False
            tid = int(entry["thread_id"])
            return tid, self._topic_url(tid), True

    async def _adopt_pending_chat_topic_locked(
        self,
        conv_id: str,
        pending_key: str,
        pending: dict[str, Any],
        style: WindowStyle | None,
        meta: Any | None = None,
    ) -> dict[str, Any] | None:
        tid_raw = pending.get("thread_id")
        if not tid_raw:
            self.state.pending_chat_topics.pop(pending_key, None)
            await self._save_state_async()
            return None
        tid = int(tid_raw)
        wkey = str(pending.get("window_key") or pending_key)
        title = (getattr(meta, "title", "") or "").strip() if meta is not None else ""
        if not title:
            title = await asyncio.to_thread(self.watcher.get_conversation_title, conv_id)
        if not title or title == conv_id[:8]:
            title = "Новый чат"

        entry: dict[str, Any] = {
            "thread_id": tid,
            "window_key": wkey,
            "title": title,
            "topic_name": str(pending.get("topic_name") or format_chat_topic_name(title, style)),
            "closed": bool(pending.get("closed", False)),
            "seen_in_db": meta is not None,
            "created_at": float(pending.get("created_at") or time.time()),
        }
        for k in ("style_id", "icon_color", "color_emoji", "icon_emoji", "icon_custom_emoji_id"):
            if k in pending:
                entry[k] = pending[k]
        if style is not None:
            entry.setdefault("style_id", style.style_id)
            entry.setdefault("icon_color", style.icon_color)
            entry.setdefault("color_emoji", style.color_emoji)
            entry.setdefault("icon_emoji", style.icon_emoji)

        self.state.pending_chat_topics.pop(pending_key, None)
        self.state.chat_topics[conv_id] = entry
        if wkey:
            self.state.conv_window_map[conv_id] = wkey
        self._chat_inactive_ticks.pop(conv_id, None)

        if entry["closed"]:
            await self._reopen_chat_topic(conv_id, entry)
        if title != "Новый чат":
            await self._sync_topic_style(
                wkey or conv_id,
                entry,
                format_chat_topic_name(title, style),
                style,
            )
        await self._save_state_async()
        log.info(
            "Adopted pending chat topic '%s' (thread_id=%s, window=%s) for %s",
            _safe_log_str(entry.get("topic_name")),
            tid,
            _safe_log_str(wkey or "none"),
            _safe_log_str(conv_id[:8]),
        )
        return entry

    async def create_new_chat_for_target(
        self,
        target_title: str | None = None,
        target_index: int | None = None,
        target_wkey: str | None = None,
        origin_thread_id: int | None = None,
    ) -> tuple[bool, str, int | None, str | None, WindowStyle | None, IDEWindow | None, bool]:
        """Start a new conversation in the target open IDE window and ensure its forum topic exists."""
        if not self.cfg.forum_chat_id:
            ok, msg = await self.ide.press_ide_button(
                NEW_CHAT_RE, "Новый чат", target_title=target_title, target_index=target_index
            )
            return ok, msg, None, None, None, None, False

        windows = await self.ide.list_windows()
        if not windows:
            return (
                False,
                f"Приложение {self.cfg.app_name} не запущено или нет открытых окон.",
                None,
                None,
                None,
                None,
                False,
            )

        target_win: IDEWindow | None = None
        if target_wkey:
            norm_wk = target_wkey.rstrip("/") if not target_wkey.startswith("title:") else target_wkey
            target_win = next(
                (w for w in windows if (w.project_path or "").rstrip("/") == norm_wk and not target_wkey.startswith("title:")),
                None,
            )
            if target_win is None:
                target_win = next((w for w in windows if _window_key(w) == target_wkey), None)
        if target_win is None:
            target_win = self.ide.resolve_target_window(windows, target_title, target_index)
        if target_win is None:
            return False, "Не найдено подходящее окно Antigravity IDE.", None, None, None, None, False

        wkey = _window_key(target_win)
        existing_pre = self.state.pending_chat_topics.get(wkey)
        if existing_pre and (
            existing_pre.get("sending")
            or (
                existing_pre.get("has_sent_message")
                and (time.time() - float(existing_pre.get("sent_at") or 0.0)) < 15.0
            )
        ):
            return (
                False,
                "⏳ Предыдущий новый чат ещё создаётся — попробуйте через пару секунд.",
                None,
                None,
                None,
                target_win,
                False,
            )

        ok, msg = await self.ide.press_ide_button(
            NEW_CHAT_RE,
            "Новый чат",
            target_title=target_win.title,
            target_index=target_win.index,
        )
        if not ok:
            return False, msg, None, None, None, target_win, False

        ws_last = await self.ide.read_workspace_last_conversations()
        prev_last_cid = ws_last.get(target_win.project_path.rstrip("/"), "") if target_win.project_path else ""

        async with self._topic_lock:
            await self._ensure_topic_icons_loaded()
            all_scope_keys = list({_window_key(w) for w in windows} | set(self.state.window_topics.keys()))
            if wkey not in self.state.window_topics:
                await self._create_window_topic(target_win, active_keys=all_scope_keys)
            style, st_changed = self.state.ensure_window_style(wkey, active_keys=all_scope_keys)
            dirty = st_changed

            # Reuse an existing unused pending topic for this window if it still exists in Telegram
            reused = False
            pending = self.state.pending_chat_topics.get(wkey)
            if pending and pending.get("thread_id") and not pending.get("has_sent_message") and not pending.get("sending"):
                tid = int(pending["thread_id"])
                alive = True
                if self._in_forum_flood_cooldown() or not self._try_acquire_forum_slot("high"):
                    log.debug("Pending topic %s reopen skipped due to flood cooldown/rate limit; reusing", tid)
                else:
                    try:
                        await self.bot.reopen_forum_topic(
                            chat_id=self.cfg.forum_chat_id,
                            message_thread_id=tid,
                        )
                        if pending.get("closed"):
                            pending["closed"] = False
                            dirty = True
                    except TelegramRetryAfter as exc:
                        wait = self._record_forum_flood(exc, f"reopen_pending_topic {tid}")
                        self._set_reopen_cooldown(tid, time.monotonic() + wait)
                        log.warning("Pending topic %s reopen delayed by flood cooldown; reusing", tid)
                    except TelegramBadRequest as exc:
                        err_l = str(exc).lower()
                        if "not modified" in err_l:
                            if pending.get("closed"):
                                pending["closed"] = False
                                dirty = True
                        elif _is_topic_gone_error(exc):
                            alive = False
                            self.state.pending_chat_topics.pop(wkey, None)
                            dirty = True
                        else:
                            log.warning("Could not verify pending topic %s (%s); reusing", tid, exc)
                    except Exception:
                        log.warning("Unexpected error verifying pending topic %s; reusing", tid, exc_info=True)

                if alive:
                    pending["prev_last_conv_id"] = prev_last_cid
                    pending["created_at"] = time.time()
                    dirty = True
                    reused = True
                    if await self._sync_topic_style(
                        wkey,
                        pending,
                        format_chat_topic_name("Новый чат", style),
                        style,
                    ):
                        dirty = True
                    if dirty:
                        await self._save_state_async()
                    return True, msg, tid, self._topic_url(tid), style, target_win, reused

            topic_name = format_chat_topic_name("Новый чат", style)
            try:
                topic, applied_emoji_id = await self._create_forum_topic_styled(topic_name, style)
            except _ForumRateLimitedError as exc:
                log.info(
                    "Deferred pending chat topic creation for %s (%s)",
                    _safe_log_str(wkey),
                    exc,
                )
                if dirty:
                    await self._save_state_async()
                return (
                    False,
                    "Новый чат открыт в IDE, но создание топика в Telegram временно отложено из-за лимита запросов.",
                    None,
                    None,
                    style,
                    target_win,
                    False,
                )
            except Exception:
                log.exception("Failed creating pending chat topic for %s", _safe_log_str(wkey))
                if dirty:
                    await self._save_state_async()
                return (
                    False,
                    "Новый чат открыт в IDE, но не удалось создать топик в Telegram.",
                    None,
                    None,
                    style,
                    target_win,
                    False,
                )

            tid = int(topic.message_thread_id)
            self.state.pending_chat_topics[wkey] = {
                "thread_id": tid,
                "window_key": wkey,
                "topic_name": topic_name,
                "closed": False,
                "has_sent_message": False,
                "sent_at": 0.0,
                "prev_last_conv_id": prev_last_cid,
                "created_at": time.time(),
                "style_id": style.style_id,
                "icon_color": style.icon_color,
                "color_emoji": style.color_emoji,
                "icon_emoji": style.icon_emoji,
                "icon_custom_emoji_id": applied_emoji_id,
            }
            await self._save_state_async()

            window_label = target_win.project_name or target_win.title or self._window_label_for_key(wkey)
            intro_lines = [mdv2_bold(format_window_badge(style, "Новый чат"))]
            if window_label:
                intro_lines.append(
                    f"{mdv2_italic('Окно:')} {escape_mdv2(format_window_badge(style, window_label))}"
                )
            intro_lines.append(
                mdv2_italic("Напишите сообщение сюда — оно отправится в новый чат этого окна IDE.")
            )
            try:
                await self._send_msg_safe(
                    self.cfg.forum_chat_id,
                    "\n".join(intro_lines),
                    parse_mode="MarkdownV2",
                    message_thread_id=tid,
                )
            except Exception:
                pass

            log.info(
                "Created pending chat topic '%s' (thread_id=%s, style=%s, window=%s)",
                _safe_log_str(topic_name),
                tid,
                style.style_id,
                _safe_log_str(wkey),
            )
            return True, msg, tid, self._topic_url(tid), style, target_win, False

    @staticmethod
    def _validate_subagent_meta(subagent_id: str, parent_conv_id: str, meta: Any | None) -> bool:
        if subagent_id == parent_conv_id:
            return False
        if meta is None:
            return True
        if not getattr(meta, "non_top_level", False):
            log.warning(
                "Refusing subagent topic for non-subagent conversation %s",
                _safe_log_str(subagent_id, max_len=64),
            )
            return False
        expected_parents = {
            p
            for p in (
                str(getattr(meta, "parent_conversation_id", "") or "").strip(),
                str(getattr(meta, "spawner_conversation_id", "") or "").strip(),
            )
            if p
        }
        if expected_parents and parent_conv_id not in expected_parents:
            log.warning(
                "Refusing subagent topic %s: parent mismatch (%s)",
                _safe_log_str(subagent_id, max_len=64),
                _safe_log_str(parent_conv_id, max_len=64),
            )
            return False
        return True

    async def _create_subagent_topic_locked(
        self,
        subagent_id: str,
        role: str,
        parent_conv_id: str,
        *,
        parent_tid: int | None = None,
        parent_kind: str = "",
        parent_info: dict[str, Any] | None = None,
        meta: Any | None = None,
    ) -> dict[str, Any] | None:
        if not self.cfg.forum_chat_id or not _is_safe_conv_id(subagent_id):
            return None
        if subagent_id in self.state.chat_topics:
            log.warning(
                "Refusing subagent topic for existing chat topic %s",
                _safe_log_str(subagent_id, max_len=64),
            )
            return None
        if not self._validate_subagent_meta(subagent_id, parent_conv_id, meta):
            return None
        existing = self.state.subagent_topics.get(subagent_id)
        if existing:
            return existing

        pinfo = parent_info or {}
        wkey = self.state.resolve_window_key_for_conv(parent_conv_id) or ""
        if not wkey and parent_kind == "subagent":
            wkey = str(pinfo.get("window_key") or "")
        if not wkey and parent_kind == "window" and parent_tid:
            match = self.state.find_window_topic_by_thread(parent_tid)
            if match:
                wkey = match[0]
        if not wkey and meta is not None and getattr(meta, "workspace_path", None):
            ws_norm = str(meta.workspace_path).rstrip("/")
            if ws_norm in self.state.window_topics:
                wkey = ws_norm
            else:
                for wk, wi in self.state.window_topics.items():
                    if str(wi.get("project_path") or "").rstrip("/") == ws_norm:
                        wkey = wk
                        break

        style: WindowStyle | None = None
        window_label = ""
        if wkey:
            window_label = self._window_label_for_key(wkey)
            style, _ = self.state.ensure_window_style(
                wkey, active_keys=self.state.window_topics.keys()
            )

        topic_name = format_subagent_topic_name(role, window_label, style)
        try:
            topic, applied_emoji_id = await self._create_forum_topic_styled(
                topic_name, style, priority="low"
            )
        except _ForumRateLimitedError as exc:
            log.info(
                "Skipping subagent topic creation for %s (%s)",
                _safe_log_str(subagent_id, max_len=64),
                exc,
            )
            return None
        except Exception:
            log.exception("Failed creating subagent topic for %s", subagent_id)
            return None

        tid = int(topic.message_thread_id)
        sub_entry: dict[str, Any] = {
            "thread_id": tid,
            "role": role or "Subagent",
            "parent_conv_id": parent_conv_id,
            "window_key": wkey,
            "topic_name": topic_name,
            "created_at": time.time(),
            "reported_parent": False,
        }
        if style is not None:
            sub_entry.update(
                {
                    "style_id": style.style_id,
                    "icon_color": style.icon_color,
                    "color_emoji": style.color_emoji,
                    "icon_emoji": style.icon_emoji,
                    "icon_custom_emoji_id": applied_emoji_id,
                }
            )
        self.state.subagent_topics[subagent_id] = sub_entry
        sub_dir = _safe_brain_subdir(self.cfg.brain_dir, subagent_id)
        if sub_dir is not None:
            sub_t = sub_dir / ".system_generated" / "logs" / "transcript.jsonl"
            self.state.transcript_offsets.setdefault(str(sub_t), 0)
        await self._save_state_async()

        parent_label = pinfo.get("topic_name") or "родительский чат"
        window_line = (
            f"{mdv2_italic('Окно:')} {escape_mdv2(format_window_badge(style, window_label))}\n"
            if (style and window_label)
            else ""
        )
        prefix = f"{style.color_emoji} " if style else ""
        try:
            await self._send_msg_safe(
                self.cfg.forum_chat_id,
                f"{escape_mdv2(prefix)}🤖 {mdv2_bold('Субагент:')} {escape_mdv2(role)}\n"
                f"{window_line}"
                f"{mdv2_italic('Родитель:')} {escape_mdv2(parent_label)}\n"
                f"{mdv2_italic('ID:')} {mdv2_code(subagent_id[:8])}\n\n"
                f"{mdv2_italic('Этот топик будет удалён автоматически после завершения работы субагента.')}",
                parse_mode="MarkdownV2",
                message_thread_id=tid,
                priority="low",
            )
        except Exception:
            pass
        if parent_tid is not None:
            url = self._topic_url(tid)
            link_part = (
                f" → {mdv2_link('перейти в топик', url)}"
                if url
                else escape_mdv2(" → создан отдельный топик")
            )
            try:
                await self._send_msg_safe(
                    self.cfg.forum_chat_id,
                    f"{escape_mdv2(prefix)}🚀 Запущен субагент {mdv2_bold(role)}{link_part}",
                    parse_mode="MarkdownV2",
                    message_thread_id=parent_tid,
                    priority="low",
                )
            except Exception:
                pass
        log.info(
            "Created subagent topic '%s' (thread_id=%s, style=%s) for %s",
            _safe_log_str(topic_name),
            tid,
            style.style_id if style else "default",
            _safe_log_str(subagent_id, max_len=64),
        )
        return sub_entry

    async def _sync_chat_topics_locked(
        self,
        windows: list[IDEWindow],
        list_ok: bool,
        open_keys: set[str],
        all_scope_keys: list[str],
        suppress_window_notify: set[str] | None = None,
        force_close: bool = False,
    ) -> bool:
        """Keep forum chat topics synced with open IDE windows and their chats.

        - Eager windows (state.eager_chat_sync_keys, seeded once with the initial open project):
          sync all non-archived top-level chats from conversation_summaries.db.
        - Other project windows: create topics lazily as chats are opened (via lastConversationId
          or live transcript activity), never bulk-creating dozens of historical topics.
        - Open-window chat topics stay open while the window is open (matching the IDE sidebar);
          they close only when archived/deleted or when the project window closes, and reopen when
          the project window reopens or the chat is opened/resumes.
        """
        if not self.cfg.forum_chat_id:
            return False
        dirty = False
        suppress = suppress_window_notify or set()
        ws_last = await self.ide.read_workspace_last_conversations()
        norm_open_keys = {_norm_wkey(k) for k in open_keys}

        # Seed eager_chat_sync_keys once from the initially open project window(s)
        if (
            not self.state.eager_chat_sync_keys
            and not self.state.has_persisted_key("eager_chat_sync_keys")
            and windows
        ):
            seeded = {_norm_wkey(_window_key(w)) for w in windows if w.project_path}
            if seeded:
                self.state.eager_chat_sync_keys.update(seeded)
                dirty = True
                log.info("Seeded eager chat sync projects: %s", sorted(seeded))

        created_in_pass = 0
        reopened_in_pass = 0

        # 1. Discover missing topics for open project windows
        for w in windows:
            if not w.project_path or self._in_forum_flood_cooldown():
                continue
            wkey = _window_key(w)
            norm_wk = _norm_wkey(wkey)
            ws_path = str(w.project_path).rstrip("/") or "/"
            style, st_changed = self.state.ensure_window_style(wkey, active_keys=all_scope_keys)
            if st_changed:
                dirty = True

            if norm_wk in self.state.eager_chat_sync_keys:
                proj_convs = await asyncio.to_thread(
                    self.watcher.list_project_conversations, ws_path, 50
                )
                # Oldest -> newest so the newest chat ends up at the top of the Telegram forum
                for meta in reversed(proj_convs):
                    if self._in_forum_flood_cooldown():
                        break
                    cid = meta.conv_id
                    if cid in self.state.chat_topics or cid in self.state.subagent_topics:
                        continue
                    pending_match = self._find_pending_for_window_locked(
                        wkey, conv_id=cid, meta=meta
                    )
                    if pending_match is not None:
                        pkey, pinfo = pending_match
                        if pinfo.get("has_sent_message") or pinfo.get("sending"):
                            adopted = await self._adopt_pending_chat_topic_locked(
                                cid, pkey, pinfo, style, meta
                            )
                            if adopted:
                                dirty = True
                            continue
                    if created_in_pass > 0:
                        await asyncio.sleep(0.35)
                    entry = await self._create_chat_topic_locked(
                        cid, wkey, style, meta, notify_window=False
                    )
                    if entry:
                        created_in_pass += 1
                        dirty = True

            # Lazy creation for whichever chat is currently opened in this window (all projects)
            if self._in_forum_flood_cooldown():
                continue
            active_cid = ws_last.get(ws_path)
            if (
                active_cid
                and _is_safe_conv_id(active_cid)
                and active_cid not in self.state.chat_topics
                and active_cid not in self.state.subagent_topics
            ):
                active_meta = await asyncio.to_thread(
                    self.watcher.get_conversation_meta, active_cid
                )
                if active_meta is not None:
                    if active_meta.non_top_level or active_meta.killed or active_meta.archived:
                        continue
                    if (
                        active_meta.workspace_path
                        and _norm_wkey(active_meta.workspace_path) != norm_wk
                    ):
                        continue
                else:
                    # Only create lazily without DB row if transcript dir exists inside brain_dir
                    active_dir = _safe_brain_subdir(self.cfg.brain_dir, active_cid)
                    if active_dir is None or not active_dir.is_dir():
                        continue
                pending_match = self._find_pending_for_window_locked(
                    wkey, conv_id=active_cid, meta=active_meta
                )
                if pending_match is not None:
                    pkey, pinfo = pending_match
                    adopted = await self._adopt_pending_chat_topic_locked(
                        active_cid, pkey, pinfo, style, active_meta
                    )
                    if adopted:
                        dirty = True
                    continue
                if created_in_pass > 0:
                    await asyncio.sleep(0.35)
                entry = await self._create_chat_topic_locked(
                    active_cid, wkey, style, active_meta, notify_window=True
                )
                if entry:
                    created_in_pass += 1
                    dirty = True

        if not self.state.chat_topics:
            return dirty

        # 2. Reconcile existing chat topics (rename, delete on chat removal, close on archive/window-close, reopen on open window)
        chat_ids = list(self.state.chat_topics.keys())
        meta_map_checked = getattr(self.watcher, "get_conversations_meta_map_checked", None)
        if callable(meta_map_checked):
            meta_map, db_ok = await asyncio.to_thread(meta_map_checked, chat_ids)
        else:
            meta_map = await asyncio.to_thread(self.watcher.get_conversations_meta_map, chat_ids)
            db_ok = (self.cfg.data_dir / "conversation_summaries.db").is_file()

        for conv_id, cinfo in list(self.state.chat_topics.items()):
            tid = cinfo.get("thread_id")
            if not tid:
                self.state.chat_topics.pop(conv_id, None)
                dirty = True
                continue
            tid_int = int(tid)
            meta = meta_map.get(conv_id)
            if meta is not None and not cinfo.get("seen_in_db"):
                cinfo["seen_in_db"] = True
                dirty = True

            wkey = str(cinfo.get("window_key") or self.state.conv_window_map.get(conv_id) or "")
            if not wkey and meta is not None and meta.workspace_path:
                wkey = _norm_wkey(meta.workspace_path)
            if wkey and cinfo.get("window_key") != wkey:
                cinfo["window_key"] = wkey
                dirty = True

            style: WindowStyle | None = None
            if wkey:
                style, st_changed = self.state.ensure_window_style(wkey, active_keys=all_scope_keys)
                if st_changed:
                    dirty = True

            # Refresh title from DB summary, or fall back to transcript first user prompt when DB title is empty
            if meta and meta.title and meta.title != cinfo.get("title"):
                cinfo["title"] = meta.title
                dirty = True
            elif str(cinfo.get("title") or "").strip() in {"", "Новый чат"}:
                fallback_title = await asyncio.to_thread(
                    self.watcher.get_conversation_title, conv_id
                )
                if (
                    fallback_title
                    and fallback_title != conv_id[:8]
                    and fallback_title != cinfo.get("title")
                ):
                    cinfo["title"] = fallback_title
                    dirty = True

            desired_title = str(cinfo.get("title") or "Новый чат")
            if await self._sync_topic_style(
                wkey or conv_id,
                cinfo,
                format_chat_topic_name(desired_title, style),
                style,
            ):
                dirty = True

            brain_sub = _safe_brain_subdir(self.cfg.brain_dir, conv_id)
            brain_exists = bool(brain_sub and brain_sub.is_dir())
            is_running = bool(meta and meta.is_running)
            age_sec = time.time() - float(cinfo.get("created_at") or 0.0)
            is_deleted = bool(
                db_ok
                and meta is None
                and not brain_exists
                and (bool(cinfo.get("seen_in_db")) or age_sec > 60.0)
            )
            is_archived = bool(
                meta is not None and (meta.killed or getattr(meta, "archived", False))
            ) or bool(
                db_ok
                and meta is None
                and brain_exists
                and bool(cinfo.get("seen_in_db"))
                and age_sec > 30.0
            )
            archived_or_gone = is_deleted or is_archived

            norm_wk = _norm_wkey(wkey)
            window_open = bool(wkey and (wkey in open_keys or norm_wk in norm_open_keys))

            prefix = (
                f"{style.color_emoji} "
                if style
                else (f"{cinfo['color_emoji']} " if cinfo.get("color_emoji") else "")
            )

            if is_deleted and not is_running:
                ticks = self._chat_inactive_ticks.get(conv_id, 0) + 1
                self._chat_inactive_ticks[conv_id] = ticks
                if (
                    ticks >= 2
                    and not self._in_forum_flood_cooldown()
                    and self._try_acquire_forum_slot("high")
                ):
                    deleted_ok = False
                    try:
                        await self.bot.delete_forum_topic(
                            chat_id=self.cfg.forum_chat_id,
                            message_thread_id=tid_int,
                        )
                        deleted_ok = True
                        log.info(
                            "Deleted chat topic '%s' (thread_id=%s, conv=%s)",
                            _safe_log_str(cinfo.get("topic_name")),
                            tid_int,
                            _safe_log_str(conv_id[:8]),
                        )
                    except TelegramRetryAfter as exc:
                        self._record_forum_flood(exc, f"delete_chat_topic {tid_int}")
                    except TelegramBadRequest as exc:
                        if _is_topic_gone_error(exc):
                            deleted_ok = True
                        else:
                            log.warning(
                                "Failed deleting chat topic %s (%s): %s", tid_int, conv_id[:8], exc
                            )
                    except Exception:
                        log.exception("Failed deleting chat topic %s (%s)", tid_int, conv_id[:8])
                    if deleted_ok:
                        self.state.chat_topics.pop(conv_id, None)
                        self.state.conv_window_map.pop(conv_id, None)
                        self._cleanup_conv_runtime_state(conv_id, tid_int)
                        dirty = True
                        if (
                            wkey
                            and wkey not in suppress
                            and wkey in self.state.window_topics
                            and not self.state.window_topics[wkey].get("closed")
                        ):
                            try:
                                await self._send_msg_safe(
                                    self.cfg.forum_chat_id,
                                    f"{escape_mdv2(prefix)}🗑 Чат {mdv2_bold(desired_title)} удалён — топик удалён\\.",
                                    parse_mode="MarkdownV2",
                                    message_thread_id=int(self.state.window_topics[wkey]["thread_id"]),
                                    priority="low",
                                )
                            except Exception:
                                pass
                continue

            close_reason = ""
            if is_running:
                close_reason = ""
            elif is_archived:
                close_reason = (
                    "Чат архивирован"
                    if meta is not None
                    else "Чат архивирован или недоступен"
                )
            elif wkey and not window_open:
                if list_ok and (
                    force_close
                    or wkey in suppress
                    or norm_wk in {_norm_wkey(k) for k in suppress}
                    or self._window_missing_ticks.get(wkey, 0) >= 2
                    or self._window_missing_ticks.get(norm_wk, 0) >= 2
                ):
                    close_reason = "Окно IDE закрыто"
            if close_reason:
                ticks = self._chat_inactive_ticks.get(conv_id, 0) + 1
                self._chat_inactive_ticks[conv_id] = ticks
                if (
                    not cinfo.get("closed")
                    and (force_close or ticks >= 2 or close_reason == "Окно IDE закрыто")
                    and not self._in_forum_flood_cooldown()
                    and self._try_acquire_forum_slot("high")
                ):
                    try:
                        await self._send_msg_safe(
                            self.cfg.forum_chat_id,
                            f"{escape_mdv2(prefix)}🔒 {escape_mdv2(close_reason)} — топик закрыт\\. Откройте чат снова, чтобы возобновить\\.",
                            parse_mode="MarkdownV2",
                            message_thread_id=tid_int,
                            priority="low",
                        )
                    except Exception:
                        pass
                    closed_ok = False
                    try:
                        await self.bot.close_forum_topic(
                            chat_id=self.cfg.forum_chat_id,
                            message_thread_id=tid_int,
                        )
                        closed_ok = True
                    except TelegramRetryAfter as exc:
                        self._record_forum_flood(exc, f"close_chat_topic {tid_int}")
                    except TelegramBadRequest as exc:
                        err_l = str(exc).lower()
                        if "not modified" in err_l:
                            closed_ok = True
                        elif _is_topic_gone_error(exc):
                            self.state.chat_topics.pop(conv_id, None)
                            self._cleanup_conv_runtime_state(conv_id, tid_int)
                            dirty = True
                        else:
                            log.warning(
                                "Failed closing chat topic %s (%s): %s", tid_int, conv_id[:8], exc
                            )
                    except Exception:
                        log.exception("Failed closing chat topic %s (%s)", tid_int, conv_id[:8])
                    if closed_ok:
                        cinfo["closed"] = True
                        dirty = True
                        log.info(
                            "Closed chat topic '%s' (thread_id=%s, reason=%s)",
                            _safe_log_str(cinfo.get("topic_name")),
                            tid_int,
                            close_reason,
                        )
                        if (
                            close_reason != "Окно IDE закрыто"
                            and wkey
                            and wkey not in suppress
                            and wkey in self.state.window_topics
                            and not self.state.window_topics[wkey].get("closed")
                        ):
                            try:
                                await self._send_msg_safe(
                                    self.cfg.forum_chat_id,
                                    f"{escape_mdv2(prefix)}🔒 Чат {mdv2_bold(desired_title)} закрыт \\({escape_mdv2(close_reason.lower())}\\)\\.",
                                    parse_mode="MarkdownV2",
                                    message_thread_id=int(self.state.window_topics[wkey]["thread_id"]),
                                    priority="low",
                                )
                            except Exception:
                                pass
            else:
                self._chat_inactive_ticks.pop(conv_id, None)
                if (
                    cinfo.get("closed")
                    and (is_running or (window_open and (db_ok or meta is not None)))
                    and not archived_or_gone
                    and not self._in_forum_flood_cooldown()
                ):
                    if reopened_in_pass > 0:
                        await asyncio.sleep(0.25)
                    if await self._reopen_chat_topic(conv_id, cinfo):
                        reopened_in_pass += 1
                        dirty = True
                    elif cinfo.pop("_topic_gone", False):
                        self.state.chat_topics.pop(conv_id, None)
                        self._cleanup_conv_runtime_state(conv_id, tid_int)
                        dirty = True
                        if not self._in_forum_flood_cooldown():
                            new_entry = await self._create_chat_topic_locked(
                                conv_id, wkey, style, meta, notify_window=False
                            )
                            if new_entry:
                                created_in_pass += 1

        return dirty

    async def _match_window_for_conv_locked(
        self,
        conv_id: str,
        windows: list[IDEWindow],
        meta: Any | None,
        *,
        allow_folderless_guess: bool = True,
    ) -> tuple[IDEWindow | None, str]:
        ws_path = (getattr(meta, "workspace_path", None) or "").rstrip("/") if meta is not None else ""
        if ws_path:
            for w in windows:
                if (w.project_path or "").rstrip("/") == ws_path:
                    return w, _window_key(w)
            for wk, wi in self.state.window_topics.items():
                if (wi.get("project_path") or "").rstrip("/") == ws_path or wk.rstrip("/") == ws_path:
                    return None, wk
            return None, ws_path

        ws_last = await self.ide.read_workspace_last_conversations()
        for w in windows:
            pp = (w.project_path or "").rstrip("/")
            if pp and ws_last.get(pp) == conv_id:
                return w, _window_key(w)

        matched = await asyncio.to_thread(
            self.watcher.find_window_for_conversation, conv_id, windows
        )
        if matched:
            return matched, _window_key(matched)

        if allow_folderless_guess:
            folderless = [w for w in windows if not w.project_path]
            if len(folderless) == 1:
                return folderless[0], _window_key(folderless[0])
        return None, ""

    async def _resolve_forum_dest(self, conv_id: str) -> tuple[int | None, str, dict[str, Any]]:
        """Return (thread_id, kind, info) inside forum_chat_id for a conversation or subagent."""
        if conv_id in self.state.subagent_topics:
            sinfo = self.state.subagent_topics[conv_id]
            return int(sinfo["thread_id"]), "subagent", sinfo

        cinfo_fast = self.state.chat_topics.get(conv_id)
        if cinfo_fast and not cinfo_fast.get("closed"):
            return int(cinfo_fast["thread_id"]), "chat", cinfo_fast

        async with self._topic_lock:
            # Double-check after acquiring lock
            if conv_id in self.state.subagent_topics:
                sinfo = self.state.subagent_topics[conv_id]
                return int(sinfo["thread_id"]), "subagent", sinfo
            if conv_id in self.state.chat_topics:
                cinfo = self.state.chat_topics[conv_id]
                if cinfo.get("closed"):
                    if await self._reopen_chat_topic(conv_id, cinfo):
                        await self._save_state_async()
                    elif cinfo.pop("_topic_gone", False):
                        prev = self.state.chat_topics.pop(conv_id, {})
                        old_tid = int(prev["thread_id"]) if prev.get("thread_id") else None
                        self._cleanup_conv_runtime_state(conv_id, old_tid)
                        wkey_r = str(prev.get("window_key") or self.state.conv_window_map.get(conv_id) or "")
                        style_r = self.state.get_window_style(wkey_r)
                        meta_r = await asyncio.to_thread(self.watcher.get_conversation_meta, conv_id)
                        new_entry = await self._create_chat_topic_locked(
                            conv_id, wkey_r, style_r, meta_r, notify_window=False
                        )
                        if new_entry:
                            return int(new_entry["thread_id"]), "chat", new_entry
                        return None, "general", {}
                return int(cinfo["thread_id"]), "chat", cinfo

            await self._ensure_topic_icons_loaded()
            meta = await asyncio.to_thread(self.watcher.get_conversation_meta, conv_id)

            # Subagent guard: never create a closeable user chat topic for a subagent
            if meta and meta.non_top_level:
                parent_id = meta.parent_conversation_id or meta.spawner_conversation_id
                p_tid: int | None = None
                p_kind = ""
                p_info: dict[str, Any] = {}
                if parent_id in self.state.subagent_topics:
                    p_info = self.state.subagent_topics[parent_id]
                    p_tid, p_kind = int(p_info["thread_id"]), "subagent"
                elif parent_id in self.state.chat_topics:
                    p_info = self.state.chat_topics[parent_id]
                    p_tid, p_kind = int(p_info["thread_id"]), "chat"
                else:
                    pwk = self.state.conv_window_map.get(parent_id)
                    if pwk and pwk in self.state.window_topics:
                        p_info = self.state.window_topics[pwk]
                        p_tid, p_kind = int(p_info["thread_id"]), "window"
                role = meta.agent_name or f"Subagent {conv_id[:6]}"
                sinfo = await self._create_subagent_topic_locked(
                    conv_id,
                    role,
                    parent_id,
                    parent_tid=p_tid,
                    parent_kind=p_kind,
                    parent_info=p_info,
                    meta=meta,
                )
                if sinfo:
                    return int(sinfo["thread_id"]), "subagent", sinfo
                return None, "general", {}

            windows = await self.ide.list_windows()
            all_scope_keys = list({_window_key(w) for w in windows} | set(self.state.window_topics.keys()))
            matched_win, mkey = await self._match_window_for_conv_locked(
                conv_id, windows, meta, allow_folderless_guess=False
            )
            if not mkey:
                legacy_wk = self.state.conv_window_map.get(conv_id) or ""
                if legacy_wk:
                    mkey = legacy_wk
                    matched_win = next(
                        (w for w in windows if _norm_wkey(_window_key(w)) == _norm_wkey(legacy_wk)),
                        None,
                    )
            pending_match = self._find_pending_for_window_locked(
                mkey, conv_id=conv_id, meta=meta
            )
            if pending_match is not None:
                pkey, pending = pending_match
                eff_key = mkey or str(pending.get("window_key") or pkey)
                style: WindowStyle | None = None
                if eff_key:
                    style, _ = self.state.ensure_window_style(eff_key, active_keys=all_scope_keys)
                adopted = await self._adopt_pending_chat_topic_locked(
                    conv_id, pkey, pending, style, meta
                )
                if adopted:
                    return int(adopted["thread_id"]), "chat", adopted

            if not mkey:
                folderless = [w for w in windows if not w.project_path]
                if len(folderless) == 1:
                    matched_win, mkey = folderless[0], _window_key(folderless[0])

            if matched_win and mkey not in self.state.window_topics:
                await self._create_window_topic(matched_win, active_keys=all_scope_keys)
            style = None
            if mkey:
                style, _ = self.state.ensure_window_style(mkey, active_keys=all_scope_keys)

            cinfo = await self._create_chat_topic_locked(conv_id, mkey, style, meta)
            if cinfo:
                return int(cinfo["thread_id"]), "chat", cinfo

        return None, "general", {}

    async def _send_to_forum(
        self,
        conv_id: str,
        text: str,
        parse_mode: str | None = None,
        reply_markup: Any = None,
        use_chain_reply: bool = False,
        update_chain: bool = False,
        priority: str = "high",
    ):
        assert self.cfg.forum_chat_id is not None
        thread_id, kind, info = await self._resolve_forum_dest(conv_id)
        reply_to = (
            self._chain_last_msg.get((conv_id, thread_id)) if use_chain_reply else None
        )
        try:
            sent = await self._send_msg_safe(
                self.cfg.forum_chat_id,
                text,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
                message_thread_id=thread_id,
                reply_to_message_id=reply_to,
                priority=priority,
            )
        except TelegramBadRequest as exc:
            if _is_topic_gone_error(exc) and kind in {"window", "chat"}:
                stale_tid = thread_id
                # Topic was manually deleted — recreate it (unless another task already did) and retry once
                async with self._topic_lock:
                    new_info = None
                    if kind == "chat":
                        cur = self.state.chat_topics.get(conv_id)
                        if cur and cur.get("thread_id") and int(cur["thread_id"]) != stale_tid:
                            new_info = cur
                        else:
                            prev = self.state.chat_topics.pop(conv_id, {})
                            self._cleanup_conv_runtime_state(conv_id, stale_tid)
                            wkey = str(prev.get("window_key") or self.state.conv_window_map.get(conv_id) or "")
                            style = self.state.get_window_style(wkey)
                            meta = await asyncio.to_thread(self.watcher.get_conversation_meta, conv_id)
                            new_info = await self._create_chat_topic_locked(
                                conv_id, wkey, style, meta, notify_window=False
                            )
                    else:
                        wkey = self.state.conv_window_map.get(conv_id)
                        cur_w = self.state.window_topics.get(wkey) if wkey else None
                        if cur_w and cur_w.get("thread_id") and int(cur_w["thread_id"]) != stale_tid:
                            new_info = cur_w
                        else:
                            if stale_tid is not None:
                                self._reopen_cooldown_until.pop(stale_tid, None)
                                self._topic_style_edit_skip = {
                                    k for k in self._topic_style_edit_skip if k[0] != stale_tid
                                }
                            windows, _ = await self._list_windows_checked()
                            target = next((w for w in windows if _window_key(w) == wkey), None)
                            if target:
                                new_info = await self._create_window_topic(target)
                    if new_info:
                        thread_id = int(new_info["thread_id"])
                        sent = await self._send_msg_safe(
                            self.cfg.forum_chat_id,
                            text,
                            parse_mode=parse_mode,
                            reply_markup=reply_markup,
                            message_thread_id=thread_id,
                        )
                    else:
                        return None
            else:
                raise
        if sent and update_chain:
            self._chain_last_msg[(conv_id, thread_id)] = sent.message_id
        return sent

    async def _send_file_to_forum(self, conv_id: str, file_path, caption: str = "") -> None:
        assert self.cfg.forum_chat_id is not None
        thread_id, _, _ = await self._resolve_forum_dest(conv_id)
        await self.handlers._send_file_to_chat(
            self.cfg.forum_chat_id,
            file_path,
            caption=caption,
            message_thread_id=thread_id,
        )

    async def _current_window_badge(self) -> str:
        windows = await self.ide.list_windows()
        target = self.ide.resolve_target_window(
            windows, self.state.target_window_title, self.state.target_window_index
        )
        if not target:
            return ""
        wk = _window_key(target)
        active_keys = list({_window_key(w) for w in windows} | set(self.state.window_topics.keys()))
        style, changed = self.state.ensure_window_style(wk, active_keys=active_keys)
        if changed:
            await self._save_state_async()
        base = target.project_name if target.project_name else f"🪟 {target.title}"
        return format_window_badge(style, base)

    async def _handle_subagent_started(self, ev: WatchEvent) -> None:
        if not self.cfg.forum_chat_id or not _is_safe_conv_id(ev.subagent_id):
            return
        if ev.subagent_id in self.state.subagent_topics:
            return
        if ev.subagent_id in self.state.chat_topics:
            log.warning(
                "Ignoring subagent_started for existing chat topic %s",
                _safe_log_str(ev.subagent_id, max_len=64),
            )
            return
        meta = await asyncio.to_thread(self.watcher.get_conversation_meta, ev.subagent_id)
        if not self._validate_subagent_meta(ev.subagent_id, ev.parent_conv_id, meta):
            return
        parent_tid, parent_kind, parent_info = await self._resolve_forum_dest(ev.parent_conv_id)
        async with self._topic_lock:
            await self._ensure_topic_icons_loaded()
            await self._create_subagent_topic_locked(
                ev.subagent_id,
                ev.subagent_role or "Subagent",
                ev.parent_conv_id,
                parent_tid=parent_tid,
                parent_kind=parent_kind,
                parent_info=parent_info,
                meta=meta,
            )

    async def _handle_subagent_finished(self, ev: WatchEvent) -> None:
        if not self.cfg.forum_chat_id or not ev.subagent_id:
            return
        sinfo = self.state.subagent_topics.pop(ev.subagent_id, None)
        if not sinfo:
            return
        tid = int(sinfo["thread_id"])
        parent_id = str(sinfo.get("parent_conv_id") or ev.parent_conv_id or "")
        role = str(sinfo.get("role") or ev.subagent_role or "Subagent")
        color_emoji = str(sinfo.get("color_emoji") or "")
        if not color_emoji and sinfo.get("window_key"):
            st = self.state.get_window_style(str(sinfo["window_key"]))
            if st:
                color_emoji = st.color_emoji
        prefix = f"{color_emoji} " if color_emoji else ""

        # Clean up in-memory chain maps for this subagent
        self._cleanup_conv_runtime_state(ev.subagent_id, tid)
        await self._save_state_async()

        # Notify parent topic briefly before deleting the subagent topic
        if parent_id:
            parent_tid, _, _ = await self._resolve_forum_dest(parent_id)
            summary = ""
            if ev.text:
                short = ev.text.strip().replace("\n", " ")[:240]
                summary = f"\n{mdv2_italic(short)}"
            try:
                await self._send_msg_safe(
                    self.cfg.forum_chat_id,
                    f"{escape_mdv2(prefix)}✅ Субагент {mdv2_bold(role)} завершил работу \\(топик удалён\\)\\.{summary}",
                    parse_mode="MarkdownV2",
                    message_thread_id=parent_tid,
                    priority="low",
                )
            except Exception:
                pass

        if self._in_forum_flood_cooldown() or not self._try_acquire_forum_slot("high"):
            self._enqueue_deferred_topic_delete(tid)
            log.warning(
                "Deferred deletion of subagent topic thread_id=%s (%s) due to flood cooldown/rate limit",
                tid,
                role,
            )
            return
        try:
            await self.bot.delete_forum_topic(
                chat_id=self.cfg.forum_chat_id,
                message_thread_id=tid,
            )
            log.info("Deleted subagent topic thread_id=%s (%s)", tid, role)
        except TelegramRetryAfter as exc:
            self._record_forum_flood(exc, f"delete_subagent_topic {tid}")
            self._enqueue_deferred_topic_delete(tid)
        except TelegramBadRequest as exc:
            if _is_topic_gone_error(exc):
                return
            log.warning("Failed deleting subagent topic %s: %s", tid, exc)
        except Exception:
            log.exception("Failed deleting subagent topic %s", tid)

    async def on_watch_event(self, ev: WatchEvent) -> None:
        # ---- Subagent topic lifecycle (forum mode) ----
        if ev.kind == "subagent_started":
            await self._handle_subagent_started(ev)
            return
        if ev.kind == "subagent_finished":
            await self._handle_subagent_finished(ev)
            return

        # ---- Forum mode routing ----
        if self.cfg.forum_chat_id:
            if ev.kind == "progress":
                # In forum mode we use linked per-step cards (step_card) instead of a single spoiler blob
                return

            if ev.kind == "checklist" and ev.checklist_steps:
                thread_id, _, _ = await self._resolve_forum_dest(ev.conversation_id)
                await self._upsert_checklist_message(
                    self.cfg.forum_chat_id,
                    ev.conversation_id,
                    thread_id,
                    ev.text,
                    ev.checklist_steps,
                    ev.is_final,
                    is_forum=True,
                )
                return

            if ev.kind == "step_card":
                if not self.state.show_progress or not ev.text.strip():
                    return
                if not self._allow_step_card_now():
                    if ev.is_final:
                        self._step_card_msg.pop(ev.step_id, None)
                        self._step_card_last_edit.pop(ev.step_id, None)
                    return
                existing_mid = self._step_card_msg.get(ev.step_id)
                now = time.monotonic()
                if existing_mid is not None:
                    last_ts = self._step_card_last_edit.get(ev.step_id, 0.0)
                    if not ev.is_final and (now - last_ts) < _FORUM_STEP_CARD_MIN_INTERVAL_SEC:
                        return
                    status = await self._edit_msg_result(
                        self.cfg.forum_chat_id,
                        existing_mid,
                        ev.text,
                        parse_mode="MarkdownV2",
                        priority="low",
                    )
                    if status == "ok":
                        self._step_card_last_edit[ev.step_id] = now
                        self._forum_last_step_card_at = now
                        if ev.is_final:
                            self._step_card_msg.pop(ev.step_id, None)
                            self._step_card_last_edit.pop(ev.step_id, None)
                        return
                    if status == "deferred":
                        if ev.is_final:
                            self._step_card_msg.pop(ev.step_id, None)
                            self._step_card_last_edit.pop(ev.step_id, None)
                        return
                    # Message was deleted — recreate below
                    self._step_card_msg.pop(ev.step_id, None)

                sent = await self._send_to_forum(
                    ev.conversation_id,
                    ev.text,
                    parse_mode="MarkdownV2",
                    use_chain_reply=True,
                    update_chain=True,
                    priority="low",
                )
                if sent:
                    self._forum_last_step_card_at = now
                    self._step_card_msg[ev.step_id] = sent.message_id
                    self._step_card_last_edit[ev.step_id] = now
                    actual_tid = getattr(sent, "message_thread_id", None)
                    if actual_tid is None:
                        actual_tid, _, _ = await self._resolve_forum_dest(ev.conversation_id)
                    ids = self._chain_msg_ids.setdefault((ev.conversation_id, actual_tid), [])
                    if sent.message_id not in ids:
                        ids.append(sent.message_id)
                        if len(ids) > 100:
                            del ids[:-100]
                    self._prune_bounded_dict(self._step_card_msg, 500)
                    self._prune_bounded_dict(self._step_card_last_edit, 500)
                    self._prune_bounded_dict(self._chain_msg_ids, 200)
                    self._prune_bounded_dict(self._chain_last_msg, 200)
                    self._prune_bounded_dict(self._turn_user_msg_id, 200)
                if ev.is_final:
                    self._step_card_msg.pop(ev.step_id, None)
                    self._step_card_last_edit.pop(ev.step_id, None)
                return

            if ev.kind == "user_message":
                thread_id, _, _ = await self._resolve_forum_dest(ev.conversation_id)
                if self.state.consume_if_tg_forwarded(ev.text, thread_id=thread_id):
                    return
                self._chain_last_msg.pop((ev.conversation_id, thread_id), None)
                chunks = split_text(ev.text, limit=3400)
                if len(chunks) > _MAX_CHUNKS_PER_EVENT:
                    omitted = len(chunks) - _MAX_CHUNKS_PER_EVENT
                    chunks = chunks[:_MAX_CHUNKS_PER_EVENT]
                    chunks[-1] = chunks[-1][:3300] + f"\n\n… (обрезано, пропущено частей: {omitted})"
                last_sent = None
                for chunk in chunks:
                    quoted = mdv2_blockquote(chunk)
                    sent = await self._send_to_forum(
                        ev.conversation_id,
                        quoted,
                        parse_mode="MarkdownV2",
                        use_chain_reply=False,
                        update_chain=True,
                    )
                    if not sent:
                        break
                    last_sent = sent
                if last_sent:
                    self._turn_user_msg_id[(ev.conversation_id, thread_id)] = last_sent.message_id
                    self._prune_bounded_dict(self._turn_user_msg_id, 200)
                    self._prune_bounded_dict(self._chain_last_msg, 200)
                return

            if ev.kind == "assistant_message":
                thread_id, _, _ = await self._resolve_forum_dest(ev.conversation_id)
                chain_key = (ev.conversation_id, thread_id)
                is_final_reply = bool(ev.is_final)

                user_reply_id = self._turn_user_msg_id.pop(chain_key, None) if is_final_reply else self._turn_user_msg_id.get(chain_key)
                chain_ids = self._chain_msg_ids.pop(chain_key, []) if is_final_reply else []
                if is_final_reply:
                    # Reset per-step message refs only when the turn is actually complete
                    for k in [k for k in self._step_card_msg if k.startswith(f"{ev.conversation_id}:")]:
                        self._step_card_msg.pop(k, None)
                        self._step_card_last_edit.pop(k, None)
                    self._chain_last_msg.pop(chain_key, None)

                # Send reply (replying to user's prompt on final reply instead of a soon-deleted step card)
                formatted = _format_assistant_chunks(ev.text)
                for i, (payload, pmode) in enumerate(formatted):
                    reply_to = user_reply_id if (i == 0 and is_final_reply) else None
                    sent = None
                    try:
                        sent = await self._send_msg_safe(
                            self.cfg.forum_chat_id,
                            payload,
                            parse_mode=pmode,
                            message_thread_id=thread_id,
                            reply_to_message_id=reply_to,
                        )
                    except TelegramBadRequest as exc:
                        if _is_topic_gone_error(exc):
                            sent = await self._send_to_forum(
                                ev.conversation_id, payload, parse_mode=pmode
                            )
                        else:
                            log.warning("Failed sending assistant reply: %s", exc)
                            break
                    if not sent:
                        break

                # Delete the step-card message chain that belonged to this final reply
                if chain_ids:
                    await self._delete_chain_messages_safe(self.cfg.forum_chat_id, chain_ids)
                return

            if ev.kind == "question" and ev.question is not None:
                q = ev.question
                conv_title = await asyncio.to_thread(self.watcher.get_conversation_title, ev.conversation_id)
                self.state.pending_questions[q.qid] = q
                await self._save_state_async()
                text = format_question_text(q, conv_title)
                kb = build_question_keyboard(q)
                sent = await self._send_to_forum(
                    ev.conversation_id, text, parse_mode="MarkdownV2", reply_markup=kb
                )
                if sent:
                    q.chat_id = sent.chat.id
                    q.message_id = sent.message_id
                    await self._save_state_async()
                return

            if ev.kind == "file_changes" and ev.changes is not None:
                ch = ev.changes
                self.state.pending_changes[ch.cid] = ch
                await self._save_state_async()
                text = format_changes_card(ch)
                kb = build_changes_keyboard(ch)
                await self._send_to_forum(
                    ev.conversation_id, text, parse_mode="MarkdownV2", reply_markup=kb
                )
                return

            if ev.kind == "attachment" and ev.file_path is not None:
                fp = ev.file_path
                self.state.record_attachment(str(fp))
                caption = f"{'🖼' if is_image_path(fp) else '📎'} {fp.name}"
                try:
                    await self._send_file_to_forum(ev.conversation_id, fp, caption=caption)
                except Exception:
                    log.exception("Failed sending attachment %s to forum", fp)
                return

        # ---- Private DM mode (when FORUM_CHAT_ID is not configured) ----
        if ev.kind == "step_card":
            return

        chat_ids = self._target_chat_ids()
        if not chat_ids:
            return

        conv_title = await asyncio.to_thread(self.watcher.get_conversation_title, ev.conversation_id)
        badge = await self._current_window_badge()
        header_parts = [p for p in (badge, conv_title) if p]
        header = " | ".join(header_parts)

        if ev.kind == "user_message":
            if self.state.consume_if_tg_forwarded(ev.text):
                return
            chunks = split_text(ev.text, limit=3400)
            if len(chunks) > _MAX_CHUNKS_PER_EVENT:
                omitted = len(chunks) - _MAX_CHUNKS_PER_EVENT
                chunks = chunks[:_MAX_CHUNKS_PER_EVENT]
                chunks[-1] = chunks[-1][:3300] + f"\n\n… (обрезано, пропущено частей: {omitted})"
            for chat_id in chat_ids:
                for chunk in chunks:
                    try:
                        quoted = mdv2_blockquote(chunk)
                        sent = await self._send_msg_safe(chat_id, quoted, parse_mode="MarkdownV2")
                        if not sent:
                            break
                        self.handlers.track_sent(chat_id, sent.message_id)
                    except Exception:
                        log.exception("Failed sending user quote to %s", chat_id)
                        break

        elif ev.kind == "checklist" and ev.checklist_steps:
            for chat_id in chat_ids:
                try:
                    await self._upsert_checklist_message(
                        chat_id,
                        ev.conversation_id,
                        None,
                        ev.text,
                        ev.checklist_steps,
                        ev.is_final,
                        is_forum=False,
                    )
                except Exception:
                    log.exception("Failed upserting checklist message to %s", chat_id)

        elif ev.kind == "progress":
            if not self.state.show_progress or not ev.text.strip():
                return
            icon = "✅" if ev.is_final else "⏳"
            label = "Шаги" if ev.is_final else "Выполняю шаги"
            header_part = f" · {escape_mdv2(header)}" if header else ""
            title_line = f"{icon} {mdv2_bold(label)} {mdv2_italic(f'({max(1, ev.step_count)})')}{header_part}"
            body = ev.text
            max_bq_budget = 3950 - utf16_len(title_line) - 4
            lines = body.split("\n")
            if len(lines) > 1:
                line_costs = [utf16_len(escape_mdv2(ln)) + 2 for ln in lines]
                total_cost = sum(line_costs) + 4
                if total_cost > max_bq_budget:
                    ellipsis_cost = utf16_len(escape_mdv2("…")) + 2
                    drop_idx = 0
                    while drop_idx < len(lines) - 1 and (total_cost + ellipsis_cost) > max_bq_budget:
                        total_cost -= line_costs[drop_idx]
                        drop_idx += 1
                    if drop_idx > 0:
                        body = "…\n" + "\n".join(lines[drop_idx:])
            bq = mdv2_expandable_blockquote(body)
            if utf16_len(title_line) + utf16_len(bq) + 4 > 3950:
                bq = mdv2_expandable_blockquote(body[-2600:])
            if utf16_len(title_line) + utf16_len(bq) + 4 > 3950:
                safe_tail_len = max(200, (max_bq_budget - 10) // 2)
                bq = mdv2_expandable_blockquote(body[-safe_tail_len:])
            mdv2_text = f"{title_line}\n{bq}"

            now = time.monotonic()
            for chat_id in chat_ids:
                pkey = (chat_id, ev.conversation_id, ev.turn_id or "default")
                msg_id = self._progress_messages.get(pkey)
                if msg_id is not None:
                    last_ts = self._progress_last_edit.get(pkey, 0.0)
                    if not ev.is_final and (now - last_ts) < 0.9:
                        continue
                    ok = await self._edit_msg_safe(chat_id, msg_id, mdv2_text, parse_mode="MarkdownV2")
                    if ok:
                        self._progress_last_edit[pkey] = now
                        self._prune_bounded_dict(self._progress_last_edit, 500)
                    else:
                        self._progress_messages.pop(pkey, None)
                        sent = await self._send_msg_safe(chat_id, mdv2_text, parse_mode="MarkdownV2")
                        if sent:
                            self.handlers.track_sent(chat_id, sent.message_id)
                            if not ev.is_final:
                                self._progress_messages[pkey] = sent.message_id
                                self._progress_last_edit[pkey] = now
                                self._prune_bounded_dict(self._progress_messages, 500)
                                self._prune_bounded_dict(self._progress_last_edit, 500)
                else:
                    sent = await self._send_msg_safe(chat_id, mdv2_text, parse_mode="MarkdownV2")
                    if sent:
                        self.handlers.track_sent(chat_id, sent.message_id)
                        if not ev.is_final:
                            self._progress_messages[pkey] = sent.message_id
                            self._progress_last_edit[pkey] = now
                            self._prune_bounded_dict(self._progress_messages, 500)
                            self._prune_bounded_dict(self._progress_last_edit, 500)
                if ev.is_final:
                    self._progress_messages.pop(pkey, None)
                    self._progress_last_edit.pop(pkey, None)

        elif ev.kind == "assistant_message":
            hdr = f"🤖 [{header}]\n\n" if header else "🤖\n\n"
            formatted = _format_assistant_chunks(ev.text, header_prefix=hdr)
            for chat_id in chat_ids:
                for payload, pmode in formatted:
                    try:
                        sent = await self._send_msg_safe(chat_id, payload, parse_mode=pmode)
                        if not sent:
                            break
                        self.handlers.track_sent(chat_id, sent.message_id)
                    except Exception:
                        log.exception("Failed sending assistant message to %s", chat_id)
                        break

        elif ev.kind == "question" and ev.question is not None:
            q = ev.question
            self.state.pending_questions[q.qid] = q
            await self._save_state_async()
            text = format_question_text(q, conv_title)
            kb = build_question_keyboard(q)
            for chat_id in chat_ids:
                try:
                    sent = await self._send_msg_safe(
                        chat_id, text, parse_mode="MarkdownV2", reply_markup=kb
                    )
                    if sent:
                        self.handlers.track_sent(chat_id, sent.message_id, save=False)
                        q.chat_id = sent.chat.id
                        q.message_id = sent.message_id
                        await self._save_state_async()
                except Exception:
                    log.exception("Failed sending question to %s", chat_id)

        elif ev.kind == "file_changes" and ev.changes is not None:
            ch = ev.changes
            self.state.pending_changes[ch.cid] = ch
            await self._save_state_async()
            text = format_changes_card(ch)
            kb = build_changes_keyboard(ch)
            for chat_id in chat_ids:
                try:
                    sent = await self._send_msg_safe(
                        chat_id, text, parse_mode="MarkdownV2", reply_markup=kb
                    )
                    if sent:
                        self.handlers.track_sent(chat_id, sent.message_id)
                except Exception:
                    log.exception("Failed sending file changes card to %s", chat_id)

        elif ev.kind == "attachment" and ev.file_path is not None:
            fp = ev.file_path
            self.state.record_attachment(str(fp))
            caption = f"📎 {fp.name}" + (f"\n{header}" if header else "")
            if is_image_path(fp):
                caption = f"🖼 {fp.name}" + (f"\n{header}" if header else "")
            for chat_id in chat_ids:
                try:
                    await self.handlers._send_file_to_chat(chat_id, fp, caption=caption)
                except Exception:
                    log.exception("Failed sending attachment %s to %s", fp, chat_id)

    async def on_hook_event(self, payload: dict) -> None:
        if not isinstance(payload, dict):
            return
        raw_event: Any = None
        for key in ("hookEventName", "event", "hook_event_name", "event_name"):
            val = payload.get(key)
            if val is not None and val != "":
                raw_event = val
                break
        if not isinstance(raw_event, str):
            log.debug("Ignoring hook event with invalid event name type: %s", type(raw_event).__name__)
            return
        event_name = raw_event.strip()
        if not event_name or event_name not in _KNOWN_HOOK_EVENTS:
            log.debug("Ignoring unknown hook event: %s", _safe_log_str(event_name, max_len=64))
            return
        safe_event = _safe_log_str(event_name, max_len=64)
        log.debug("Received hook event: %s", safe_event)
        reason = f"hook:{safe_event}"
        self.watcher.trigger_poll(reason)
        if event_name in _TOPIC_SYNC_HOOK_EVENTS:
            self.trigger_topic_sync(reason)

    async def _topic_sync_loop(self) -> None:
        while not self._stop_bg.is_set():
            last_at = getattr(self, "_last_topic_sync_at", None)
            if last_at is not None:
                elapsed = time.monotonic() - last_at
                if elapsed < _TOPIC_SYNC_MIN_INTERVAL_SEC:
                    try:
                        await asyncio.wait_for(
                            self._stop_bg.wait(),
                            timeout=_TOPIC_SYNC_MIN_INTERVAL_SEC - elapsed,
                        )
                        break
                    except asyncio.TimeoutError:
                        pass
            self._topic_sync_event.clear()
            self._last_topic_sync_at = time.monotonic()
            try:
                await self.sync_window_topics()
            except Exception:
                log.exception("Error syncing forum window topics")
            if self._stop_bg.is_set():
                break
            if self._topic_sync_event.is_set():
                try:
                    await asyncio.wait_for(
                        self._stop_bg.wait(),
                        timeout=_TOPIC_SYNC_MIN_INTERVAL_SEC,
                    )
                    break
                except asyncio.TimeoutError:
                    continue
            now_mono = time.monotonic()
            if now_mono < self._forum_flood_until:
                timeout = min(max(1.0, self._forum_flood_until - now_mono), 30.0)
            elif self._window_missing_ticks or self._chat_inactive_ticks:
                timeout = 1.0
            elif self.cfg.realtime_sync_enabled:
                timeout = self.cfg.topic_sync_interval_sec
            else:
                timeout = 5.0
            try:
                await asyncio.wait_for(self._topic_sync_event.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass

    async def run(self) -> None:
        if self.hook_server:
            try:
                await self.hook_server.start()
            except Exception as exc:
                log.warning("Could not start hook server (%s); transcript polling continues", exc)

        bg_tasks: list[asyncio.Task] = []
        if self.cfg.forum_chat_id:
            log.info("Forum mode enabled: chat_id=%s", self.cfg.forum_chat_id)
            try:
                await self.sync_window_topics()
            except Exception:
                log.exception("Initial forum topic sync failed")
            bg_tasks.append(asyncio.create_task(self._topic_sync_loop(), name="topic-sync"))

        fallback_poll = (
            self.cfg.poll_fallback_interval_sec
            if self.cfg.realtime_sync_enabled
            else self.cfg.poll_interval_sec
        )
        watcher_task = asyncio.create_task(
            self.watcher.run(fallback_interval_sec=fallback_poll),
            name="transcript-watcher",
        )
        bg_tasks.append(watcher_task)

        if self.realtime_sync:
            log.info(
                "Realtime sync enabled (debounce=%dms, poll_fallback=%.1fs, topic_fallback=%.1fs)",
                self.cfg.realtime_debounce_ms,
                self.cfg.poll_fallback_interval_sec,
                self.cfg.topic_sync_interval_sec,
            )
            bg_tasks.append(asyncio.create_task(self.realtime_sync.run(), name="realtime-sync"))

        try:
            await self.bot.set_my_commands(
                [
                    BotCommand(command="panel", description="🎛 Живой пульт управления IDE"),
                    BotCommand(command="windows", description="🪟 Окна IDE и топики проектов"),
                    BotCommand(command="chats", description="💬 Чаты текущего окна / топики"),
                    BotCommand(command="sync_topics", description="🗂 Синхронизировать топики окон и чатов"),
                    BotCommand(command="new_chat", description="✨ Новый чат в окне"),
                    BotCommand(command="stop", description="⏹ Остановить генерацию / Esc"),
                    BotCommand(command="model", description="🧠 Сменить модель в IDE"),
                    BotCommand(command="mode", description="⚡ Режим разрешений (Turbo/Auto/Ask)"),
                    BotCommand(command="quota", description="📈 Квоты моделей и контекст чата"),
                    BotCommand(command="open", description="📂 Открыть проект / папку"),
                    BotCommand(command="new_window", description="➕ Новое окно IDE"),
                    BotCommand(command="files", description="📎 Последние вложения"),
                    BotCommand(command="draft", description="📝 Вставить текст без отправки (в топике)"),
                    BotCommand(command="clear", description="🧹 Очистить личный чат бота"),
                    BotCommand(command="settings", description="⚙️ Настройки"),
                    BotCommand(command="help", description="❓ Справка"),
                ]
            )
        except Exception as exc:
            log.warning("Could not set bot commands menu: %s", exc)
        log.info("Starting Telegram bot polling...")
        loop = asyncio.get_running_loop()
        installed_sigterm = False

        def _handle_sigterm() -> None:
            log.info("Received SIGTERM; shutting down gracefully...")
            asyncio.create_task(self.dp.stop_polling())

        try:
            loop.add_signal_handler(signal.SIGTERM, _handle_sigterm)
            installed_sigterm = True
        except (NotImplementedError, RuntimeError, ValueError):
            pass

        try:
            await self.dp.start_polling(self.bot, backoff_config=_POLLING_BACKOFF_CONFIG)
        finally:
            if installed_sigterm:
                try:
                    loop.remove_signal_handler(signal.SIGTERM)
                except Exception:
                    pass
            self._stop_bg.set()
            self._topic_sync_event.set()
            self.watcher.stop()
            if self.realtime_sync:
                self.realtime_sync.stop()
            for t in bg_tasks:
                t.cancel()
            for t in bg_tasks:
                try:
                    await t
                except asyncio.CancelledError:
                    pass
            if self.realtime_sync:
                try:
                    await self.realtime_sync.close()
                except Exception:
                    log.exception("Error closing realtime sync")
            if self.hook_server:
                try:
                    await self.hook_server.stop()
                except Exception:
                    log.exception("Error stopping hook server")
            try:
                await self.bot.session.close()
            except Exception:
                log.debug("Error closing bot session", exc_info=True)


def main() -> None:
    cfg = load_config()
    for env_key in (
        "TELEGRAM_BOT_TOKEN",
        "HOOK_SERVER_TOKEN",
        "ALLOWED_USER_IDS",
        "FORUM_CHAT_ID",
    ):
        os.environ.pop(env_key, None)
    app = BridgeApp(cfg=cfg)
    asyncio.run(app.run())


if __name__ == "__main__":
    main()
