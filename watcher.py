from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
import stat
import threading
import time
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import unquote, urlparse

from config import Config
from formatting import (
    SKIP_ARTIFACT_NAMES,
    SKIP_ARTIFACT_SUFFIXES,
    checklist_all_terminal,
    escape_mdv2,
    extract_user_request_text,
    extract_user_request_title,
    format_checklist_mdv2,
    mdv2_bold,
    mdv2_expandable_blockquote,
    parse_update_steps_arg,
    utf16_len,
)
from state import BridgeState, PendingChanges, PendingQuestion

log = logging.getLogger(__name__)

_SAFE_CONV_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_SKIP_ARTIFACT_NAMES_FOLD = frozenset(n.casefold() for n in SKIP_ARTIFACT_NAMES)
_SKIP_ARTIFACT_SUFFIXES_FOLD = tuple(s.casefold() for s in SKIP_ARTIFACT_SUFFIXES)
_SKIP_TOP_DIRS_FOLD = frozenset({".system_generated", "scratch"})
_TEMP_MEDIA_DIR_FOLD = ".tempmediastorage"

_SUBAGENT_CREATED_MARKER = "Created the following subagent:"
_SUBAGENT_CONVID_RE = re.compile(r'"conversationId"\s*:\s*"([0-9a-fA-F-]{8,128})"')
_EDIT_PREFIX_RE = re.compile(r"(?:Applied \d+ edits?|Made \d+ replacements?)\b")
_EDIT_SUFFIX_RE = re.compile(r"\s*\(\+(\d+)/-(\d+)\s+lines?\)")
_EDIT_PREP_RE = re.compile(r"\s+(?:in|to)\s+")
_PBTXT_QUOTED_STR_RE = re.compile(r'"(?:\\.|[^"\\])*"')
_ARCHIVED_PBTXT_RE = re.compile(r"\barchived\s*:\s*true\b")
_UNSAFE_UI_CHARS_RE = re.compile(
    r"[\x00-\x08\x0b-\x1f\x7f\u200e\u200f\u202a-\u202e\u2066-\u2069]"
)

_SQLITE_IN_CHUNK_SIZE = 500
_MAX_TRANSCRIPT_CHUNK_BYTES = 4 * 1024 * 1024  # 4 MB per poll pass per transcript
_MAX_REVERSE_TAIL_BYTES = 32 * 1024 * 1024  # 32 MB cap when tail-reading large transcripts
_MAX_ARTIFACT_SCAN_MIN_AGE_SEC = 0.15
_MAX_FULL_STEP_CACHE_FILES = 50
_MAX_PBTXT_BYTES = 64 * 1024
_MAX_ARCHIVED_CACHE_ENTRIES = 2000
_MAX_QUESTION_OPTIONS = 20
_MAX_OPTION_TEXT_LEN = 1000
_MAX_QUESTION_TEXT_LEN = 4000
_MAX_LINK_URL_LEN = 4096
_MAX_EDIT_LINE_LEN = 4096
_MAX_SUBAGENT_SEARCH_WINDOW = 4096
_TRANSCRIPT_REL_SUFFIX = (".system_generated", "logs", "transcript.jsonl")
_TRANSCRIPT_FULL_REL_SUFFIX = (".system_generated", "logs", "transcript_full.jsonl")

_FULL_STEP_CACHE_LOCK = threading.Lock()
_FULL_STEP_INDEX_CACHE: dict[str, dict[str, Any]] = {}


class _DeferEntry(Exception):
    """Internal control-flow signal to defer advancing offset while transcript_full.jsonl catches up."""


@dataclass
class ConversationInfo:
    conv_id: str
    title: str
    mtime: float
    transcript_path: Path


@dataclass
class ConversationMeta:
    conv_id: str
    title: str
    workspace_path: str | None
    status: str
    not_fully_idle: bool
    non_top_level: bool
    parent_conversation_id: str
    spawner_conversation_id: str
    agent_name: str
    killed: bool
    step_count: int
    archived: bool = False

    @property
    def is_running(self) -> bool:
        return self.status == "CASCADE_RUN_STATUS_RUNNING" or self.not_fully_idle


def _is_within_dir(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _is_safe_conv_id(conv_id: str) -> bool:
    if not isinstance(conv_id, str) or not conv_id:
        return False
    if "\x00" in conv_id or "/" in conv_id or "\\" in conv_id or ".." in conv_id:
        return False
    return bool(_SAFE_CONV_ID_RE.match(conv_id))


def _sanitize_question_text(text: Any, max_len: int) -> str:
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    s = _UNSAFE_UI_CHARS_RE.sub("", raw).strip()
    if len(s) > max_len:
        s = s[: max(1, max_len - 1)].rstrip() + "…"
    return s


def _match_fence_open_str(line: str) -> tuple[str, int] | None:
    i = 0
    n = len(line)
    while i < n and i < 3 and line[i] in (" ", "\t"):
        i += 1
    if i >= n or line[i] not in ("`", "~"):
        return None
    ch = line[i]
    j = i
    while j < n and line[j] == ch:
        j += 1
    run_len = j - i
    if run_len >= 3:
        return ch, run_len
    return None


def _is_fence_close_str(line: str, fence_char: str, fence_len: int) -> bool:
    i = 0
    n = len(line)
    while i < n and i < 3 and line[i] in (" ", "\t"):
        i += 1
    j = i
    while j < n and line[j] == fence_char:
        j += 1
    if (j - i) < fence_len:
        return False
    return not line[j:].strip(" \t")


def _strip_inline_code_linear(line: str) -> str:
    if "`" not in line:
        return line
    n = len(line)
    runs: list[tuple[int, int]] = []
    by_len: dict[int, list[int]] = {}
    i = 0
    while i < n:
        start = line.find("`", i)
        if start == -1:
            break
        end = start + 1
        while end < n and line[end] == "`":
            end += 1
        r_idx = len(runs)
        runs.append((start, end))
        by_len.setdefault(end - start, []).append(r_idx)
        i = end
    if len(runs) < 2:
        return line
    out: list[str] = []
    ptr_by_len: dict[int, int] = {}
    cursor = 0
    r = 0
    num_runs = len(runs)
    while r < num_runs:
        s, e = runs[r]
        run_len = e - s
        positions = by_len[run_len]
        p = ptr_by_len.get(run_len, 0)
        while p < len(positions) and positions[p] <= r:
            p += 1
        ptr_by_len[run_len] = p
        if p < len(positions):
            close_r = positions[p]
            out.append(line[cursor:s])
            cursor = runs[close_r][1]
            r = close_r + 1
            ptr_by_len[run_len] = p + 1
        else:
            r += 1
    if cursor == 0:
        return line
    out.append(line[cursor:])
    return "".join(out)


def _iter_markdown_links(text: str) -> list[str]:
    links: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        open_br = text.find("[", pos)
        if open_br == -1:
            break
        mid = text.find("]", open_br + 1)
        if mid == -1:
            break
        if mid + 1 >= n or text[mid + 1] != "(":
            pos = mid + 1
            continue
        url_start = mid + 2
        if url_start >= n:
            break
        if text.startswith("file://", url_start):
            min_len = 8
        elif text[url_start] == "/":
            min_len = 2
        else:
            pos = url_start
            continue
        end = url_start
        while end < n:
            ch = text[end]
            if ch == ")" or ch.isspace():
                break
            end += 1
        url_len = end - url_start
        if end < n and text[end] == ")" and min_len <= url_len <= _MAX_LINK_URL_LEN:
            links.append(text[url_start:end])
        pos = max(end + 1, url_start)
    return links


def _extract_created_subagent_id(content: str) -> str | None:
    idx = content.find(_SUBAGENT_CREATED_MARKER)
    if idx == -1:
        return None
    start = idx + len(_SUBAGENT_CREATED_MARKER)
    window = content[start : start + _MAX_SUBAGENT_SEARCH_WINDOW]
    m = _SUBAGENT_CONVID_RE.search(window)
    if not m:
        return None
    sub_id = m.group(1)
    return sub_id if _is_safe_conv_id(sub_id) else None


def _iter_edit_results(content: str) -> list[tuple[str, int, int]]:
    results: list[tuple[str, int, int]] = []
    if ("Applied " not in content and "Made " not in content) or "(+" not in content:
        return results
    for line in content.splitlines():
        if len(line) > _MAX_EDIT_LINE_LEN:
            continue
        if ("Applied " not in line and "Made " not in line) or "(+" not in line:
            continue
        pos = 0
        line_len = len(line)
        while pos < line_len:
            m_pre = _EDIT_PREFIX_RE.search(line, pos)
            if not m_pre:
                break
            m_suf = _EDIT_SUFFIX_RE.search(line, m_pre.end())
            if not m_suf:
                break
            middle = line[m_pre.end() : m_suf.start()]
            m_prep = _EDIT_PREP_RE.search(middle)
            if m_prep and "(" not in middle[: m_prep.start()]:
                raw_path = middle[m_prep.end() :].strip()
                if raw_path:
                    add_n = _safe_int(m_suf.group(1), 0)
                    rem_n = _safe_int(m_suf.group(2), 0)
                    results.append((raw_path, add_n, rem_n))
            pos = m_suf.end()
    return results


def _iter_json_strings(obj: Any):
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            yield cur
        elif isinstance(cur, dict):
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)


def _iter_bounded_lines(
    f: Any,
    *,
    max_lines: int | None = None,
    max_line_bytes: int = _MAX_TRANSCRIPT_CHUNK_BYTES,
):
    count = 0
    while max_lines is None or count < max_lines:
        raw = f.readline(max_line_bytes + 1)
        if not raw:
            break
        count += 1
        if len(raw) > max_line_bytes and not raw.endswith(b"\n"):
            while True:
                more = f.readline(max_line_bytes)
                if not more or more.endswith(b"\n"):
                    break
            continue
        yield raw


def _iter_lines_reverse_bounded(
    f: Any,
    file_size: int,
    *,
    chunk_size: int = _MAX_TRANSCRIPT_CHUNK_BYTES,
    max_total_bytes: int = _MAX_REVERSE_TAIL_BYTES,
):
    pos = file_size
    carry = b""
    skip_oversized = False
    bytes_read = 0
    while pos > 0 and bytes_read < max_total_bytes:
        read_len = min(chunk_size, pos)
        pos -= read_len
        f.seek(pos)
        chunk = f.read(read_len)
        if not chunk:
            break
        bytes_read += len(chunk)
        data = chunk + carry
        if skip_oversized:
            nl = data.rfind(b"\n")
            if nl == -1:
                carry = b""
                continue
            data = data[:nl]
            skip_oversized = False
        lines = data.split(b"\n")
        if pos > 0:
            head = lines[0]
            rest = lines[1:]
            if len(head) > chunk_size:
                carry = b""
                skip_oversized = True
            else:
                carry = head
        else:
            rest = lines
            carry = b""
        for ln in reversed(rest):
            if ln and len(ln) <= chunk_size:
                yield ln
    if pos == 0 and carry and not skip_oversized and len(carry) <= chunk_size:
        yield carry


def _safe_int(val: Any, default: int = 0) -> int:
    if isinstance(val, bool) or val is None:
        return default
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return default
        try:
            return int(s)
        except ValueError:
            return default
    if isinstance(val, float) and val.is_integer():
        return int(val)
    return default


def _coerce_step_index(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            return int(s)
        except ValueError:
            return None
    return None


def _strip_markdown_code(text: str) -> str:
    """Strip fenced code blocks and inline code spans before scanning for markdown links."""
    out_lines: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if not in_fence:
            fence = _match_fence_open_str(line)
            if fence is not None:
                in_fence = True
                fence_char, fence_len = fence
                continue
            out_lines.append(_strip_inline_code_linear(line))
        elif _is_fence_close_str(line, fence_char, fence_len):
            in_fence = False
            fence_char = ""
            fence_len = 0
    return "\n".join(out_lines)


def _parse_first_workspace_path(raw_uris: str) -> str | None:
    if not raw_uris:
        return None
    try:
        arr = json.loads(raw_uris)
    except Exception:
        return None
    if not isinstance(arr, list):
        return None
    for uri in arr:
        if not isinstance(uri, str) or not uri.strip():
            continue
        s = uri.strip()
        if "\x00" in s:
            continue
        if s.startswith("file://"):
            parsed = urlparse(s)
            if parsed.netloc and parsed.netloc.lower() != "localhost":
                continue
            p = unquote(parsed.path).rstrip("/")
            if p and "\x00" not in p:
                return p
        elif s.startswith("/"):
            return s.rstrip("/")
    return None


@dataclass
class ChatHistoryMessage:
    role: str  # "user" | "assistant"
    text: str
    step_index: int


@dataclass
class WatchEvent:
    kind: str  # "user_message" | "assistant_message" | "progress" | "step_card" | "checklist" | "subagent_started" | "subagent_finished" | "question" | "attachment" | "file_changes"
    conversation_id: str
    text: str = ""
    question: PendingQuestion | None = None
    changes: PendingChanges | None = None
    file_path: Path | None = None
    step_key: str = ""
    turn_id: str = ""
    step_count: int = 0
    is_final: bool = False
    step_id: str = ""
    step_num: int = 0
    is_update: bool = False
    subagent_id: str = ""
    subagent_role: str = ""
    parent_conv_id: str = ""
    checklist_steps: list[dict[str, str]] | None = None


def _unquote_arg(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        s = val.strip()
        if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
            try:
                parsed = json.loads(s)
                if isinstance(parsed, str):
                    return parsed
            except Exception:
                pass
        return s
    return str(val)


def _compact_one_line(text: str, max_len: int = 180) -> str:
    s = re.sub(r"\s+", " ", text).strip()
    if max_len <= 0:
        return ""
    if len(s) <= max_len:
        return s
    if max_len == 1:
        return "…"
    return s[: max_len - 1].rstrip() + "…"


def _format_thinking_line(thinking: str) -> str:
    s = _compact_one_line(thinking, max_len=240)
    return f"💭 {s}" if s else ""


def _format_tool_call_line(tc: dict[str, Any]) -> str:
    name = _compact_one_line(str(tc.get("name") or "tool"), max_len=80)
    raw_args = tc.get("args")
    args = raw_args if isinstance(raw_args, dict) else {}

    if name == "read_file":
        raw_path = _unquote_arg(args.get("Path"))
        label = _compact_one_line(Path(raw_path).name, max_len=80) if raw_path else "файл"
        sl = _compact_one_line(_unquote_arg(args.get("StartLine")), max_len=12)
        el = _compact_one_line(_unquote_arg(args.get("EndLine")), max_len=12)
        rng = f":{sl}-{el}" if (sl and el) else (f":{sl}" if sl else "")
        return f"📖 read_file: {label}{rng}"
    if name == "edit_file":
        raw_path = _unquote_arg(args.get("Path"))
        label = _compact_one_line(Path(raw_path).name, max_len=80) if raw_path else "файл"
        return f"✏️ edit_file: {label}"
    if name == "write_file":
        raw_path = _unquote_arg(args.get("Path"))
        label = _compact_one_line(Path(raw_path).name, max_len=80) if raw_path else "файл"
        return f"📝 write_file: {label}"
    if name == "run_command":
        summary = _compact_one_line(_unquote_arg(args.get("toolSummary")), max_len=80)
        if summary:
            return f"⌨️ {summary}"
        cmd = _compact_one_line(_unquote_arg(args.get("CommandLine")), max_len=70)
        return f"⌨️ run: {cmd}" if cmd else "⌨️ run_command"
    if name == "search_web":
        q = _compact_one_line(_unquote_arg(args.get("query")), max_len=70)
        return f"🌐 search: {q}" if q else "🌐 search_web"
    if name == "manage_task":
        act = _compact_one_line(_unquote_arg(args.get("Action")), max_len=40)
        return f"🗂 task: {act}" if act else "🗂 manage_task"
    if name == "invoke_subagent":
        role = _compact_one_line(
            _unquote_arg(args.get("Role")) or _unquote_arg(args.get("TypeName")),
            max_len=80,
        )
        return f"🤖 subagent: {role}" if role else "🤖 invoke_subagent"
    if name == "ask_question":
        return "❓ ask_question"
    if name == "update_steps":
        steps = parse_update_steps_arg(args.get("steps"))
        if steps:
            done_n = sum(1 for s in steps if s["status"] == "done")
            return f"📋 update_steps ({done_n}/{len(steps)})"
        return "📋 update_steps"
    return f"🔧 {name}"


def _format_generic_result_line(content: str) -> str:
    raw = content.strip()
    if not raw:
        return ""
    lines = [ln for ln in raw.splitlines()]
    # Strip noisy Created At / Completed At headers
    while lines and lines[0].startswith(("Created At:", "Completed At:")):
        lines.pop(0)
    body = "\n".join(lines).strip()
    if not body:
        return ""

    if body.startswith("Showing lines "):
        first = _compact_one_line(body.splitlines()[0], max_len=140)
        return f"↳ {first}"
    if body.startswith("Tool is running as a background task"):
        return "↳ запущена фоновая задача"
    if body.startswith(("Created file.", "Applied ", "Made ")):
        return f"↳ {_compact_one_line(body.splitlines()[0], max_len=140)}"
    m_exit = re.match(r"Command exited with code (\d+)\.", body)
    if m_exit:
        code = int(m_exit.group(1))
        rest = body[m_exit.end() :].strip()
        if "Command output:" in rest:
            rest = rest.split("Command output:", 1)[1].strip()
        snippet = _compact_one_line(rest, max_len=160)
        prefix = "⚠️" if code != 0 else "↳"
        if snippet:
            return f"{prefix} exit {code}: {snippet}"
        return f"{prefix} exit {code}"
    if "Error" in body[:120] or "failed" in body[:120].lower() or "canceled" in body[:120].lower():
        return f"⚠️ {_compact_one_line(body, max_len=170)}"
    return f"↳ {_compact_one_line(body, max_len=160)}"


def _parse_json_list_arg(raw_val: Any) -> list[str]:
    if isinstance(raw_val, list):
        return [str(x) for x in raw_val]
    if isinstance(raw_val, str):
        try:
            parsed = json.loads(raw_val)
            if isinstance(parsed, list):
                return [str(x) for x in parsed]
        except Exception:
            pass
    return []


def _format_step_card_mdv2(
    step_num: int,
    thinking: str,
    tool_lines: list[str],
    result_lines: list[str],
    is_done: bool,
    max_utf16: int = 3900,
) -> str:
    """Format a single planner step card in Telegram MarkdownV2 <= max_utf16 UTF-16 units."""
    icon = "✅" if is_done else "⚡"
    header = f"{icon} {mdv2_bold(f'Шаг {step_num}')}"

    def render(
        think_cap: int,
        tool_cap: int,
        tool_limit: int,
        res_cap: int,
        res_limit: int,
    ) -> str:
        parts: list[str] = [header]
        if thinking and think_cap > 0:
            th_compact = _compact_one_line(thinking, max_len=think_cap)
            if th_compact:
                parts.append(mdv2_expandable_blockquote(f"💭 {th_compact}"))
        if tool_lines and tool_limit > 0 and tool_cap > 0:
            shown_tools = [
                _compact_one_line(str(ln), max_len=tool_cap)
                for ln in tool_lines[:tool_limit]
            ]
            shown_tools = [ln for ln in shown_tools if ln]
            if shown_tools:
                if len(tool_lines) > tool_limit:
                    shown_tools.append(f"… ещё {len(tool_lines) - tool_limit}")
                parts.append("\n".join(escape_mdv2(ln) for ln in shown_tools))
        if result_lines and res_limit > 0 and res_cap > 0:
            shown_res = result_lines[:res_limit]
            res_text = "\n".join(str(ln) for ln in shown_res)
            if len(result_lines) > res_limit:
                res_text += f"\n… ещё {len(result_lines) - res_limit}"
            use_quote = len(res_text) > 180 or len(shown_res) > 2
            if len(res_text) > res_cap:
                res_text = res_text[: max(1, res_cap - 1)].rstrip() + "…"
            if use_quote:
                parts.append(mdv2_expandable_blockquote(res_text))
            else:
                parts.append(escape_mdv2(res_text))
        return "\n".join(parts)

    profiles = (
        (900, 180, 15, 2000, 15),
        (600, 140, 12, 1200, 10),
        (400, 100, 8, 800, 6),
        (200, 80, 5, 400, 4),
        (100, 60, 3, 200, 2),
        (0, 40, 2, 100, 1),
        (0, 30, 1, 0, 0),
    )
    for prof in profiles:
        rendered = render(*prof)
        if utf16_len(rendered) <= max_utf16:
            return rendered
    return header


def _build_progress_text(lines: list[str], max_chars: int = 2900) -> str:
    if not lines:
        return ""
    full = "\n".join(lines)
    if len(full) <= max_chars:
        return full
    kept: list[str] = []
    total = 0
    for ln in reversed(lines):
        add = len(ln) + (1 if kept else 0)
        if total + add > max_chars - 50 and kept:
            break
        kept.append(ln)
        total += add
    kept.reverse()
    skipped = len(lines) - len(kept)
    if skipped > 0:
        return f"… (скрыты ранние строки: {skipped})\n" + "\n".join(kept)
    return "\n".join(kept)[-max_chars:]


def _parse_questions_arg(raw_questions: Any) -> list[dict[str, Any]]:
    if isinstance(raw_questions, str):
        try:
            parsed = json.loads(raw_questions)
        except Exception:
            return []
        if not isinstance(parsed, list):
            return []
        return [q for q in parsed if isinstance(q, dict)]
    if isinstance(raw_questions, list):
        return [q for q in raw_questions if isinstance(q, dict)]
    return []


def _normalize_local_path(uri_or_path: str) -> Path | None:
    if not isinstance(uri_or_path, str) or "\x00" in uri_or_path:
        return None
    s = uri_or_path.strip()
    if not s:
        return None
    if s.startswith("file://"):
        parsed = urlparse(s)
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            return None
        s = unquote(parsed.path)
    if not s or "\x00" in s:
        return None
    try:
        p = Path(s)
        if p.exists() and p.is_file():
            return p
    except (OSError, ValueError):
        return None
    return None


def _resolve_non_strict(raw_path: str) -> str:
    if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path:
        return ""
    try:
        p = Path(raw_path)
        if p.is_absolute():
            return str(p.resolve(strict=False))
        return os.path.normpath(raw_path)
    except (OSError, RuntimeError, ValueError):
        try:
            return os.path.normpath(raw_path)
        except (TypeError, ValueError):
            return ""


def _lookup_full_step(
    full_path: Path,
    step_index: int,
    *,
    brain_root: Path | None = None,
) -> dict[str, Any] | None:
    try:
        if full_path.is_symlink():
            return None
        resolved = full_path.resolve(strict=True)
        if brain_root is not None:
            brain_root_res = brain_root.resolve(strict=True)
            rel = resolved.relative_to(brain_root_res)
            if (
                not _is_within_dir(resolved, brain_root_res)
                or len(rel.parts) != 4
                or not _is_safe_conv_id(rel.parts[0])
                or rel.parts[1:] != _TRANSCRIPT_FULL_REL_SUFFIX
            ):
                return None
        st = resolved.stat()
        if not stat.S_ISREG(st.st_mode):
            return None
    except (OSError, RuntimeError, ValueError):
        return None

    cache_key = str(resolved)
    try:
        with _FULL_STEP_CACHE_LOCK:
            cached = _FULL_STEP_INDEX_CACHE.get(cache_key)
            if (
                cached is None
                or cached["ino"] != st.st_ino
                or st.st_size < cached["scanned_offset"]
            ):
                cached = {
                    "ino": st.st_ino,
                    "size": st.st_size,
                    "scanned_offset": 0,
                    "offsets": {},
                }
                _FULL_STEP_INDEX_CACHE[cache_key] = cached
            else:
                # Refresh insertion order for simple LRU eviction
                _FULL_STEP_INDEX_CACHE.pop(cache_key, None)
                _FULL_STEP_INDEX_CACHE[cache_key] = cached
                cached["size"] = st.st_size
            while len(_FULL_STEP_INDEX_CACHE) > _MAX_FULL_STEP_CACHE_FILES:
                oldest = next(iter(_FULL_STEP_INDEX_CACHE))
                _FULL_STEP_INDEX_CACHE.pop(oldest, None)

            known_offset = cached["offsets"].get(step_index)
            scan_start = cached["scanned_offset"]

        with resolved.open("rb") as f:
            if known_offset is not None:
                f.seek(known_offset)
                raw_line = f.readline(_MAX_TRANSCRIPT_CHUNK_BYTES + 1)
                if raw_line and len(raw_line) <= _MAX_TRANSCRIPT_CHUNK_BYTES:
                    try:
                        entry = json.loads(raw_line.decode("utf-8", errors="replace"))
                        if isinstance(entry, dict) and _coerce_step_index(entry.get("step_index")) == step_index:
                            return entry
                    except Exception:
                        pass

            # Incrementally index new complete lines in bounded chunks
            f.seek(scan_start)
            buf = b""
            buf_offset = scan_start
            read_pos = scan_start
            in_oversized = False
            found_entry: dict[str, Any] | None = None
            new_offsets: dict[int, int] = {}
            new_scanned_offset = scan_start
            while True:
                chunk = f.read(_MAX_TRANSCRIPT_CHUNK_BYTES)
                if not chunk:
                    break
                chunk_start = read_pos
                read_pos += len(chunk)
                if in_oversized:
                    nl = chunk.find(b"\n")
                    if nl == -1:
                        new_scanned_offset = read_pos
                        continue
                    chunk = chunk[nl + 1 :]
                    chunk_start += nl + 1
                    new_scanned_offset = chunk_start
                    in_oversized = False
                    buf = b""
                    buf_offset = chunk_start
                    if not chunk:
                        continue
                if not buf:
                    buf_offset = chunk_start
                data = buf + chunk
                last_nl = data.rfind(b"\n")
                if last_nl == -1:
                    if len(data) > _MAX_TRANSCRIPT_CHUNK_BYTES:
                        buf = b""
                        in_oversized = True
                        new_scanned_offset = read_pos
                    else:
                        buf = data
                    continue
                complete = data[: last_nl + 1]
                rem = data[last_nl + 1 :]
                seg_pos = buf_offset
                for seg in complete.split(b"\n")[:-1]:
                    raw_len = len(seg) + 1
                    if raw_len <= _MAX_TRANSCRIPT_CHUNK_BYTES:
                        line_s = seg.decode("utf-8", errors="replace").strip()
                        if line_s:
                            try:
                                obj = json.loads(line_s)
                            except Exception:
                                obj = None
                            if isinstance(obj, dict):
                                idx = _coerce_step_index(obj.get("step_index"))
                                if idx is not None:
                                    new_offsets[idx] = seg_pos
                                    if idx == step_index:
                                        found_entry = obj
                                        seg_pos += raw_len
                                        break
                    seg_pos += raw_len
                new_scanned_offset = seg_pos
                if found_entry is not None:
                    break
                if len(rem) > _MAX_TRANSCRIPT_CHUNK_BYTES:
                    buf = b""
                    in_oversized = True
                    new_scanned_offset = read_pos
                else:
                    buf = rem
                    buf_offset = seg_pos

        with _FULL_STEP_CACHE_LOCK:
            cur = _FULL_STEP_INDEX_CACHE.get(cache_key)
            if cur is not None and cur["ino"] == st.st_ino:
                cur["offsets"].update(new_offsets)
                if new_scanned_offset > cur["scanned_offset"]:
                    cur["scanned_offset"] = new_scanned_offset
        return found_entry
    except Exception as exc:
        log.warning("Failed reading transcript_full.jsonl: %s", exc)
    return None


def _stat_transcript(path: Path) -> tuple[int, int] | None:
    """Return (st_ino, st_size) for transcript off the event loop."""
    try:
        st = path.stat()
        return (st.st_ino, st.st_size)
    except OSError:
        return None


def _read_transcript_chunk(
    path: Path,
    offset: int,
    max_bytes: int = _MAX_TRANSCRIPT_CHUNK_BYTES,
) -> tuple[int, int, bytes, bool, int | None] | None:
    """Read up to max_bytes from transcript off the event loop.

    Returns (st_ino, st_size, chunk_bytes, hit_cap, skip_to_offset_if_oversized_line)
    or None if file is unreadable.
    """
    try:
        st = path.stat()
    except OSError:
        return None
    if max_bytes <= 0 or st.st_size <= offset:
        return (st.st_ino, st.st_size, b"", False, None)
    try:
        with path.open("rb") as f:
            f.seek(offset)
            chunk = f.read(max_bytes)
            hit_cap = (offset + len(chunk)) < st.st_size
            if hit_cap and b"\n" not in chunk:
                # Single line exceeds max_bytes; scan forward to the next newline to avoid OOM/stall
                skip_pos = offset + len(chunk)
                while True:
                    more = f.read(max_bytes)
                    if not more:
                        return (st.st_ino, st.st_size, b"", False, None)
                    nl = more.find(b"\n")
                    if nl != -1:
                        return (st.st_ino, st.st_size, b"", True, skip_pos + nl + 1)
                    skip_pos += len(more)
            return (st.st_ino, st.st_size, chunk, hit_cap, None)
    except OSError:
        return None


def _has_user_input_json(transcript_path: Path, max_lines: int = 25) -> bool:
    try:
        with transcript_path.open("rb") as f:
            for raw in _iter_bounded_lines(f, max_lines=max_lines):
                if b"USER_INPUT" not in raw:
                    continue
                try:
                    obj = json.loads(raw.decode("utf-8", errors="replace"))
                except Exception:
                    continue
                if isinstance(obj, dict) and obj.get("type") == "USER_INPUT":
                    return True
    except (OSError, ValueError):
        return False
    return False


class TranscriptWatcher:
    MAX_CONSECUTIVE_POLLS = 5
    MAX_EVENT_DISPATCH_RETRIES = 3
    MAX_TRACKED_CONVS = 200
    FULL_STEP_DEFER_SEC = 1.5
    POLL_CAP_BACKOFF_SEC = 0.05

    def __init__(
        self,
        cfg: Config,
        state: BridgeState,
        on_event: Callable[[WatchEvent], Awaitable[None]],
    ) -> None:
        self.cfg = cfg
        self.state = state
        self.on_event = on_event
        self._stop_event = asyncio.Event()
        self._wakeup_event = asyncio.Event()
        self._pending_repoll = False
        self._consecutive_cap_hits = 0
        self._poll_lock = asyncio.Lock()
        self._cache_lock = threading.Lock()
        self._title_cache: dict[str, tuple[int, str]] = {}
        self._archived_cache: OrderedDict[str, tuple[int, int, int, bool]] = OrderedDict()
        self._ann_dir_cache: tuple[int, int, int, Path] | None = None
        # Accumulate edit_file/write_file changes per conversation until final reply of the turn
        self._pending_edits: dict[str, dict[str, dict[str, Any]]] = {}
        self._edit_flush_step: dict[str, int] = {}
        # Accumulate intermediate steps (thinking / tool calls / tool outputs) per turn for collapsible spoilers
        self._turn_steps: dict[str, list[str]] = {}
        self._turn_ids: dict[str, str] = {}
        self._turn_counts: dict[str, int] = {}
        # Per-step card tracking for forum topic step chains
        self._active_step_id: dict[str, str] = {}
        self._step_buffers: dict[str, dict[str, Any]] = {}
        self._turn_step_num: dict[str, int] = {}
        # Pending invoke_subagent calls per parent conversation (FIFO)
        self._pending_subagents: dict[str, list[dict[str, str]]] = {}
        # Rotation tracking, deferral, retries, pre-captured attachment sigs, eviction LRU
        self._transcript_inodes: dict[str, tuple[int, int]] = {}
        self._truncated_defer_since: dict[tuple[str, int], float] = {}
        self._line_retry_counts: dict[tuple[str, int], int] = {}
        self._pending_artifact_sigs: dict[str, str] = {}
        self._conv_last_seen: dict[str, float] = {}
        self._entry_state_dirty = False
        self._has_deferred_entry = False

    def stop(self) -> None:
        self._stop_event.set()
        try:
            self._wakeup_event.set()
        except Exception:
            pass

    def trigger_poll(self, reason: str = "") -> None:
        """Wake the watcher immediately for an event-driven poll (safe from asyncio callbacks)."""
        del reason
        if self._poll_lock.locked():
            self._pending_repoll = True
        try:
            self._wakeup_event.set()
        except Exception:
            pass

    def _resolve_conv_transcript(self, conv_id: str) -> Path | None:
        if not _is_safe_conv_id(conv_id):
            return None
        try:
            brain_root = self.cfg.brain_dir.resolve(strict=True)
            conv_candidate = brain_root / conv_id
            sys_dir = conv_candidate / ".system_generated"
            logs_dir = sys_dir / "logs"
            t_candidate = logs_dir / "transcript.jsonl"
            if (
                conv_candidate.is_symlink()
                or sys_dir.is_symlink()
                or logs_dir.is_symlink()
                or t_candidate.is_symlink()
            ):
                return None
            t_res = t_candidate.resolve(strict=True)
            rel = t_res.relative_to(brain_root)
            if (
                not _is_within_dir(t_res, brain_root)
                or len(rel.parts) != 4
                or rel.parts[0] != conv_id
                or rel.parts[1:] != _TRANSCRIPT_REL_SUFFIX
                or not t_res.is_file()
            ):
                return None
            return t_res
        except (OSError, RuntimeError, ValueError):
            return None

    def _resolve_verified_conv_dir(
        self, transcript_path: Path, brain_root: Path
    ) -> Path | None:
        try:
            conv_dir = transcript_path.parents[2].resolve(strict=True)
        except (IndexError, OSError, RuntimeError, ValueError):
            return None
        if (
            conv_dir.parent != brain_root
            or not _is_safe_conv_id(conv_dir.name)
            or not conv_dir.is_dir()
        ):
            return None
        return conv_dir

    def _find_transcripts(self, limit: int | None = 25) -> list[Path]:
        if limit is not None and limit <= 0:
            return []
        try:
            brain_root = self.cfg.brain_dir.resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            return []
        if not brain_root.is_dir():
            return []
        candidates: list[tuple[int, Path, str]] = []
        try:
            with os.scandir(brain_root) as it:
                for entry in it:
                    name = entry.name
                    if not _is_safe_conv_id(name):
                        continue
                    try:
                        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                            continue
                        entry_path = entry.path
                        sys_path = os.path.join(entry_path, ".system_generated")
                        sys_st = os.lstat(sys_path)
                        if not stat.S_ISDIR(sys_st.st_mode):
                            continue
                        logs_path = os.path.join(sys_path, "logs")
                        logs_st = os.lstat(logs_path)
                        if not stat.S_ISDIR(logs_st.st_mode):
                            continue
                        t_path_str = os.path.join(logs_path, "transcript.jsonl")
                        t_st = os.lstat(t_path_str)
                        if not stat.S_ISREG(t_st.st_mode):
                            continue
                        candidates.append((t_st.st_mtime_ns, Path(t_path_str), name))
                    except (OSError, ValueError):
                        continue
        except (OSError, PermissionError):
            return []
        candidates.sort(key=lambda x: x[0], reverse=True)
        out: list[Path] = []
        for _, t_path, conv_name in candidates:
            try:
                t_res = t_path.resolve(strict=True)
                rel = t_res.relative_to(brain_root)
                if (
                    not _is_within_dir(t_res, brain_root)
                    or len(rel.parts) != 4
                    or rel.parts[0] != conv_name
                    or rel.parts[1:] != _TRANSCRIPT_REL_SUFFIX
                    or not t_res.is_file()
                ):
                    continue
                out.append(t_res)
                if limit is not None and len(out) >= limit:
                    break
            except (OSError, RuntimeError, ValueError):
                continue
        return out

    def _conv_id_from_transcript(self, transcript_path: Path) -> str:
        # .../<brain>/<conv_id>/.system_generated/logs/transcript.jsonl
        return transcript_path.parents[2].name

    def _get_conv_title(self, transcript_path: Path) -> str:
        conv_id = self._conv_id_from_transcript(transcript_path)
        try:
            mtime_ns = transcript_path.stat().st_mtime_ns
        except OSError:
            return conv_id[:8]
        cached = self._title_cache.get(conv_id)
        if cached and cached[0] == mtime_ns:
            return cached[1]
        title = conv_id[:8]
        try:
            with transcript_path.open("rb") as f:
                for raw in _iter_bounded_lines(f, max_lines=15):
                    if b"USER_INPUT" not in raw:
                        continue
                    try:
                        obj = json.loads(raw.decode("utf-8", errors="replace"))
                    except Exception:
                        continue
                    if isinstance(obj, dict) and obj.get("type") == "USER_INPUT" and obj.get("content"):
                        title = extract_user_request_title(str(obj["content"]), max_len=48)
                        break
        except (OSError, ValueError):
            pass
        if conv_id in self._title_cache:
            self._title_cache.pop(conv_id, None)
        self._title_cache[conv_id] = (mtime_ns, title)
        while len(self._title_cache) > self.MAX_TRACKED_CONVS:
            oldest = next(iter(self._title_cache))
            self._title_cache.pop(oldest, None)
        return title

    def list_conversations(
        self, limit: int = 12, *, top_level_only: bool = False
    ) -> list[ConversationInfo]:
        scan_limit = max(limit * 4, 40) if top_level_only else limit
        transcripts = self._find_transcripts(limit=scan_limit)
        meta_map: dict[str, ConversationMeta] = {}
        if top_level_only and transcripts:
            meta_map = self.get_conversations_meta_map(
                [self._conv_id_from_transcript(t) for t in transcripts]
            )
        out: list[ConversationInfo] = []
        for t in transcripts:
            conv_id = self._conv_id_from_transcript(t)
            if top_level_only:
                meta = meta_map.get(conv_id)
                if meta is not None:
                    if meta.non_top_level or meta.killed or meta.archived:
                        continue
                elif not _has_user_input_json(t, max_lines=25):
                    continue
            try:
                mtime = t.stat().st_mtime
            except OSError:
                continue
            out.append(
                ConversationInfo(
                    conv_id=conv_id,
                    title=self._get_conv_title(t),
                    mtime=mtime,
                    transcript_path=t,
                )
            )
            if len(out) >= limit:
                break
        return out

    def list_project_conversations(
        self,
        project_path: str,
        limit: int = 50,
        *,
        include_archived: bool = False,
    ) -> list[ConversationMeta]:
        """List top-level, non-killed conversations belonging strictly to project_path, newest first."""
        target_pp = str(project_path or "").strip().rstrip("/")
        if not target_pp or limit <= 0:
            return []
        db_path = self.cfg.data_dir / "conversation_summaries.db"
        if not db_path.is_file():
            return []
        out: list[ConversationMeta] = []
        try:
            db_uri = f"{db_path.resolve().as_uri()}?mode=ro"
            conn = sqlite3.connect(db_uri, uri=True, timeout=2.0)
            try:
                cols = {
                    str(r[1])
                    for r in conn.execute("PRAGMA table_info(conversation_summaries)").fetchall()
                }
                order_col = "last_modified_time DESC" if "last_modified_time" in cols else "rowid DESC"
                sql = (
                    "SELECT conversation_id, title, workspace_uris, status, not_fully_idle, "
                    "non_top_level, parent_conversation_id, spawner_conversation_id, "
                    "agent_name, killed, step_count "
                    "FROM conversation_summaries "
                    "WHERE non_top_level = 0 AND parent_conversation_id = '' "
                    "AND spawner_conversation_id = '' AND killed = 0 "
                    f"ORDER BY {order_col}"
                )
                for row in conn.execute(sql):
                    ws_path = _parse_first_workspace_path(str(row[2] or ""))
                    if not ws_path or ws_path.rstrip("/") != target_pp:
                        continue
                    meta = self._row_to_meta(row)
                    if not include_archived and meta.archived:
                        continue
                    out.append(meta)
                    if len(out) >= limit:
                        break
            finally:
                conn.close()
        except Exception as exc:
            log.debug("Failed listing project conversations for %s: %s", target_pp, exc)
        return out

    def get_conversation_title(self, conv_id: str) -> str:
        if not _is_safe_conv_id(conv_id):
            return "Antigravity"
        meta = self.get_conversation_meta(conv_id)
        if meta and meta.title:
            return meta.title
        t_res = self._resolve_conv_transcript(conv_id)
        if t_res is not None:
            return self._get_conv_title(t_res)
        return conv_id[:8]

    def _get_resolved_annotations_dir(self) -> Path | None:
        ann_candidate = self.cfg.data_dir / "annotations"
        try:
            raw_st = os.lstat(ann_candidate)
            if not stat.S_ISLNK(raw_st.st_mode):
                if not stat.S_ISDIR(raw_st.st_mode):
                    return None
                with self._cache_lock:
                    cached = self._ann_dir_cache
                    if (
                        cached is not None
                        and cached[0] == raw_st.st_dev
                        and cached[1] == raw_st.st_ino
                        and cached[2] == raw_st.st_mtime_ns
                    ):
                        return cached[3]
                ann_dir = ann_candidate.resolve(strict=True)
                with self._cache_lock:
                    self._ann_dir_cache = (
                        raw_st.st_dev,
                        raw_st.st_ino,
                        raw_st.st_mtime_ns,
                        ann_dir,
                    )
                return ann_dir
            ann_dir = ann_candidate.resolve(strict=True)
            return ann_dir if ann_dir.is_dir() else None
        except (OSError, RuntimeError, ValueError):
            return None

    def _is_conv_archived(self, conv_id: str) -> bool:
        if not _is_safe_conv_id(conv_id):
            return False
        ann_dir = self._get_resolved_annotations_dir()
        if ann_dir is None:
            return False
        try:
            pb_candidate = ann_dir / f"{conv_id}.pbtxt"
            pb_st = os.lstat(pb_candidate)
            if stat.S_ISLNK(pb_st.st_mode) or not stat.S_ISREG(pb_st.st_mode):
                return False
            if not _is_within_dir(pb_candidate, ann_dir):
                return False
        except FileNotFoundError:
            with self._cache_lock:
                self._archived_cache.pop(conv_id, None)
            return False
        except (OSError, RuntimeError, ValueError):
            return False

        sig = (pb_st.st_ino, pb_st.st_mtime_ns, pb_st.st_size)
        with self._cache_lock:
            cached = self._archived_cache.get(conv_id)
            if cached is not None and cached[:3] == sig:
                self._archived_cache.move_to_end(conv_id)
                return cached[3]

        try:
            with pb_candidate.open("r", encoding="utf-8", errors="replace") as f:
                raw = f.read(_MAX_PBTXT_BYTES)
        except (OSError, ValueError):
            return False
        stripped = _PBTXT_QUOTED_STR_RE.sub('""', raw)
        archived = bool(_ARCHIVED_PBTXT_RE.search(stripped))
        with self._cache_lock:
            self._archived_cache[conv_id] = (sig[0], sig[1], sig[2], archived)
            self._archived_cache.move_to_end(conv_id)
            while len(self._archived_cache) > _MAX_ARCHIVED_CACHE_ENTRIES:
                self._archived_cache.popitem(last=False)
        return archived

    def _row_to_meta(self, row: tuple[Any, ...]) -> ConversationMeta:
        (
            cid,
            title,
            ws_uris,
            status,
            not_fully_idle,
            non_top_level,
            parent_id,
            spawner_id,
            agent_name,
            killed,
            step_count,
        ) = row
        conv_id = str(cid)
        p_id = str(parent_id or "").strip()
        sp_id = str(spawner_id or "").strip()
        return ConversationMeta(
            conv_id=conv_id,
            title=str(title or "").strip(),
            workspace_path=_parse_first_workspace_path(str(ws_uris or "")),
            status=str(status or ""),
            not_fully_idle=bool(not_fully_idle),
            non_top_level=bool(non_top_level) or bool(p_id) or bool(sp_id),
            parent_conversation_id=p_id,
            spawner_conversation_id=sp_id,
            agent_name=str(agent_name or "").strip(),
            killed=bool(killed),
            step_count=_safe_int(step_count, 0),
            archived=self._is_conv_archived(conv_id),
        )

    def get_conversations_meta_map_checked(
        self, conv_ids: list[str]
    ) -> tuple[dict[str, ConversationMeta], bool]:
        ids = list(dict.fromkeys(str(x).strip() for x in conv_ids if str(x).strip()))
        if not ids:
            return {}, True
        db_path = self.cfg.data_dir / "conversation_summaries.db"
        if not db_path.is_file():
            return {}, False
        out: dict[str, ConversationMeta] = {}
        try:
            db_uri = f"{db_path.resolve().as_uri()}?mode=ro"
            conn = sqlite3.connect(db_uri, uri=True, timeout=2.0)
            try:
                for start in range(0, len(ids), _SQLITE_IN_CHUNK_SIZE):
                    chunk = ids[start : start + _SQLITE_IN_CHUNK_SIZE]
                    placeholders = ",".join("?" for _ in chunk)
                    sql = (
                        "SELECT conversation_id, title, workspace_uris, status, not_fully_idle, "
                        "non_top_level, parent_conversation_id, spawner_conversation_id, "
                        "agent_name, killed, step_count "
                        f"FROM conversation_summaries WHERE conversation_id IN ({placeholders})"
                    )
                    for row in conn.execute(sql, chunk):
                        meta = self._row_to_meta(row)
                        out[meta.conv_id] = meta
            finally:
                conn.close()
            return out, True
        except Exception as exc:
            log.debug("Failed reading conversation_summaries.db: %s", exc)
            return out, False

    def get_conversations_meta_map(self, conv_ids: list[str]) -> dict[str, ConversationMeta]:
        out, _ = self.get_conversations_meta_map_checked(conv_ids)
        return out

    def get_conversation_meta(self, conv_id: str) -> ConversationMeta | None:
        return self.get_conversations_meta_map([conv_id]).get(conv_id)

    def find_conversation_for_project(
        self,
        project_path: str | None = None,
        project_name: str | None = None,
    ) -> ConversationInfo | None:
        """Find the best matching top-level conversation for an IDE window/project."""
        convs = self.list_conversations(limit=30)
        if not convs:
            return None

        meta_map = self.get_conversations_meta_map([c.conv_id for c in convs])

        # Keep only top-level user conversations; never blindly return a subagent
        top_convs: list[ConversationInfo] = []
        for c in convs:
            meta = meta_map.get(c.conv_id)
            if meta is not None:
                if meta.non_top_level:
                    continue
                top_convs.append(c)
            elif _has_user_input_json(c.transcript_path, max_lines=25):
                top_convs.append(c)

        if not top_convs:
            return None

        if not project_path and not project_name:
            non_archived = [
                c for c in top_convs if not (meta_map.get(c.conv_id) and meta_map[c.conv_id].archived)
            ]
            return non_archived[0] if non_archived else top_convs[0]

        target_pp = project_path.rstrip("/") if project_path else ""
        pp_re = (
            re.compile(re.escape(target_pp) + r'(?:/|"|\\|\s|$)')
            if target_pp
            else None
        )
        pn_re = (
            re.compile(r"/" + re.escape(project_name) + r'(?:/|"|\\|\s|$)')
            if project_name and len(project_name) >= 1
            else None
        )
        use_byte_prefilter = (
            (not target_pp or (target_pp.isascii() and "\\" not in target_pp))
            and (not project_name or (project_name.isascii() and "\\" not in project_name))
        )
        pp_bytes = target_pp.encode("ascii") if (use_byte_prefilter and target_pp) else b""
        pn_bytes = (
            (b"/" + project_name.encode("ascii"))
            if (use_byte_prefilter and project_name)
            else b""
        )

        best: ConversationInfo | None = None
        best_score = 0
        for c in top_convs:
            score = 0
            meta = meta_map.get(c.conv_id)
            if meta is not None and meta.workspace_path:
                ws_norm = meta.workspace_path.rstrip("/")
                if target_pp and ws_norm == target_pp:
                    score += 1000
                elif target_pp and ws_norm.startswith(target_pp + "/"):
                    score += 400
                elif project_name and Path(ws_norm).name == project_name:
                    score += 300
                if not meta.archived and score > 0:
                    score += 1

            try:
                with c.transcript_path.open("rb") as f:
                    for idx, raw in enumerate(_iter_bounded_lines(f, max_lines=151)):
                        if use_byte_prefilter:
                            if not (
                                (pp_bytes and pp_bytes in raw)
                                or (pn_bytes and pn_bytes in raw)
                            ):
                                continue
                        try:
                            obj = json.loads(raw.decode("utf-8", errors="replace"))
                        except Exception:
                            continue
                        if not isinstance(obj, dict):
                            continue
                        tcs = obj.get("tool_calls")
                        if isinstance(tcs, list) and tcs:
                            hit_pp = False
                            hit_pn = False
                            for s in _iter_json_strings(tcs):
                                if pp_re and pp_re.search(s):
                                    hit_pp = True
                                    break
                                if not hit_pn and pn_re and pn_re.search(s):
                                    hit_pn = True
                            if hit_pp:
                                score += 10 if idx < 25 else 3
                            elif hit_pn:
                                score += 6 if idx < 25 else 2
                        elif obj.get("type") == "USER_INPUT":
                            uc = str(obj.get("content") or "")
                            if pp_re and pp_re.search(uc):
                                score += 15
                            elif pn_re and pn_re.search(uc):
                                score += 8
            except (OSError, ValueError):
                continue
            if score > best_score:
                best_score = score
                best = c

        return best if best is not None else top_convs[0]

    def find_window_for_conversation(self, conv_id: str, windows: list[Any]) -> Any | None:
        """Match a conversation UUID to the best open IDE window by project path/name."""
        if not windows or not _is_safe_conv_id(conv_id):
            return None

        # Prefer authoritative workspace metadata from conversation_summaries.db
        meta = self.get_conversation_meta(conv_id)
        if meta is not None and meta.workspace_path:
            ws_norm = meta.workspace_path.rstrip("/")
            best_meta_win = None
            best_meta_score = 0
            for w in windows:
                pp = (getattr(w, "project_path", None) or "").rstrip("/")
                pn = getattr(w, "project_name", None) or ""
                score = 0
                if pp and pp == ws_norm:
                    score = 1000
                elif pp and ws_norm.startswith(pp + "/"):
                    score = 400 + len(pp)
                elif pn and len(pn) >= 2 and Path(ws_norm).name == pn:
                    score = 200
                if score > best_meta_score:
                    best_meta_score = score
                    best_meta_win = w
            if best_meta_win is not None:
                return best_meta_win

        t_res = self._resolve_conv_transcript(conv_id)
        if t_res is None:
            return None

        blobs: list[str] = []
        try:
            with t_res.open("rb") as f:
                for raw in _iter_bounded_lines(f, max_lines=121):
                    try:
                        obj = json.loads(raw.decode("utf-8", errors="replace"))
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    tcs = obj.get("tool_calls")
                    if isinstance(tcs, list) and tcs:
                        blobs.extend(_iter_json_strings(tcs))
                    elif obj.get("type") == "USER_INPUT" and obj.get("content"):
                        blobs.append(str(obj["content"]))
        except (OSError, ValueError):
            return None
        full_blob = "\n".join(blobs)
        if not full_blob:
            return None

        best_win = None
        best_score = 0
        for w in windows:
            score = 0
            pp = (getattr(w, "project_path", None) or "").rstrip("/")
            pn = getattr(w, "project_name", None) or ""
            if pp:
                hits = len(re.findall(re.escape(pp) + r'(?:/|"|\s|\\|$)', full_blob))
                if hits:
                    score += hits * 3 + 10
            elif pn and len(pn) >= 2:
                hits = len(re.findall(r"/" + re.escape(pn) + r'(?:/|"|\s|\\|$)', full_blob))
                if hits:
                    score += hits * 2 + 4
            if score > best_score:
                best_score = score
                best_win = w
        return best_win

    @staticmethod
    def _extract_history_candidate(entry: dict[str, Any]) -> tuple[str, str, int, bool] | None:
        if entry.get("status") != "DONE":
            return None
        src = entry.get("source")
        etype = entry.get("type")
        step_idx = _safe_int(entry.get("step_index"), -1)
        if src == "USER_EXPLICIT" and etype == "USER_INPUT":
            text = extract_user_request_text(str(entry.get("content") or ""))
            if text:
                return ("user", text, step_idx, False)
        elif src == "MODEL" and etype == "PLANNER_RESPONSE":
            truncated = entry.get("truncated_fields")
            needs_full = isinstance(truncated, list) and "content" in truncated and step_idx >= 0
            text = str(entry.get("content") or "").strip()
            if text or needs_full:
                return ("assistant", text, step_idx, needs_full)
        return None

    def get_last_messages(self, conv_id: str, count: int = 5) -> list[ChatHistoryMessage]:
        """Return the last `count` user/assistant messages from a conversation transcript."""
        if count <= 0 or not _is_safe_conv_id(conv_id):
            return []
        t_res = self._resolve_conv_transcript(conv_id)
        if t_res is None:
            return []
        full_path = t_res.with_name("transcript_full.jsonl")
        try:
            brain_root = self.cfg.brain_dir.resolve(strict=True)
            st_size = t_res.stat().st_size
        except (OSError, RuntimeError, ValueError):
            return []

        try:
            if st_size > _MAX_TRANSCRIPT_CHUNK_BYTES:
                rev_msgs: list[ChatHistoryMessage] = []
                with t_res.open("rb") as f:
                    for raw in _iter_lines_reverse_bounded(f, st_size):
                        line = raw.decode("utf-8", errors="replace").strip()
                        if not line:
                            continue
                        try:
                            entry = json.loads(line)
                        except Exception:
                            continue
                        if not isinstance(entry, dict):
                            continue
                        cand = self._extract_history_candidate(entry)
                        if cand is None:
                            continue
                        role, text, step_idx, needs_full = cand
                        if needs_full:
                            full_entry = _lookup_full_step(
                                full_path, step_idx, brain_root=brain_root
                            )
                            if full_entry:
                                text = str(full_entry.get("content") or "").strip()
                        if text:
                            rev_msgs.append(
                                ChatHistoryMessage(role=role, text=text, step_index=step_idx)
                            )
                            if len(rev_msgs) >= count:
                                break
                rev_msgs.reverse()
                return rev_msgs

            selected: deque[tuple[str, str, int, bool]] = deque(maxlen=count)
            with t_res.open("rb") as f:
                for raw in _iter_bounded_lines(f):
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(entry, dict):
                        continue
                    cand = self._extract_history_candidate(entry)
                    if cand is not None:
                        selected.append(cand)
        except Exception as exc:
            log.warning("Failed reading last messages for %s: %s", conv_id, exc)
            return []

        msgs: list[ChatHistoryMessage] = []
        for role, text, step_idx, needs_full in selected:
            if needs_full:
                full_entry = _lookup_full_step(full_path, step_idx, brain_root=brain_root)
                if full_entry:
                    text = str(full_entry.get("content") or "").strip()
            if text:
                msgs.append(ChatHistoryMessage(role=role, text=text, step_index=step_idx))
        return msgs

    def get_conversation_context_stats(self, conv_id: str) -> dict[str, Any] | None:
        """Read latest model context token counts and turn stats from transcript.jsonl."""
        if not _is_safe_conv_id(conv_id):
            return None
        t_res = self._resolve_conv_transcript(conv_id)
        if t_res is None:
            return None
        model = ""
        input_tokens = 0
        cache_read_tokens = 0
        last_output_tokens = 0
        total_output_tokens = 0
        user_messages = 0
        assistant_messages = 0
        total_steps = 0
        try:
            transcript_bytes = t_res.stat().st_size
            with t_res.open("rb") as f:
                for raw in _iter_bounded_lines(f):
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(entry, dict):
                        continue
                    total_steps += 1
                    src = entry.get("source")
                    etype = entry.get("type")
                    status = entry.get("status")
                    if src == "USER_EXPLICIT" and etype == "USER_INPUT" and status == "DONE":
                        user_messages += 1
                    elif src == "MODEL" and etype == "PLANNER_RESPONSE":
                        if status == "DONE" and str(entry.get("content") or "").strip():
                            assistant_messages += 1
                        if entry.get("model"):
                            model = str(entry["model"])
                        if entry.get("input_tokens") is not None:
                            input_tokens = _safe_int(entry.get("input_tokens"), 0)
                            cache_read_tokens = _safe_int(entry.get("cache_read_tokens"), 0)
                        if entry.get("output_tokens") is not None:
                            out_t = _safe_int(entry.get("output_tokens"), 0)
                            last_output_tokens = out_t
                            total_output_tokens += out_t
        except Exception as exc:
            log.warning("Failed reading context stats for %s: %s", conv_id, exc)
            return None

        return {
            "conv_id": conv_id,
            "model": model or "неизвестно",
            "input_tokens": input_tokens,
            "cache_read_tokens": cache_read_tokens,
            "context_tokens": input_tokens + cache_read_tokens,
            "last_output_tokens": last_output_tokens,
            "total_output_tokens": total_output_tokens,
            "user_messages": user_messages,
            "assistant_messages": assistant_messages,
            "total_steps": total_steps,
            "transcript_bytes": transcript_bytes,
        }

    @staticmethod
    def _name_should_skip(name: str) -> bool:
        name_fold = name.casefold()
        if name_fold in _SKIP_ARTIFACT_NAMES_FOLD:
            return True
        for suf in _SKIP_ARTIFACT_SUFFIXES_FOLD:
            if name_fold.endswith(suf):
                return True
        if ".resolved." in name_fold:
            return True
        return False

    @staticmethod
    def _parts_should_skip(parts: tuple[str, ...], allow_temp_media: bool) -> bool:
        if not parts:
            return True
        if parts[0].casefold() in _SKIP_TOP_DIRS_FOLD:
            return True
        if not allow_temp_media and any(p.casefold() == _TEMP_MEDIA_DIR_FOLD for p in parts):
            return True
        return False

    def _should_skip_artifact(
        self,
        path: Path,
        conv_dir: Path,
        *,
        send_temp_media: bool | None = None,
    ) -> bool:
        allow_temp = self.state.send_temp_media if send_temp_media is None else send_temp_media
        try:
            conv_root = conv_dir.resolve()
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            return True
        if not resolved.is_file():
            return True
        if not _is_within_dir(resolved, conv_root):
            return True
        if self._name_should_skip(path.name) or self._name_should_skip(resolved.name):
            return True

        # Check raw path (preserving symlink name/location) against conv_dir and parent-resolved conv_root
        raw_parts: tuple[str, ...] | None = None
        try:
            raw_parts = path.relative_to(conv_dir).parts
        except ValueError:
            try:
                raw_parent_norm = path.parent.resolve(strict=False) / path.name
                raw_parts = raw_parent_norm.relative_to(conv_root).parts
            except (ValueError, OSError, RuntimeError):
                return True
        if self._parts_should_skip(raw_parts, allow_temp):
            return True

        try:
            res_parts = resolved.relative_to(conv_root).parts
        except ValueError:
            return True
        if self._parts_should_skip(res_parts, allow_temp):
            return True
        return False

    def _artifact_sig(self, path: Path) -> str:
        st = path.stat()
        return f"{int(st.st_mtime_ns)}:{st.st_size}"

    def _validate_media_path(
        self,
        uri_or_path: str,
        conv_dir: Path,
        send_temp_media: bool,
    ) -> tuple[Path, str] | None:
        p = _normalize_local_path(uri_or_path)
        if p is None:
            return None
        try:
            conv_root = conv_dir.resolve()
            p_res = p.resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            return None
        if not _is_within_dir(p_res, conv_root):
            return None
        if self._should_skip_artifact(p, conv_root, send_temp_media=send_temp_media):
            return None
        try:
            sig = self._artifact_sig(p_res)
        except OSError:
            return None
        return (p_res, sig)

    def _scan_conv_artifacts_entries(
        self,
        conv_dir: Path,
        *,
        send_temp_media: bool,
        min_age_sec: float = 0.0,
        with_sigs: bool = True,
    ) -> list[tuple[Path, str]]:
        try:
            conv_root = conv_dir.resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            return []
        if not conv_root.is_dir():
            return []
        now = time.time() if min_age_sec > 0.0 else 0.0
        out: list[tuple[Path, str]] = []
        seen: set[Path] = set()
        stack: list[tuple[Path, tuple[str, ...]]] = [(conv_root, ())]
        while stack:
            cur_dir, rel_parts = stack.pop()
            try:
                with os.scandir(cur_dir) as it:
                    for entry in it:
                        name = entry.name
                        try:
                            if entry.is_symlink():
                                # Only validate symlinks through the strict containment check
                                p = Path(entry.path)
                                if self._should_skip_artifact(
                                    p, conv_root, send_temp_media=send_temp_media
                                ):
                                    continue
                                p_res = p.resolve(strict=True)
                                if p_res in seen:
                                    continue
                                st = p_res.stat()
                                if not stat.S_ISREG(st.st_mode):
                                    continue
                                if min_age_sec > 0.0 and 0.0 <= (now - st.st_mtime) < min_age_sec:
                                    continue
                                seen.add(p_res)
                                sig = f"{int(st.st_mtime_ns)}:{st.st_size}" if with_sigs else ""
                                out.append((p_res, sig))
                                continue

                            if entry.is_dir(follow_symlinks=False):
                                name_fold = name.casefold()
                                if not rel_parts and name_fold in _SKIP_TOP_DIRS_FOLD:
                                    continue
                                if not send_temp_media and name_fold == _TEMP_MEDIA_DIR_FOLD:
                                    continue
                                stack.append((Path(entry.path), rel_parts + (name,)))
                                continue

                            if not entry.is_file(follow_symlinks=False):
                                continue
                            if self._name_should_skip(name):
                                continue
                            st = entry.stat(follow_symlinks=False)
                            if not stat.S_ISREG(st.st_mode):
                                continue
                            if min_age_sec > 0.0 and 0.0 <= (now - st.st_mtime) < min_age_sec:
                                continue
                            p_res = Path(entry.path)
                            if p_res in seen:
                                continue
                            seen.add(p_res)
                            sig = f"{int(st.st_mtime_ns)}:{st.st_size}" if with_sigs else ""
                            out.append((p_res, sig))
                        except (OSError, RuntimeError, ValueError):
                            continue
            except (OSError, PermissionError):
                continue
        return out

    def _iter_conv_artifacts(
        self,
        conv_dir: Path,
        *,
        send_temp_media: bool | None = None,
    ) -> list[Path]:
        allow_temp = self.state.send_temp_media if send_temp_media is None else send_temp_media
        return [
            p
            for p, _ in self._scan_conv_artifacts_entries(
                conv_dir,
                send_temp_media=allow_temp,
                min_age_sec=0.0,
                with_sigs=False,
            )
        ]

    def _scan_conv_artifacts_with_sigs(
        self,
        conv_dir: Path,
        send_temp_media: bool,
        min_age_sec: float = _MAX_ARTIFACT_SCAN_MIN_AGE_SEC,
    ) -> list[tuple[Path, str]]:
        return self._scan_conv_artifacts_entries(
            conv_dir,
            send_temp_media=send_temp_media,
            min_age_sec=min_age_sec,
            with_sigs=True,
        )

    def _snapshot_seed_inputs(self) -> tuple[set[str], set[str], bool]:
        with self.state._lock:
            return (
                set(self.state.transcript_offsets.keys()),
                set(self.state.sent_artifacts.keys()),
                bool(self.state.send_temp_media),
            )

    def _collect_seed_updates_pure(
        self,
        limit: int | None,
        advance_existing: bool,
        existing_offsets: set[str],
        existing_artifacts: set[str],
        send_temp_media: bool,
    ) -> tuple[dict[str, int], dict[str, str]]:
        offsets: dict[str, int] = {}
        artifacts: dict[str, str] = {}
        try:
            brain_root = self.cfg.brain_dir.resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            return offsets, artifacts
        for t in self._find_transcripts(limit=limit):
            try:
                t_res = t.resolve(strict=True)
            except (OSError, RuntimeError, ValueError):
                continue
            conv_dir = self._resolve_verified_conv_dir(t_res, brain_root)
            if conv_dir is None:
                continue
            key = str(t_res)
            if advance_existing or key not in existing_offsets:
                try:
                    offsets[key] = t_res.stat().st_size
                except OSError:
                    pass
            for art, sig in self._scan_conv_artifacts_entries(
                conv_dir,
                send_temp_media=send_temp_media,
                min_age_sec=0.0,
                with_sigs=True,
            ):
                ap = str(art)
                if advance_existing or ap not in existing_artifacts:
                    artifacts[ap] = sig
        return offsets, artifacts

    def collect_seed_updates(
        self,
        limit: int | None = None,
        advance_existing: bool = False,
    ) -> tuple[dict[str, int], dict[str, str]]:
        """Read-only scan returning (transcript_offsets_updates, sent_artifacts_updates)."""
        existing_offsets, existing_artifacts, send_temp_media = self._snapshot_seed_inputs()
        return self._collect_seed_updates_pure(
            limit,
            advance_existing,
            existing_offsets,
            existing_artifacts,
            send_temp_media,
        )

    def _merge_seed_updates(
        self,
        offsets: dict[str, int],
        artifacts: dict[str, str],
        *,
        advance_existing: bool = False,
    ) -> bool:
        changed = False
        advanced_convs: set[str] = set()
        with self.state._lock:
            for key, size in offsets.items():
                if advance_existing:
                    if self.state.transcript_offsets.get(key) != size:
                        self.state.transcript_offsets[key] = size
                        changed = True
                        try:
                            advanced_convs.add(Path(key).parents[2].name)
                        except IndexError:
                            pass
                elif key not in self.state.transcript_offsets:
                    self.state.transcript_offsets[key] = size
                    changed = True
            for ap, sig in artifacts.items():
                if advance_existing:
                    if self.state.sent_artifacts.get(ap) != sig:
                        self.state.sent_artifacts[ap] = sig
                        changed = True
                elif ap not in self.state.sent_artifacts:
                    self.state.sent_artifacts[ap] = sig
                    changed = True
        for cid in advanced_convs:
            self._clear_conv_buffers(cid)
        return changed

    def seed_initial_state(
        self,
        limit: int | None = None,
        advance_existing: bool = False,
    ) -> None:
        """On first run (or mirror off->on), skip historical messages and existing artifacts."""
        offsets, artifacts = self.collect_seed_updates(
            limit=limit, advance_existing=advance_existing
        )
        if self._merge_seed_updates(offsets, artifacts, advance_existing=advance_existing):
            self.state.save()

    def _clear_conv_buffers(self, conv_id: str, *, clear_title: bool = False) -> None:
        if clear_title:
            self._title_cache.pop(conv_id, None)
        self._pending_edits.pop(conv_id, None)
        self._edit_flush_step.pop(conv_id, None)
        self._turn_steps.pop(conv_id, None)
        self._turn_ids.pop(conv_id, None)
        self._turn_counts.pop(conv_id, None)
        self._turn_step_num.pop(conv_id, None)
        prev_sid = self._active_step_id.pop(conv_id, None)
        if prev_sid:
            self._step_buffers.pop(prev_sid, None)
        buf_prefix = f"{conv_id}:"
        for bk in [k for k in self._step_buffers if k.startswith(buf_prefix)]:
            self._step_buffers.pop(bk, None)
        self._pending_subagents.pop(conv_id, None)
        # Clear per-transcript tracking entries belonging to conv_id
        for dk in [k for k in self._truncated_defer_since if self._path_matches_conv(k[0], conv_id)]:
            self._truncated_defer_since.pop(dk, None)
        for rk in [k for k in self._line_retry_counts if self._path_matches_conv(k[0], conv_id)]:
            self._line_retry_counts.pop(rk, None)
        for ik in [k for k in self._transcript_inodes if self._path_matches_conv(k, conv_id)]:
            self._transcript_inodes.pop(ik, None)

    @staticmethod
    def _path_matches_conv(transcript_key: str, conv_id: str) -> bool:
        try:
            return Path(transcript_key).parents[2].name == conv_id
        except IndexError:
            return False

    def _touch_conv(self, conv_id: str) -> None:
        self._conv_last_seen.pop(conv_id, None)
        self._conv_last_seen[conv_id] = time.monotonic()

    def _evict_old_convs(self) -> None:
        while len(self._conv_last_seen) > self.MAX_TRACKED_CONVS:
            oldest_cid = next(iter(self._conv_last_seen))
            self._conv_last_seen.pop(oldest_cid, None)
            self._clear_conv_buffers(oldest_cid, clear_title=True)

    def _snapshot_conv_state(self, conv_id: str) -> dict[str, Any]:
        ck_suffix = f":{conv_id}"
        with self.state._lock:
            ck_states: dict[str, tuple[bool, Any]] = {
                k: ("turn_closed" in v, v.get("turn_closed"))
                for k, v in self.state.checklist_messages.items()
                if k.endswith(ck_suffix)
            }
            has_sub = conv_id in self.state.subagent_topics
            sub_has_reported = False
            sub_reported: Any = None
            if has_sub:
                sub_info = self.state.subagent_topics[conv_id]
                sub_has_reported = "reported_parent" in sub_info
                sub_reported = sub_info.get("reported_parent")
        buf_prefix = f"{conv_id}:"
        step_bufs = {
            k: {
                **v,
                "tool_lines": list(v["tool_lines"]),
                "result_lines": list(v["result_lines"]),
            }
            for k, v in self._step_buffers.items()
            if k.startswith(buf_prefix)
        }
        active_sid = self._active_step_id.get(conv_id)
        if active_sid and active_sid in self._step_buffers and active_sid not in step_bufs:
            abuf = self._step_buffers[active_sid]
            step_bufs[active_sid] = {
                **abuf,
                "tool_lines": list(abuf["tool_lines"]),
                "result_lines": list(abuf["result_lines"]),
            }
        ts = self._turn_steps.get(conv_id)
        pe = self._pending_edits.get(conv_id)
        ps = self._pending_subagents.get(conv_id)
        return {
            "has_active_step_id": conv_id in self._active_step_id,
            "active_step_id": active_sid,
            "step_buffers": step_bufs,
            "has_turn_steps": conv_id in self._turn_steps,
            "turn_steps": list(ts) if ts is not None else None,
            "has_turn_ids": conv_id in self._turn_ids,
            "turn_ids": self._turn_ids.get(conv_id),
            "has_turn_counts": conv_id in self._turn_counts,
            "turn_counts": self._turn_counts.get(conv_id),
            "has_turn_step_num": conv_id in self._turn_step_num,
            "turn_step_num": self._turn_step_num.get(conv_id),
            "has_pending_edits": conv_id in self._pending_edits,
            "pending_edits": (
                {pk: dict(pv) for pk, pv in pe.items()} if pe is not None else None
            ),
            "has_edit_flush_step": conv_id in self._edit_flush_step,
            "edit_flush_step": self._edit_flush_step.get(conv_id),
            "has_pending_subagents": conv_id in self._pending_subagents,
            "pending_subagents": (
                [dict(item) for item in ps] if ps is not None else None
            ),
            "ck_states": ck_states,
            "has_sub": has_sub,
            "sub_has_reported": sub_has_reported,
            "sub_reported": sub_reported,
        }

    def _restore_conv_state(self, conv_id: str, snap: dict[str, Any]) -> None:
        if snap["has_active_step_id"]:
            self._active_step_id[conv_id] = snap["active_step_id"]
        else:
            self._active_step_id.pop(conv_id, None)

        buf_prefix = f"{conv_id}:"
        for bk in [k for k in self._step_buffers if k.startswith(buf_prefix)]:
            self._step_buffers.pop(bk, None)
        for bk, bval in snap["step_buffers"].items():
            self._step_buffers[bk] = bval

        for attr, key in (
            (self._turn_steps, "turn_steps"),
            (self._turn_ids, "turn_ids"),
            (self._turn_counts, "turn_counts"),
            (self._turn_step_num, "turn_step_num"),
            (self._pending_edits, "pending_edits"),
            (self._edit_flush_step, "edit_flush_step"),
            (self._pending_subagents, "pending_subagents"),
        ):
            if snap[f"has_{key}"]:
                attr[conv_id] = snap[key]
            else:
                attr.pop(conv_id, None)

        with self.state._lock:
            for k, (had_key, old_val) in snap["ck_states"].items():
                if k in self.state.checklist_messages:
                    if had_key:
                        self.state.checklist_messages[k]["turn_closed"] = old_val
                    else:
                        self.state.checklist_messages[k].pop("turn_closed", None)

            if snap["has_sub"] and conv_id in self.state.subagent_topics:
                if snap["sub_has_reported"]:
                    self.state.subagent_topics[conv_id]["reported_parent"] = snap["sub_reported"]
                else:
                    self.state.subagent_topics[conv_id].pop("reported_parent", None)

    async def process_entry(
        self,
        conv_id: str,
        transcript_path: Path,
        entry: dict[str, Any],
        *,
        brain_root: Path | None = None,
        conv_dir: Path | None = None,
    ) -> list[WatchEvent]:
        events: list[WatchEvent] = []
        if not isinstance(entry, dict) or not _is_safe_conv_id(conv_id):
            return events

        source = entry.get("source")
        etype = entry.get("type")
        status = entry.get("status")
        step_index = _coerce_step_index(entry.get("step_index"))

        if status != "DONE" or step_index is None:
            return events

        seen_attachments: set[tuple[str, str]] = set()
        resolved_brain = brain_root
        if resolved_brain is None:
            try:
                resolved_brain = await asyncio.to_thread(
                    lambda: self.cfg.brain_dir.resolve(strict=False)
                )
            except (OSError, RuntimeError, ValueError):
                return events
        if conv_dir is None:
            try:
                conv_dir = await asyncio.to_thread(
                    lambda: (resolved_brain / conv_id).resolve(strict=False)
                )
            except (OSError, RuntimeError, ValueError):
                return events
        if conv_dir.parent != resolved_brain or not _is_within_dir(conv_dir, resolved_brain):
            return events

        # User prompt entered in IDE chat
        if source == "USER_EXPLICIT" and etype == "USER_INPUT":
            # Flush any open step card before starting a new turn
            prev_sid = self._active_step_id.pop(conv_id, None)
            if prev_sid and prev_sid in self._step_buffers:
                buf = self._step_buffers.pop(prev_sid)
                events.append(
                    WatchEvent(
                        kind="step_card",
                        conversation_id=conv_id,
                        text=_format_step_card_mdv2(
                            buf["step_num"],
                            buf["thinking"],
                            buf["tool_lines"],
                            buf["result_lines"],
                            True,
                        ),
                        step_id=prev_sid,
                        step_num=buf["step_num"],
                        is_update=True,
                        is_final=True,
                    )
                )
            # Reset intermediate progress & stale pending buffers for the new turn
            self._turn_steps.pop(conv_id, None)
            self._turn_ids.pop(conv_id, None)
            self._turn_counts.pop(conv_id, None)
            self._turn_step_num.pop(conv_id, None)
            self._pending_edits.pop(conv_id, None)
            self._edit_flush_step.pop(conv_id, None)
            self._pending_subagents.pop(conv_id, None)
            # Mark any existing checklist for this conversation as belonging to a previous turn
            ck_suffix = f":{conv_id}"
            with self.state._lock:
                for ckey, cinfo in self.state.checklist_messages.items():
                    if ckey.endswith(ck_suffix) and not cinfo.get("turn_closed"):
                        cinfo["turn_closed"] = True
                        self._entry_state_dirty = True
            user_text = extract_user_request_text(str(entry.get("content") or ""))
            if user_text:
                step_key = f"{conv_id}:user:{step_index}"
                if not self.state.was_step_sent(step_key):
                    events.append(
                        WatchEvent(
                            kind="user_message",
                            conversation_id=conv_id,
                            text=user_text,
                            step_key=step_key,
                        )
                    )
            return events

        if source != "MODEL":
            return events

        # Load full content if truncated (with bounded deferral while transcript_full.jsonl catches up)
        truncated_raw = entry.get("truncated_fields")
        truncated = truncated_raw if isinstance(truncated_raw, list) else []
        if truncated and ("content" in truncated or "tool_calls" in truncated or "thinking" in truncated):
            try:
                t_res = await asyncio.to_thread(lambda: transcript_path.resolve(strict=True))
            except (OSError, RuntimeError, ValueError):
                t_res = None
            if t_res is not None and _is_within_dir(t_res, resolved_brain):
                full_path = t_res.with_name("transcript_full.jsonl")
                full_entry = await asyncio.to_thread(
                    _lookup_full_step,
                    full_path,
                    step_index,
                    brain_root=resolved_brain,
                )
                defer_key = (str(t_res), step_index)
                if full_entry:
                    self._truncated_defer_since.pop(defer_key, None)
                    entry = full_entry
                else:
                    now_mono = time.monotonic()
                    first_seen = self._truncated_defer_since.get(defer_key)
                    if first_seen is None:
                        self._truncated_defer_since[defer_key] = now_mono
                        raise _DeferEntry()
                    if (now_mono - first_seen) < self.FULL_STEP_DEFER_SEC:
                        raise _DeferEntry()
                    self._truncated_defer_since.pop(defer_key, None)

        if etype == "PLANNER_RESPONSE":
            raw_tool_calls = entry.get("tool_calls")
            tool_calls = raw_tool_calls if isinstance(raw_tool_calls, list) else []
            thinking_text = str(entry.get("thinking") or "").strip()

            # Track subagent lifecycle calls (invoke_subagent / send_message / manage_subagents)
            for tc in tool_calls:
                if not isinstance(tc, dict):
                    continue
                tname = tc.get("name")
                raw_args = tc.get("args")
                args = raw_args if isinstance(raw_args, dict) else {}
                if tname == "invoke_subagent":
                    role = _unquote_arg(args.get("Role")) or _unquote_arg(args.get("TypeName")) or "Subagent"
                    t_type = _unquote_arg(args.get("TypeName")) or "subagent"
                    self._pending_subagents.setdefault(conv_id, []).append(
                        {"role": role, "type_name": t_type}
                    )
                elif tname == "send_message":
                    with self.state._lock:
                        sub_info = self.state.subagent_topics.get(conv_id)
                        if sub_info is not None:
                            recip = _unquote_arg(args.get("Recipient"))
                            if recip and recip == sub_info.get("parent_conv_id") and not sub_info.get("reported_parent"):
                                sub_info["reported_parent"] = True
                                self._entry_state_dirty = True
                elif tname == "manage_subagents":
                    action = _unquote_arg(args.get("Action")).lower()
                    if action == "kill_all":
                        with self.state._lock:
                            sub_items = list(self.state.subagent_topics.items())
                        for sid, sinfo in sub_items:
                            if sinfo.get("parent_conv_id") == conv_id:
                                kill_key = f"{conv_id}:sub_kill:{step_index}:{sid}"
                                if not self.state.was_step_sent(kill_key):
                                    events.append(
                                        WatchEvent(
                                            kind="subagent_finished",
                                            conversation_id=sid,
                                            subagent_id=sid,
                                            subagent_role=str(sinfo.get("role") or "Subagent"),
                                            parent_conv_id=conv_id,
                                            step_key=kill_key,
                                        )
                                    )
                    elif action == "kill":
                        ids = _parse_json_list_arg(args.get("ConversationIds"))
                        for sid in ids:
                            with self.state._lock:
                                sinfo = self.state.subagent_topics.get(sid)
                            if sinfo and sinfo.get("parent_conv_id") == conv_id:
                                kill_key = f"{conv_id}:sub_kill:{step_index}:{sid}"
                                if not self.state.was_step_sent(kill_key):
                                    events.append(
                                        WatchEvent(
                                            kind="subagent_finished",
                                            conversation_id=sid,
                                            subagent_id=sid,
                                            subagent_role=str(sinfo.get("role") or "Subagent"),
                                            parent_conv_id=conv_id,
                                            step_key=kill_key,
                                        )
                                    )

            # Live checklist updates (update_steps) — independent of show_progress spoiler toggle
            latest_checklist: list[dict[str, str]] | None = None
            for tc in tool_calls:
                if not isinstance(tc, dict) or tc.get("name") != "update_steps":
                    continue
                tc_args = tc.get("args")
                if isinstance(tc_args, dict):
                    parsed_steps = parse_update_steps_arg(tc_args.get("steps"))
                    if parsed_steps:
                        latest_checklist = parsed_steps
            if latest_checklist:
                ck_step_key = f"{conv_id}:checklist:{step_index}"
                if not self.state.was_step_sent(ck_step_key):
                    events.append(
                        WatchEvent(
                            kind="checklist",
                            conversation_id=conv_id,
                            text=format_checklist_mdv2(latest_checklist),
                            step_key=ck_step_key,
                            is_final=checklist_all_terminal(latest_checklist),
                            checklist_steps=latest_checklist,
                        )
                    )

            # Capture intermediate reasoning and tool calls for spoiler block (DM) & step card (forum)
            if self.state.show_progress and (thinking_text or tool_calls):
                tool_lines = [_format_tool_call_line(tc) for tc in tool_calls if isinstance(tc, dict)]
                new_lines: list[str] = []
                if thinking_text:
                    th_line = _format_thinking_line(thinking_text)
                    if th_line:
                        new_lines.append(th_line)
                new_lines.extend(tool_lines)
                if new_lines:
                    step_key = f"{conv_id}:prog:{step_index}"
                    if not self.state.was_step_sent(step_key):
                        turn_id = self._turn_ids.setdefault(conv_id, uuid.uuid4().hex[:8])
                        bucket = self._turn_steps.setdefault(conv_id, [])
                        bucket.extend(new_lines)
                        if len(bucket) > 80:
                            del bucket[:-80]
                        self._turn_counts[conv_id] = self._turn_counts.get(conv_id, 0) + max(
                            1, len(tool_lines)
                        )
                        events.append(
                            WatchEvent(
                                kind="progress",
                                conversation_id=conv_id,
                                text=_build_progress_text(bucket),
                                step_key=step_key,
                                turn_id=turn_id,
                                step_count=self._turn_counts[conv_id],
                                is_final=False,
                            )
                        )

                    scard_key = f"{conv_id}:scard:{step_index}"
                    if not self.state.was_step_sent(scard_key):
                        # Finalize previous step card first
                        prev_sid = self._active_step_id.pop(conv_id, None)
                        if prev_sid and prev_sid in self._step_buffers:
                            pbuf = self._step_buffers.pop(prev_sid)
                            events.append(
                                WatchEvent(
                                    kind="step_card",
                                    conversation_id=conv_id,
                                    text=_format_step_card_mdv2(
                                        pbuf["step_num"],
                                        pbuf["thinking"],
                                        pbuf["tool_lines"],
                                        pbuf["result_lines"],
                                        True,
                                    ),
                                    step_id=prev_sid,
                                    step_num=pbuf["step_num"],
                                    is_update=True,
                                    is_final=True,
                                )
                            )
                        step_num = self._turn_step_num.get(conv_id, 0) + 1
                        self._turn_step_num[conv_id] = step_num
                        step_id = f"{conv_id}:s:{step_index}"
                        self._active_step_id[conv_id] = step_id
                        self._step_buffers[step_id] = {
                            "step_num": step_num,
                            "thinking": thinking_text,
                            "tool_lines": tool_lines,
                            "result_lines": [],
                        }
                        events.append(
                            WatchEvent(
                                kind="step_card",
                                conversation_id=conv_id,
                                text=_format_step_card_mdv2(
                                    step_num, thinking_text, tool_lines, [], False
                                ),
                                step_key=scard_key,
                                step_id=step_id,
                                step_num=step_num,
                                is_update=False,
                                is_final=False,
                            )
                        )

            has_file_edit_call = False
            for tc in tool_calls:
                if not isinstance(tc, dict):
                    continue
                tname = tc.get("name")
                if tname in ("edit_file", "write_file"):
                    has_file_edit_call = True
                    raw_args = tc.get("args")
                    args = raw_args if isinstance(raw_args, dict) else {}
                    raw_path = _unquote_arg(args.get("Path")).strip()
                    if raw_path:
                        norm_path = await asyncio.to_thread(_resolve_non_strict, raw_path)
                        if not norm_path:
                            continue
                        p = Path(norm_path)
                        # Ignore scratch / brain internal files for the Accept All card
                        if p.is_absolute() and _is_within_dir(p, conv_dir):
                            continue
                        bucket = self._pending_edits.setdefault(conv_id, {})
                        is_new = norm_path not in bucket
                        if is_new:
                            bucket[norm_path] = {
                                "path": norm_path,
                                "name": p.name,
                                "added": 0,
                                "removed": 0,
                                "created": (tname == "write_file"),
                                "counted_from_result": False,
                            }
                        item = bucket[norm_path]
                        if tname == "write_file":
                            raw_content = _unquote_arg(args.get("Content"))
                            if raw_content and not item["counted_from_result"]:
                                item["added"] = max(item["added"], len(raw_content.splitlines()))
                        self._edit_flush_step[conv_id] = step_index

            content = str(entry.get("content") or "").strip()
            is_final_response = not has_file_edit_call and not tool_calls

            # Finalize turn's intermediate spoiler & active step card right before the final reply
            # (also flush remaining buffers on an empty final PLANNER_RESPONSE)
            if is_final_response:
                prev_sid = self._active_step_id.pop(conv_id, None)
                if prev_sid and prev_sid in self._step_buffers:
                    pbuf = self._step_buffers.pop(prev_sid)
                    if self.state.show_progress:
                        events.append(
                            WatchEvent(
                                kind="step_card",
                                conversation_id=conv_id,
                                text=_format_step_card_mdv2(
                                    pbuf["step_num"],
                                    pbuf["thinking"],
                                    pbuf["tool_lines"],
                                    pbuf["result_lines"],
                                    True,
                                ),
                                step_id=prev_sid,
                                step_num=pbuf["step_num"],
                                is_update=True,
                                is_final=True,
                            )
                        )
                self._turn_step_num.pop(conv_id, None)

                if self._turn_steps.get(conv_id):
                    turn_id = self._turn_ids.pop(conv_id, uuid.uuid4().hex[:8])
                    bucket = self._turn_steps.pop(conv_id, [])
                    cnt = self._turn_counts.pop(conv_id, len(bucket))
                    if self.state.show_progress and bucket:
                        events.append(
                            WatchEvent(
                                kind="progress",
                                conversation_id=conv_id,
                                text=_build_progress_text(bucket),
                                step_key=f"{conv_id}:prog_end:{step_index}",
                                turn_id=turn_id,
                                step_count=cnt,
                                is_final=True,
                            )
                        )

            if content:
                step_key = f"{conv_id}:msg:{step_index}"
                if not self.state.was_step_sent(step_key):
                    events.append(
                        WatchEvent(
                            kind="assistant_message",
                            conversation_id=conv_id,
                            text=content,
                            step_key=step_key,
                            is_final=is_final_response,
                        )
                    )
                # Detect local artifact links/images referenced outside code blocks/spans
                scanned_content = _strip_markdown_code(content)
                send_temp = bool(self.state.send_temp_media)
                for link_target in _iter_markdown_links(scanned_content):
                    validated = await asyncio.to_thread(
                        self._validate_media_path,
                        link_target,
                        conv_dir,
                        send_temp,
                    )
                    if validated is None:
                        continue
                    p_res, sig = validated
                    ap = str(p_res)
                    with self.state._lock:
                        already_sent = self.state.sent_artifacts.get(ap) == sig
                    if already_sent:
                        continue
                    if (ap, sig) in seen_attachments:
                        continue
                    seen_attachments.add((ap, sig))
                    ev_key = f"art:{ap}:{sig}"
                    self._pending_artifact_sigs[ev_key] = sig
                    events.append(
                        WatchEvent(
                            kind="attachment",
                            conversation_id=conv_id,
                            file_path=p_res,
                            step_key=ev_key,
                        )
                    )

            for idx, tc in enumerate(tool_calls):
                if not isinstance(tc, dict):
                    continue
                if tc.get("name") == "ask_question":
                    raw_args = tc.get("args")
                    args = raw_args if isinstance(raw_args, dict) else {}
                    questions = _parse_questions_arg(args.get("questions"))
                    for q_idx, q in enumerate(questions):
                        q_text = _sanitize_question_text(q.get("question"), _MAX_QUESTION_TEXT_LEN)
                        raw_opts = q.get("options")
                        options = (
                            [
                                opt
                                for o in raw_opts[:_MAX_QUESTION_OPTIONS]
                                if (opt := _sanitize_question_text(o, _MAX_OPTION_TEXT_LEN))
                            ]
                            if isinstance(raw_opts, list)
                            else []
                        )
                        if not q_text:
                            continue
                        step_key = f"{conv_id}:ask:{step_index}:{idx}:{q_idx}"
                        if self.state.was_step_sent(step_key):
                            continue
                        pq = PendingQuestion(
                            qid=uuid.uuid4().hex[:8],
                            conversation_id=conv_id,
                            question_text=q_text,
                            options=options,
                            is_multi_select=bool(q.get("is_multi_select", False)),
                        )
                        events.append(
                            WatchEvent(
                                kind="question",
                                conversation_id=conv_id,
                                question=pq,
                                step_key=step_key,
                            )
                        )

            # Flush accumulated file changes when the model finishes responding without more edits
            if is_final_response and self._pending_edits.get(conv_id):
                files_map = self._pending_edits.pop(conv_id, {})
                last_edit_step = self._edit_flush_step.pop(conv_id, step_index)
                step_key = f"{conv_id}:changes:{last_edit_step}:{step_index}"
                if files_map and not self.state.was_step_sent(step_key):
                    files_list = [dict(v) for v in sorted(files_map.values(), key=lambda x: x["name"].lower())]
                    for item in files_list:
                        item.pop("counted_from_result", None)
                    pc = PendingChanges(
                        cid=uuid.uuid4().hex[:8],
                        conversation_id=conv_id,
                        files=files_list,
                    )
                    events.append(
                        WatchEvent(
                            kind="file_changes",
                            conversation_id=conv_id,
                            changes=pc,
                            step_key=step_key,
                        )
                    )

            # Detect subagent completion: final no-tool-call reply after send_message to parent
            if not tool_calls:
                with self.state._lock:
                    sinfo = self.state.subagent_topics.get(conv_id)
                if sinfo and sinfo.get("reported_parent"):
                    done_key = f"{conv_id}:sub_done:{step_index}"
                    if not self.state.was_step_sent(done_key):
                        events.append(
                            WatchEvent(
                                kind="subagent_finished",
                                conversation_id=conv_id,
                                subagent_id=conv_id,
                                subagent_role=str(sinfo.get("role") or "Subagent"),
                                parent_conv_id=str(sinfo.get("parent_conv_id") or ""),
                                text=content,
                                step_key=done_key,
                            )
                        )

        elif etype == "GENERIC":
            # Parse edit_file (+A/-D lines) stats from tool result content
            g_content = str(entry.get("content") or "")

            # Detect newly created subagent only when backed by a real invoke_subagent call
            sub_id = _extract_created_subagent_id(g_content)
            queue = self._pending_subagents.get(conv_id)
            if sub_id and queue and sub_id != conv_id:
                sub_meta = await asyncio.to_thread(self.get_conversation_meta, sub_id)
                if sub_meta is not None and not sub_meta.non_top_level:
                    log.debug(
                        "Ignoring non-subagent conversation %s reported by %s",
                        sub_id,
                        conv_id,
                    )
                elif sub_meta is not None and (
                    (sub_meta.parent_conversation_id and sub_meta.parent_conversation_id != conv_id)
                    or (sub_meta.spawner_conversation_id and sub_meta.spawner_conversation_id != conv_id)
                ):
                    log.debug(
                        "Ignoring mismatched parent metadata for subagent %s (conv=%s)",
                        sub_id,
                        conv_id,
                    )
                else:
                    meta = queue.pop(0)
                    sub_key = f"{conv_id}:sub_start:{sub_id}"
                    if not self.state.was_step_sent(sub_key):
                        events.append(
                            WatchEvent(
                                kind="subagent_started",
                                conversation_id=conv_id,
                                subagent_id=sub_id,
                                subagent_role=meta["role"],
                                parent_conv_id=conv_id,
                                step_key=sub_key,
                            )
                        )

            edit_bucket = self._pending_edits.get(conv_id)
            if edit_bucket:
                for raw_fpath, add_n, rem_n in _iter_edit_results(g_content):
                    raw_fpath = raw_fpath.strip().strip('`"\'')
                    if not raw_fpath:
                        continue
                    norm_fpath = await asyncio.to_thread(_resolve_non_strict, raw_fpath)
                    if not norm_fpath:
                        continue
                    p_edit = Path(norm_fpath)
                    if p_edit.is_absolute() and _is_within_dir(p_edit, conv_dir):
                        continue
                    match_key: str | None = norm_fpath if norm_fpath in edit_bucket else None
                    if match_key is None:
                        base_name = p_edit.name
                        name_matches = [
                            k for k, v in edit_bucket.items() if v.get("name") == base_name
                        ]
                        if len(name_matches) == 1:
                            match_key = name_matches[0]
                    if match_key is None:
                        continue
                    item = edit_bucket[match_key]
                    if not item["counted_from_result"]:
                        item["added"] = add_n
                        item["removed"] = rem_n
                        item["counted_from_result"] = True
                    else:
                        item["added"] += add_n
                        item["removed"] += rem_n

            # Append concise intermediate tool result into the current turn spoiler & step card
            if self.state.show_progress and g_content:
                res_line = _format_generic_result_line(g_content)
                if res_line:
                    step_key = f"{conv_id}:prog:{step_index}"
                    if not self.state.was_step_sent(step_key):
                        turn_id = self._turn_ids.setdefault(conv_id, uuid.uuid4().hex[:8])
                        bucket = self._turn_steps.setdefault(conv_id, [])
                        bucket.append(res_line)
                        if len(bucket) > 80:
                            del bucket[:-80]
                        cnt = self._turn_counts.get(conv_id) or 1
                        self._turn_counts[conv_id] = cnt
                        events.append(
                            WatchEvent(
                                kind="progress",
                                conversation_id=conv_id,
                                text=_build_progress_text(bucket),
                                step_key=step_key,
                                turn_id=turn_id,
                                step_count=cnt,
                                is_final=False,
                            )
                        )
                    active_sid = self._active_step_id.get(conv_id)
                    if active_sid and active_sid in self._step_buffers:
                        sbuf = self._step_buffers[active_sid]
                        sbuf["result_lines"].append(res_line)
                        if len(sbuf["result_lines"]) > 20:
                            del sbuf["result_lines"][:-20]
                        events.append(
                            WatchEvent(
                                kind="step_card",
                                conversation_id=conv_id,
                                text=_format_step_card_mdv2(
                                    sbuf["step_num"],
                                    sbuf["thinking"],
                                    sbuf["tool_lines"],
                                    sbuf["result_lines"],
                                    False,
                                ),
                                step_id=active_sid,
                                step_num=sbuf["step_num"],
                                is_update=True,
                                is_final=False,
                            )
                        )

            media_raw = entry.get("media")
            media_list = media_raw if isinstance(media_raw, list) else []
            send_temp = bool(self.state.send_temp_media)
            for media in media_list:
                if not isinstance(media, dict):
                    continue
                uri = media.get("uri")
                if not uri:
                    continue
                validated = await asyncio.to_thread(
                    self._validate_media_path,
                    str(uri),
                    conv_dir,
                    send_temp,
                )
                if validated is None:
                    continue
                p_res, sig = validated
                ap = str(p_res)
                with self.state._lock:
                    already_sent = self.state.sent_artifacts.get(ap) == sig
                if already_sent:
                    continue
                if (ap, sig) in seen_attachments:
                    continue
                seen_attachments.add((ap, sig))
                ev_key = f"art:{ap}:{sig}"
                self._pending_artifact_sigs[ev_key] = sig
                events.append(
                    WatchEvent(
                        kind="attachment",
                        conversation_id=conv_id,
                        file_path=p_res,
                        step_key=ev_key,
                    )
                )

        return events

    async def poll_once(self) -> None:
        async with self._poll_lock:
            for pass_num in range(self.MAX_CONSECUTIVE_POLLS):
                self._pending_repoll = False
                self._wakeup_event.clear()
                await self._poll_once_locked()
                if not self._pending_repoll:
                    self._consecutive_cap_hits = 0
                    return
                if pass_num + 1 < self.MAX_CONSECUTIVE_POLLS:
                    await asyncio.sleep(0)
            # Hit pass cap with another event still pending; yield with brief backoff in run().
            self._consecutive_cap_hits += 1
            self._wakeup_event.set()

    async def _poll_once_locked(self) -> None:
        state_dirty = False
        self._has_deferred_entry = False
        try:
            with self.state._lock:
                mirror_enabled = bool(self.state.mirror_enabled)
                selected = self.state.selected_conversation_id
                send_temp = bool(self.state.send_temp_media)
            if not mirror_enabled:
                # Advance offsets & artifact sigs so toggling mirror back on never replays missed history
                existing_offsets, existing_artifacts, send_temp = self._snapshot_seed_inputs()
                offsets, artifacts = await asyncio.to_thread(
                    self._collect_seed_updates_pure,
                    None,
                    True,
                    existing_offsets,
                    existing_artifacts,
                    send_temp,
                )
                if self._merge_seed_updates(offsets, artifacts, advance_existing=True):
                    state_dirty = True
                return

            try:
                brain_root = await asyncio.to_thread(lambda: self.cfg.brain_dir.resolve(strict=True))
            except (OSError, RuntimeError, ValueError):
                return
            transcripts = await asyncio.to_thread(self._find_transcripts, 25)

            for t_res in transcripts:
                conv_dir = await asyncio.to_thread(
                    self._resolve_verified_conv_dir, t_res, brain_root
                )
                if conv_dir is None:
                    continue
                conv_id = conv_dir.name
                # In forum mode we mirror all active windows & subagents into their dedicated topics
                if not self.cfg.forum_chat_id and selected != "auto" and conv_id != selected:
                    continue

                self._touch_conv(conv_id)
                key = str(t_res)
                with self.state._lock:
                    offset = self.state.transcript_offsets.get(key)
                    if offset is None:
                        # Newly created conversation: read from start
                        offset = 0
                        self.state.transcript_offsets[key] = 0
                        state_dirty = True

                # Read file metadata off the event loop
                st_res = await asyncio.to_thread(_stat_transcript, t_res)
                if st_res is None:
                    continue
                st_ino, st_size = st_res

                prev_ino_size = self._transcript_inodes.get(key)
                rotated = (
                    (prev_ino_size is not None and prev_ino_size[0] != st_ino)
                    or st_size < offset
                )
                if rotated:
                    offset = 0
                    self._clear_conv_buffers(conv_id)
                    with self.state._lock:
                        self.state.transcript_offsets[key] = 0
                    state_dirty = True
                self._transcript_inodes[key] = (st_ino, st_size)

                if st_size > offset:
                    chunk_res = await asyncio.to_thread(
                        _read_transcript_chunk,
                        t_res,
                        offset,
                        _MAX_TRANSCRIPT_CHUNK_BYTES,
                    )
                    if chunk_res is not None:
                        st_ino2, st_size2, chunk, hit_cap, skip_to = chunk_res
                        self._transcript_inodes[key] = (st_ino2, st_size2)
                        if skip_to is not None:
                            log.warning(
                                "Skipping oversized single line (>%d bytes) in %s (%d -> %d)",
                                _MAX_TRANSCRIPT_CHUNK_BYTES,
                                t_res,
                                offset,
                                skip_to,
                            )
                            with self.state._lock:
                                self.state.transcript_offsets[key] = skip_to
                            state_dirty = True
                            if hit_cap:
                                self._pending_repoll = True
                        elif chunk:
                            last_nl = chunk.rfind(b"\n")
                            if last_nl != -1:
                                complete = chunk[: last_nl + 1]
                                consumed = 0
                                for seg in complete.split(b"\n")[:-1]:
                                    raw_bytes = seg + b"\n"
                                    raw_line = raw_bytes.decode("utf-8", errors="replace").strip()
                                    if not raw_line:
                                        consumed += len(raw_bytes)
                                        continue
                                    try:
                                        entry = json.loads(raw_line)
                                    except Exception as exc:
                                        log.warning(
                                            "Skipping invalid JSON line in %s at offset %d (bytes=%d): %s: %s",
                                            t_res,
                                            offset + consumed,
                                            len(raw_bytes),
                                            type(exc).__name__,
                                            exc,
                                        )
                                        consumed += len(raw_bytes)
                                        continue
                                    if not isinstance(entry, dict):
                                        log.warning(
                                            "Skipping non-object JSON line in %s at offset %d (type=%s)",
                                            t_res,
                                            offset + consumed,
                                            type(entry).__name__,
                                        )
                                        consumed += len(raw_bytes)
                                        continue

                                    snap = self._snapshot_conv_state(conv_id)
                                    self._entry_state_dirty = False
                                    self._pending_artifact_sigs.clear()
                                    try:
                                        events = await self.process_entry(
                                            conv_id,
                                            t_res,
                                            entry,
                                            brain_root=brain_root,
                                            conv_dir=conv_dir,
                                        )
                                    except _DeferEntry:
                                        self._restore_conv_state(conv_id, snap)
                                        self._pending_artifact_sigs.clear()
                                        self._has_deferred_entry = True
                                        break
                                    except Exception as exc:
                                        self._restore_conv_state(conv_id, snap)
                                        self._pending_artifact_sigs.clear()
                                        log.warning(
                                            "Skipping malformed entry in %s at offset %d: %s",
                                            t_res,
                                            offset + consumed,
                                            exc,
                                        )
                                        consumed += len(raw_bytes)
                                        continue

                                    line_ok = True
                                    for ev in events:
                                        pre_sig: str | None = None
                                        if ev.kind == "attachment" and ev.file_path is not None:
                                            pre_sig = self._pending_artifact_sigs.pop(ev.step_key, None)
                                            if pre_sig is None:
                                                try:
                                                    pre_sig = await asyncio.to_thread(
                                                        self._artifact_sig, ev.file_path
                                                    )
                                                except OSError:
                                                    continue
                                        try:
                                            await self.on_event(ev)
                                        except Exception:
                                            log.exception(
                                                "Failed dispatching watch event %s for %s",
                                                ev.kind,
                                                conv_id,
                                            )
                                            line_ok = False
                                            break
                                        if ev.kind == "attachment" and ev.file_path is not None:
                                            if pre_sig is not None:
                                                with self.state._lock:
                                                    self.state.sent_artifacts[str(ev.file_path)] = pre_sig
                                        elif ev.step_key:
                                            self.state.mark_step_sent(ev.step_key)
                                        state_dirty = True
                                    self._pending_artifact_sigs.clear()

                                    retry_key = (key, offset + consumed)
                                    if not line_ok:
                                        self._restore_conv_state(conv_id, snap)
                                        retries = self._line_retry_counts.get(retry_key, 0) + 1
                                        if retries >= self.MAX_EVENT_DISPATCH_RETRIES:
                                            self._line_retry_counts.pop(retry_key, None)
                                            log.error(
                                                "Dropping transcript line in %s at offset %d after %d failed dispatches",
                                                t_res,
                                                offset + consumed,
                                                retries,
                                            )
                                            consumed += len(raw_bytes)
                                            continue
                                        self._line_retry_counts[retry_key] = retries
                                        break
                                    self._line_retry_counts.pop(retry_key, None)
                                    if self._entry_state_dirty:
                                        state_dirty = True
                                    consumed += len(raw_bytes)
                                if consumed > 0:
                                    with self.state._lock:
                                        self.state.transcript_offsets[key] = offset + consumed
                                    state_dirty = True
                                if hit_cap and (offset + consumed) < st_size2 and not self._has_deferred_entry:
                                    self._pending_repoll = True

                # Scan conversation brain directory for new/updated settled artifacts
                artifacts_with_sigs = await asyncio.to_thread(
                    self._scan_conv_artifacts_with_sigs,
                    conv_dir,
                    send_temp,
                    _MAX_ARTIFACT_SCAN_MIN_AGE_SEC,
                )
                for art, sig in artifacts_with_sigs:
                    ap = str(art)
                    with self.state._lock:
                        if self.state.sent_artifacts.get(ap) == sig:
                            continue
                    ev = WatchEvent(
                        kind="attachment",
                        conversation_id=conv_id,
                        file_path=art,
                        step_key=f"art:{ap}:{sig}",
                    )
                    try:
                        await self.on_event(ev)
                    except Exception:
                        log.exception("Failed dispatching artifact event %s for %s", ap, conv_id)
                        continue
                    with self.state._lock:
                        self.state.sent_artifacts[ap] = sig
                    state_dirty = True

            self._evict_old_convs()
        finally:
            self._pending_artifact_sigs.clear()
            if state_dirty:
                await asyncio.to_thread(self.state.save)

    async def run(self, fallback_interval_sec: float | None = None) -> None:
        interval = (
            max(0.1, float(fallback_interval_sec))
            if fallback_interval_sec is not None
            else self.cfg.poll_interval_sec
        )
        if not self.state.transcript_offsets:
            existing_offsets, existing_artifacts, send_temp = self._snapshot_seed_inputs()
            offsets, artifacts = await asyncio.to_thread(
                self._collect_seed_updates_pure,
                None,
                False,
                existing_offsets,
                existing_artifacts,
                send_temp,
            )
            if self._merge_seed_updates(offsets, artifacts, advance_existing=False):
                await asyncio.to_thread(self.state.save)
            log.info(
                "Seeded %d existing transcripts and %d artifacts",
                len(self.state.transcript_offsets),
                len(self.state.sent_artifacts),
            )

        while not self._stop_event.is_set():
            self._wakeup_event.clear()
            errored = False
            try:
                await self.poll_once()
            except Exception:
                errored = True
                log.exception("Error in transcript watcher loop")
            if self._stop_event.is_set():
                break
            if errored:
                await asyncio.sleep(min(0.25, interval))
                continue
            if self._wakeup_event.is_set():
                if self._consecutive_cap_hits > 0:
                    await asyncio.sleep(self.POLL_CAP_BACKOFF_SEC)
                else:
                    await asyncio.sleep(0)
                continue
            wait_timeout = min(0.25, interval) if self._has_deferred_entry else interval
            try:
                await asyncio.wait_for(self._wakeup_event.wait(), timeout=wait_timeout)
            except asyncio.TimeoutError:
                pass
