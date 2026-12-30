from __future__ import annotations

import html
import json
import re
from pathlib import Path
from urllib.parse import unquote

TELEGRAM_TEXT_LIMIT = 3900
SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9А-Яа-яЁё._-]+")

_MDV2_TRANS = str.maketrans({ch: "\\" + ch for ch in "_*[]()~`>#+-=|{}.!\\"})
_MDV2_CODE_ESCAPE_RE = re.compile(r"([`\\])")
_MDV2_URL_ESCAPE_RE = re.compile(r"([)\\])")
_SAFE_URL_SCHEMES = ("http://", "https://", "tg://")
_FENCE_OPEN_RE = re.compile(r"^[ \t]{0,3}(?:(`{3,})([^`\n]*)|(~{3,})([^\n]*))$")
_MAX_FENCE_LANG_LEN = 32
_HEADING_RE = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+(.*)$")
_HR_RE = re.compile(r"^[ \t]{0,3}(?:[-*_][ \t]*){3,}$")
_UL_RE = re.compile(r"^([ \t]*)[-*+][ \t]+(.*)$")
_OL_RE = re.compile(r"^([ \t]*)(\d+)\.[ \t]+(.*)$")
_BQ_RE = re.compile(r"^[ \t]{0,3}>[ \t]?(.*)$")
_TABLE_SEP_RE = re.compile(r"^[ \t]*\|?(?:[ \t]*:?-+:?[ \t]*\|)+[ \t]*:?-+:?[ \t]*\|?[ \t]*$")
_SAFE_LANG_RE = re.compile(r"^[A-Za-z0-9_+#.-]+$")
_MAX_CHECKLIST_ITEMS = 200
_MAX_CHECKLIST_TITLE_LEN = 300
_INLINE_TRIGGERS_STYLED = frozenset("\\`![*_~")
_INLINE_TRIGGERS_PLAIN = frozenset("\\`![")


def sanitize_filename(name: str, fallback: str = "file") -> str:
    cleaned = SAFE_FILENAME_RE.sub("_", name.strip()).strip("._")
    if not cleaned:
        return fallback
    if len(cleaned) <= 120:
        return cleaned
    p = Path(cleaned)
    ext = ""
    suffixes = p.suffixes
    if len(suffixes) >= 2:
        compound = "".join(suffixes[-2:])
        if 1 < len(compound) <= 16 and len(cleaned) > len(compound):
            ext = compound
    if not ext and p.stem and 1 < len(p.suffix) <= 16:
        ext = p.suffix
    if not ext:
        return cleaned[:120]
    stem = cleaned[: 120 - len(ext)].rstrip("._")
    if not stem:
        return cleaned[:120]
    return f"{stem}{ext}"


def escape_html(text: str) -> str:
    return html.escape(text, quote=False)


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def escape_mdv2(text: str) -> str:
    return str(text).translate(_MDV2_TRANS)


def escape_mdv2_code(text: str) -> str:
    return _MDV2_CODE_ESCAPE_RE.sub(r"\\\1", str(text))


def escape_mdv2_url(url: str) -> str:
    return _MDV2_URL_ESCAPE_RE.sub(r"\\\1", str(url))


def mdv2_bold(text: str) -> str:
    s = str(text)
    return f"*{escape_mdv2(s)}*" if s else ""


def mdv2_italic(text: str) -> str:
    s = str(text)
    return f"_{escape_mdv2(s)}_" if s else ""


def mdv2_code(text: str) -> str:
    return f"`{escape_mdv2_code(str(text))}`"


def _match_fence_open(line: str) -> tuple[str, str] | None:
    m = _FENCE_OPEN_RE.match(line)
    if not m:
        return None
    if m.group(1) is not None:
        return m.group(1), m.group(2)
    return m.group(3), m.group(4)


def _normalize_fence_lang(lang: str) -> str:
    raw = (lang or "").strip()
    clean_lang = raw.split()[0] if raw else ""
    if clean_lang and not _SAFE_LANG_RE.match(clean_lang):
        clean_lang = re.sub(r"[^A-Za-z0-9_+-]", "", clean_lang)
    if len(clean_lang) > _MAX_FENCE_LANG_LEN:
        return ""
    return clean_lang


def _sanitize_mdv2_url(url: str) -> str:
    """Validate scheme, reject control chars, and percent-encode spaces in URLs."""
    u = str(url or "").strip()
    if not u.lower().startswith(_SAFE_URL_SCHEMES):
        return ""
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in u):
        return ""
    return u.replace(" ", "%20")


def _strip_link_title(raw_url: str) -> str:
    s = raw_url.strip()
    if not s:
        return ""
    if s.startswith("<"):
        gt = s.find(">")
        if gt != -1:
            return s[1:gt].strip()
    last = s[-1]
    if last not in ('"', "'", ")"):
        return s
    end = len(s) - 1
    if last in ('"', "'"):
        start = s.rfind(last, 0, end)
        if start <= 0 or not s[start - 1].isspace():
            return s
        return s[:start].rstrip()
    # Parenthesized title: find earliest `(` after the last inner `)` preceded by whitespace.
    prev_close = s.rfind(")", 0, end)
    pos = s.find("(", max(1, prev_close + 1), end)
    while pos != -1:
        if s[pos - 1].isspace():
            return s[:pos].rstrip()
        pos = s.find("(", pos + 1, end)
    return s


def _strip_heading_content(raw_body: str) -> str:
    s = raw_body.rstrip(" \t")
    without_hashes = s.rstrip("#")
    if len(without_hashes) < len(s):
        if not without_hashes:
            return ""
        if without_hashes[-1] in (" ", "\t"):
            s = without_hashes.rstrip(" \t")
    return s.strip()


def mdv2_pre(text: str, lang: str = "") -> str:
    clean_lang = _normalize_fence_lang(lang)
    body = escape_mdv2_code(str(text))
    return f"```{clean_lang}\n{body}\n```" if body else "```\n```"


def mdv2_link(label: str, url: str) -> str:
    raw_u = str(url or "").strip()
    lbl = str(label or "").strip() or raw_u
    safe_u = _sanitize_mdv2_url(raw_u)
    if safe_u:
        return f"[{escape_mdv2(lbl)}]({escape_mdv2_url(safe_u)})"
    return mdv2_code(lbl)


def mdv2_blockquote(text: str) -> str:
    raw = str(text)
    if not raw:
        return ""
    lines = raw.splitlines() or [""]
    return "\n".join(f">{escape_mdv2(ln)}" for ln in lines)


def mdv2_expandable_blockquote(text: str) -> str:
    raw = str(text)
    if not raw:
        return ""
    lines = raw.splitlines() or [""]
    if len(lines) == 1:
        return f"**>{escape_mdv2(lines[0])}||"
    out = [f"**>{escape_mdv2(lines[0])}"]
    for ln in lines[1:-1]:
        out.append(f">{escape_mdv2(ln)}")
    out.append(f">{escape_mdv2(lines[-1])}||")
    return "\n".join(out)


CHECKLIST_STATUSES = {"pending", "in_progress", "done", "skipped", "failed"}
CHECKLIST_TERMINAL_STATUSES = {"done", "skipped", "failed"}


def parse_update_steps_arg(raw_steps: object) -> list[dict[str, str]]:
    """Parse update_steps tool call `steps` argument (JSON string or list) into normalized items."""
    items = raw_steps
    if isinstance(items, str):
        try:
            items = json.loads(items)
        except Exception:
            return []
    if not isinstance(items, list):
        return []
    out: list[dict[str, str]] = []
    for raw in items[:_MAX_CHECKLIST_ITEMS]:
        if not isinstance(raw, dict):
            continue
        raw_title = str(raw.get("title") or "").strip()
        if len(raw_title) > _MAX_CHECKLIST_TITLE_LEN * 2:
            raw_title = raw_title[: _MAX_CHECKLIST_TITLE_LEN * 2]
        title = " ".join(raw_title.split())
        if not title:
            continue
        if len(title) > _MAX_CHECKLIST_TITLE_LEN:
            title = title[: _MAX_CHECKLIST_TITLE_LEN - 1].rstrip() + "…"
        status = str(raw.get("status") or "pending").strip().lower()
        if status not in CHECKLIST_STATUSES:
            status = "pending"
        out.append({"title": title, "status": status})
    return out


def checklist_all_terminal(steps: list[dict[str, str]]) -> bool:
    return bool(steps) and all(s.get("status") in CHECKLIST_TERMINAL_STATUSES for s in steps)


def _escape_mdv2_prefix_fit(
    text: str,
    budget_utf16: int,
    *,
    escaper=escape_mdv2,
    prefer_break: bool = False,
    prefer_newline: bool = False,
) -> tuple[str, str, bool]:
    """Take the longest prefix of `text` whose escaped form fits within `budget_utf16`.

    Returns `(escaped_chunk, remainder, consumed_break)`.
    """
    if budget_utf16 <= 0 or not text:
        return "", text, False
    out_parts: list[str] = []
    used_u16 = 0
    idx = 0
    n = len(text)
    last_nl_idx = -1
    last_nl_parts = -1
    last_nl_u16 = 0
    last_ws_idx = -1
    last_ws_parts = -1
    last_ws_u16 = 0

    while idx < n:
        ch = text[idx]
        esc = escaper(ch)
        esc_u16 = utf16_len(esc)
        if used_u16 + esc_u16 > budget_utf16:
            break
        if ch == "\n":
            last_nl_idx = idx
            last_nl_parts = len(out_parts)
            last_nl_u16 = used_u16
        elif ch == " ":
            last_ws_idx = idx
            last_ws_parts = len(out_parts)
            last_ws_u16 = used_u16
        out_parts.append(esc)
        used_u16 += esc_u16
        idx += 1

    if idx == 0:
        return "", text, False
    if idx == n:
        return "".join(out_parts), "", False

    min_u16 = budget_utf16 // 3
    if prefer_newline and last_nl_idx > 0 and last_nl_u16 >= min_u16:
        return "".join(out_parts[:last_nl_parts]), text[last_nl_idx + 1 :], True
    if prefer_break:
        if last_nl_idx > 0 and last_nl_u16 >= min_u16:
            return "".join(out_parts[:last_nl_parts]), text[last_nl_idx + 1 :], True
        if last_ws_idx > 0 and last_ws_u16 >= min_u16:
            return "".join(out_parts[:last_ws_parts]), text[last_ws_idx + 1 :], True
    return "".join(out_parts), text[idx:], False


def _format_checklist_item_mdv2(title: str, status: str) -> str:
    if not title:
        if status == "done":
            return "✅"
        if status == "in_progress":
            return "🔄"
        if status == "skipped":
            return "⏭"
        if status == "failed":
            return "❌"
        return "○"
    esc = escape_mdv2(title)
    if status == "done":
        return f"✅ ~{esc}~"
    if status == "in_progress":
        return f"🔄 *{esc}*"
    if status == "skipped":
        return f"⏭ ~{esc}~"
    if status == "failed":
        return f"❌ *{esc}*"
    return f"○ {esc}"


def format_checklist_mdv2(steps: list[dict[str, str]], max_utf16: int = 3900) -> str:
    """Format an update_steps live task checklist in Telegram MarkdownV2."""
    if not steps or max_utf16 <= 0:
        return ""
    total = len(steps)
    done_n = sum(1 for s in steps if s.get("status") == "done")
    skipped_n = sum(1 for s in steps if s.get("status") == "skipped")
    failed_n = sum(1 for s in steps if s.get("status") == "failed")
    all_done = checklist_all_terminal(steps)

    if all_done:
        if failed_n > 0:
            hdr_icon, hdr_label = "⚠️", "План завершён"
        elif done_n == 0 and skipped_n > 0:
            hdr_icon, hdr_label = "⏭", "План пропущен"
        else:
            hdr_icon, hdr_label = "✅", "План выполнен"
    else:
        hdr_icon, hdr_label = "📋", "План задач"

    meta_parts = [f"{done_n}/{total}"]
    if skipped_n:
        meta_parts.append(f"⏭ {skipped_n}")
    if failed_n:
        meta_parts.append(f"❌ {failed_n}")
    meta_text = " · ".join(meta_parts)
    header = f"{hdr_icon} {mdv2_bold(hdr_label)} · {mdv2_italic(meta_text)}"

    def truncate_title(raw_title: str, max_title_len: int | None) -> str:
        t = str(raw_title or "")
        if max_title_len is None or len(t) <= max_title_len:
            return t
        if max_title_len <= 0:
            return ""
        if max_title_len == 1:
            return "…"
        return t[: max_title_len - 1].rstrip() + "…"

    def render(
        max_title_len: int | None,
        limit_items: int | None = None,
        include_more: bool = True,
    ) -> str:
        shown = steps if limit_items is None else steps[:limit_items]
        lines: list[str] = []
        for s in shown:
            t = truncate_title(str(s.get("title") or ""), max_title_len)
            lines.append(_format_checklist_item_mdv2(t, str(s.get("status") or "pending")))
        if include_more and limit_items is not None and len(steps) > limit_items:
            lines.append(mdv2_italic(f"… ещё {len(steps) - limit_items}"))
        return f"{header}\n\n" + "\n".join(lines)

    rendered = render(None)
    if utf16_len(rendered) <= max_utf16:
        return rendered
    for cap in (200, 120, 80, 50):
        rendered = render(cap)
        if utf16_len(rendered) <= max_utf16:
            return rendered
    lo = 1
    hi = len(steps) - 1
    best_rendered = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = render(50, limit_items=mid)
        if utf16_len(cand) <= max_utf16:
            best_rendered = cand
            lo = mid + 1
        else:
            hi = mid - 1
    if best_rendered:
        return best_rendered
    for include_more in (True, False):
        for cap in (30, 20, 12, 8, 5, 3, 2, 1, 0):
            rendered = render(cap, limit_items=1, include_more=include_more)
            if utf16_len(rendered) <= max_utf16:
                return rendered
    if utf16_len(header) <= max_utf16:
        return header
    plain_header = f"{hdr_icon} {hdr_label} · {meta_text}"
    fitted, _, _ = _escape_mdv2_prefix_fit(plain_header, max_utf16)
    return fitted


def _unescape_mdv2_code(text: str) -> str:
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n and text[i + 1] in ("`", "\\"):
            out.append(text[i + 1])
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _unescape_mdv2_url(text: str) -> str:
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n and text[i + 1] in (")", "\\"):
            out.append(text[i + 1])
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _find_mdv2_unescaped_delim(text: str, start: int, open_ch: str, close_ch: str) -> int:
    """Find matching unescaped closing delimiter in MarkdownV2 text."""
    depth = 0
    i = start
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if open_ch and ch == open_ch:
            depth += 1
        elif ch == close_ch:
            if depth == 0:
                return i
            depth -= 1
        i += 1
    return -1


def _find_mdv2_code_close(text: str, start: int, marker: str) -> int:
    mlen = len(marker)
    i = start
    n = len(text)
    while i <= n - mlen:
        ch = text[i]
        if ch == "\\" and i + 1 < n and text[i + 1] in ("`", "\\"):
            i += 2
            continue
        if text.startswith(marker, i):
            return i
        i += 1
    return -1


def _mdv2_inline_to_plain(s: str) -> str:
    out: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "\\" and i + 1 < n and s[i + 1] in "_*[]()~`>#+-=|{}.!\\":
            out.append(s[i + 1])
            i += 2
            continue
        if ch == "`":
            close = _find_mdv2_code_close(s, i + 1, "`")
            if close != -1:
                out.append(_unescape_mdv2_code(s[i + 1 : close]))
                i = close + 1
                continue
            i += 1
            continue
        if ch == "[":
            rb = _find_mdv2_unescaped_delim(s, i + 1, "[", "]")
            if rb != -1 and rb + 1 < n and s[rb + 1] == "(":
                rp = _find_mdv2_unescaped_delim(s, rb + 2, "(", ")")
                if rp != -1:
                    lbl = _mdv2_inline_to_plain(s[i + 1 : rb])
                    url = _unescape_mdv2_url(s[rb + 2 : rp])
                    out.append(f"{lbl} ({url})")
                    i = rp + 1
                    continue
        if ch in "*_~":
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def mdv2_to_plain_fallback(mdv2_text: str) -> str:
    """Best-effort strip of MarkdownV2 syntax for plain-text fallback on parse errors."""
    s = str(mdv2_text)
    out: list[str] = []
    i = 0
    n = len(s)
    seg_start = 0

    def flush_non_code(end: int, at_line_start: bool) -> None:
        if end <= seg_start:
            return
        seg = s[seg_start:end]
        if at_line_start:
            seg = re.sub(r"^\*\*>", "", seg, flags=re.M)
            seg = re.sub(r"(?<!\\)((?:\\\\)*)\|\|$", r"\1", seg, flags=re.M)
            seg = re.sub(r"^>", "", seg, flags=re.M)
        else:
            nl = seg.find("\n")
            if nl == -1:
                seg = re.sub(r"(?<!\\)((?:\\\\)*)\|\|$", r"\1", seg)
            else:
                head = re.sub(r"(?<!\\)((?:\\\\)*)\|\|$", r"\1", seg[: nl + 1], flags=re.M)
                tail = seg[nl + 1 :]
                tail = re.sub(r"^\*\*>", "", tail, flags=re.M)
                tail = re.sub(r"(?<!\\)((?:\\\\)*)\|\|$", r"\1", tail, flags=re.M)
                tail = re.sub(r"^>", "", tail, flags=re.M)
                seg = head + tail
        out.append(_mdv2_inline_to_plain(seg))

    seg_at_line_start = True
    while i < n:
        ch = s[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if s.startswith("```", i):
            flush_non_code(i, seg_at_line_start)
            body_start = i + 3
            m_lang = re.match(r"[A-Za-z0-9_+#.-]*\n", s[body_start:])
            if m_lang:
                body_start += m_lang.end()
            close = _find_mdv2_code_close(s, body_start, "```")
            if close != -1:
                out.append(_unescape_mdv2_code(s[body_start:close]))
                i = close + 3
            else:
                out.append(_unescape_mdv2_code(s[body_start:]))
                i = n
            seg_start = i
            seg_at_line_start = i > 0 and s[i - 1] == "\n"
            continue
        i += 1

    flush_non_code(n, seg_at_line_start)
    return "".join(out)


def _is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


class _InlineScanState:
    __slots__ = (
        "text",
        "n",
        "no_delim_from",
        "bracket_match",
        "paren_match",
        "suffix_max_ticks",
        "_tick_misses",
    )

    def __init__(self, text: str) -> None:
        self.text = text
        self.n = len(text)
        self.no_delim_from: dict[tuple[str, bool], int] = {}
        self.bracket_match: dict[int, int] | None = None
        self.paren_match: dict[int, int] | None = None
        self.suffix_max_ticks: list[int] | None = None
        self._tick_misses = 0

    def _ensure_suffix_max_ticks(self) -> list[int]:
        arr = self.suffix_max_ticks
        if arr is not None:
            return arr
        text = self.text
        n = self.n
        arr = [0] * (n + 1)
        run = 0
        best = 0
        for idx in range(n - 1, -1, -1):
            if text[idx] == "`":
                run += 1
                if run > best:
                    best = run
            else:
                run = 0
            arr[idx] = best
        self.suffix_max_ticks = arr
        return arr

    def find_tick_close(self, tick_len: int, tick_end: int) -> int:
        if tick_end >= self.n:
            return -1
        if self.suffix_max_ticks is not None and self.suffix_max_ticks[tick_end] < tick_len:
            return -1
        close = self.text.find("`" * tick_len, tick_end)
        if close == -1:
            self._tick_misses += 1
            if self._tick_misses >= 2:
                self._ensure_suffix_max_ticks()
        return close

    def find_closing_bracket(self, open_idx: int) -> int:
        bm = self.bracket_match
        if bm is None:
            bm = {}
            stack: list[int] = []
            text = self.text
            n = self.n
            j = 0
            while j < n:
                c = text[j]
                if c == "\\" and j + 1 < n:
                    j += 2
                    continue
                if c == "`":
                    te = j
                    while te < n and text[te] == "`":
                        te += 1
                    tick_len = te - j
                    close = self.find_tick_close(tick_len, te)
                    j = close + tick_len if close != -1 else te
                    continue
                if c == "[":
                    stack.append(j)
                elif c == "]" and stack:
                    bm[stack.pop()] = j
                j += 1
            self.bracket_match = bm
        return bm.get(open_idx, -1)

    def find_balanced_paren(self, open_idx: int) -> int:
        pm = self.paren_match
        if pm is None:
            pm = {}
            stack: list[int] = []
            text = self.text
            n = self.n
            j = 0
            while j < n:
                c = text[j]
                if c == "\\" and j + 1 < n:
                    j += 2
                    continue
                if c == "(":
                    stack.append(j)
                elif c == ")" and stack:
                    pm[stack.pop()] = j
                j += 1
            self.paren_match = pm
        return pm.get(open_idx, -1)

    def find_closing_delim(self, start: int, delim: str, word_bound: bool = False) -> int:
        key = (delim, word_bound)
        miss_from = self.no_delim_from.get(key)
        if miss_from is not None and start >= miss_from:
            return -1
        res = _find_closing_delim(self.text, start, delim, word_bound=word_bound, _state=self)
        if res == -1 and (miss_from is None or start < miss_from):
            self.no_delim_from[key] = start
        return res


def _find_closing_delim(
    text: str,
    start: int,
    delim: str,
    word_bound: bool = False,
    *,
    _state: _InlineScanState | None = None,
) -> int:
    n = len(text)
    dlen = len(delim)
    i = start
    single_star_open = False
    while i <= n - dlen:
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == "`":
            # Skip inline code span so delimiters inside code don't match prematurely
            tick_end = i
            while tick_end < n and text[tick_end] == "`":
                tick_end += 1
            tick_len = tick_end - i
            close = (
                _state.find_tick_close(tick_len, tick_end)
                if _state is not None
                else text.find("`" * tick_len, tick_end)
            )
            if close != -1:
                i = close + tick_len
                continue
            i = tick_end
            continue
        if delim == "*" and text[i] == "*":
            run_end = i
            while run_end < n and text[run_end] == "*":
                run_end += 1
            run_len = run_end - i
            prev_ch = text[i - 1] if i > 0 else ""
            if run_len % 2 == 0:
                i = run_end
                continue
            cand = run_end - 1
            if prev_ch and prev_ch.isspace():
                i = run_end
                continue
            if cand > start:
                return cand
            i = run_end
            continue
        if delim == "**" and text[i] == "*":
            run_end = i
            while run_end < n and text[run_end] == "*":
                run_end += 1
            run_len = run_end - i
            if run_len == 1:
                single_star_open = not single_star_open
                i = run_end
                continue
            prev_ch = text[i - 1] if i > 0 else ""
            if prev_ch and prev_ch.isspace():
                i = run_end
                continue
            if run_len >= 3 and single_star_open:
                cand = run_end - 2
                if cand > start:
                    return cand
            if i > start:
                return i
            i = run_end
            continue
        if text.startswith(delim, i):
            prev_ch = text[i - 1] if i > 0 else ""
            next_ch = text[i + dlen] if i + dlen < n else ""
            if prev_ch and prev_ch.isspace():
                i += 1
                continue
            if word_bound and next_ch and _is_word_char(next_ch):
                i += 1
                continue
            if i > start:
                return i
        i += 1
    return -1


def _find_closing_bracket(text: str, start: int) -> int:
    depth = 0
    i = start
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "`":
            tick_end = i
            while tick_end < n and text[tick_end] == "`":
                tick_end += 1
            tick_len = tick_end - i
            close = text.find("`" * tick_len, tick_end)
            if close != -1:
                i = close + tick_len
                continue
            i = tick_end
            continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            if depth == 0:
                return i
            depth -= 1
        i += 1
    return -1


def _strip_inline_markers_for_label(raw_label: str) -> str:
    """Strip unescaped formatting markers while unescaping markdown escapes like \\*."""
    out: list[str] = []
    i = 0
    n = len(raw_label)
    while i < n:
        ch = raw_label[i]
        if ch == "\\" and i + 1 < n and raw_label[i + 1] in "\\`*_~[]()#+-=|{}.!>":
            out.append(raw_label[i + 1])
            i += 2
            continue
        if ch == "`":
            tick_end = i
            while tick_end < n and raw_label[tick_end] == "`":
                tick_end += 1
            tick_len = tick_end - i
            close = raw_label.find("`" * tick_len, tick_end)
            if close != -1:
                code_body = raw_label[tick_end:close]
                if len(code_body) >= 2 and code_body[0] == " " and code_body[-1] == " " and code_body.strip():
                    code_body = code_body[1:-1]
                out.append(code_body)
                i = close + tick_len
                continue
            i = tick_end
            continue
        if ch in "*_~":
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out).strip()


def _find_balanced_paren(text: str, start: int) -> int:
    depth = 0
    i = start
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            if depth == 0:
                return i
            depth -= 1
        i += 1
    return -1


def _inline_to_mdv2(
    text: str,
    *,
    allow_nested_style: bool = True,
    _active_styles: frozenset[str] = frozenset(),
) -> str:
    """Single-pass inline Markdown -> Telegram MarkdownV2 converter."""
    out: list[str] = []
    i = 0
    n = len(text)
    state = _InlineScanState(text)
    triggers = _INLINE_TRIGGERS_STYLED if allow_nested_style else _INLINE_TRIGGERS_PLAIN

    while i < n:
        plain_end = i
        while plain_end < n and text[plain_end] not in triggers:
            plain_end += 1
        if plain_end > i:
            out.append(escape_mdv2(text[i:plain_end]))
            i = plain_end
            if i >= n:
                break

        ch = text[i]

        # Backslash escape in source markdown
        if ch == "\\" and i + 1 < n and text[i + 1] in "\\`*_~[]()#+-=|{}.!>":
            out.append(escape_mdv2(text[i + 1]))
            i += 2
            continue

        # Inline code span (`...` or ``...``)
        if ch == "`":
            tick_end = i
            while tick_end < n and text[tick_end] == "`":
                tick_end += 1
            tick_len = tick_end - i
            close = state.find_tick_close(tick_len, tick_end)
            if close != -1:
                code_body = text[tick_end:close]
                if len(code_body) >= 2 and code_body[0] == " " and code_body[-1] == " " and code_body.strip():
                    code_body = code_body[1:-1]
                out.append(f"`{escape_mdv2_code(code_body)}`")
                i = close + tick_len
                continue
            out.append(escape_mdv2(text[i:tick_end]))
            i = tick_end
            continue

        # Image ![alt](url "title")
        if ch == "!" and i + 1 < n and text[i + 1] == "[":
            rb = state.find_closing_bracket(i + 1)
            if rb != -1 and rb + 1 < n and text[rb + 1] == "(":
                rp = state.find_balanced_paren(rb + 1)
                if rp != -1:
                    alt = _strip_inline_markers_for_label(text[i + 2 : rb])
                    url = _strip_link_title(text[rb + 2 : rp])
                    safe_url = _sanitize_mdv2_url(url)
                    if safe_url:
                        label = f"🖼 {alt or 'image'}"
                        out.append(f"[{escape_mdv2(label)}]({escape_mdv2_url(safe_url)})")
                    else:
                        local_path = unquote(url.removeprefix("file://").split("#", 1)[0].split("?", 1)[0])
                        fallback = alt or Path(local_path).name or "image"
                        out.append(f"🖼 {escape_mdv2(fallback)}")
                    i = rp + 1
                    continue

        # Link [label](url "title")
        if ch == "[":
            rb = state.find_closing_bracket(i)
            if rb != -1 and rb + 1 < n and text[rb + 1] == "(":
                rp = state.find_balanced_paren(rb + 1)
                if rp != -1:
                    raw_label = text[i + 1 : rb].strip()
                    url = _strip_link_title(text[rb + 2 : rp])
                    clean_lbl = _strip_inline_markers_for_label(raw_label) or url
                    safe_url = _sanitize_mdv2_url(url)
                    if safe_url:
                        out.append(f"[{escape_mdv2(clean_lbl)}]({escape_mdv2_url(safe_url)})")
                    else:
                        out.append(mdv2_code(clean_lbl))
                    i = rp + 1
                    continue

        if allow_nested_style:
            prev_ch = text[i - 1] if i > 0 else ""

            # Bold + Italic ***...***
            if (
                "bold" not in _active_styles
                and "italic" not in _active_styles
                and text.startswith("***", i)
                and i + 3 < n
                and not text[i + 3].isspace()
            ):
                end = state.find_closing_delim(i + 3, "***")
                if end != -1:
                    inner = _inline_to_mdv2(
                        text[i + 3 : end],
                        allow_nested_style=True,
                        _active_styles=_active_styles | {"bold", "italic"},
                    )
                    out.append(f"*_{inner}_*")
                    i = end + 3
                    continue

            # Bold **...**
            if (
                "bold" not in _active_styles
                and text.startswith("**", i)
                and i + 2 < n
                and not text[i + 2].isspace()
            ):
                end = state.find_closing_delim(i + 2, "**")
                if end != -1:
                    inner = _inline_to_mdv2(
                        text[i + 2 : end],
                        allow_nested_style=True,
                        _active_styles=_active_styles | {"bold"},
                    )
                    out.append(f"*{inner}*")
                    i = end + 2
                    continue

            # Bold __...__ (strict word boundary and skip bare ASCII dunders like __init__)
            if (
                "bold" not in _active_styles
                and text.startswith("__", i)
                and not (prev_ch and _is_word_char(prev_ch))
                and i + 2 < n
                and not text[i + 2].isspace()
            ):
                end = state.find_closing_delim(i + 2, "__", word_bound=True)
                if end != -1 and not re.match(r"^[A-Za-z0-9_]+$", text[i + 2 : end]):
                    inner = _inline_to_mdv2(
                        text[i + 2 : end],
                        allow_nested_style=True,
                        _active_styles=_active_styles | {"bold"},
                    )
                    out.append(f"*{inner}*")
                    i = end + 2
                    continue

            # Strikethrough ~~...~~
            if (
                "strike" not in _active_styles
                and text.startswith("~~", i)
                and i + 2 < n
                and not text[i + 2].isspace()
            ):
                end = state.find_closing_delim(i + 2, "~~")
                if end != -1:
                    inner = _inline_to_mdv2(
                        text[i + 2 : end],
                        allow_nested_style=True,
                        _active_styles=_active_styles | {"strike"},
                    )
                    out.append(f"~{inner}~")
                    i = end + 2
                    continue

            # Italic *...* (single *, non-space inside)
            if (
                "italic" not in _active_styles
                and ch == "*"
                and (i + 1 < n and text[i + 1] != "*" and not text[i + 1].isspace())
                and (not prev_ch or prev_ch.isspace() or prev_ch in "([{\"'«")
            ):
                end = state.find_closing_delim(i + 1, "*")
                if end != -1:
                    inner = _inline_to_mdv2(
                        text[i + 1 : end],
                        allow_nested_style=True,
                        _active_styles=_active_styles | {"italic"},
                    )
                    out.append(f"_{inner}_")
                    i = end + 1
                    continue

            # Italic _..._ (strict word boundary so snake_case stays literal)
            if (
                "italic" not in _active_styles
                and ch == "_"
                and not (prev_ch and _is_word_char(prev_ch))
                and i + 1 < n
                and text[i + 1] != "_"
                and not text[i + 1].isspace()
            ):
                end = state.find_closing_delim(i + 1, "_", word_bound=True)
                if end != -1:
                    inner = _inline_to_mdv2(
                        text[i + 1 : end],
                        allow_nested_style=True,
                        _active_styles=_active_styles | {"italic"},
                    )
                    out.append(f"_{inner}_")
                    i = end + 1
                    continue

        out.append(escape_mdv2(ch))
        i += 1

    return "".join(out)


def _is_table_body_line(line: str, expect_leading_pipe: bool) -> bool:
    stripped = line.strip()
    if not stripped or "|" not in stripped:
        return False
    if expect_leading_pipe and not stripped.startswith("|"):
        return False
    if _match_fence_open(line) or _HEADING_RE.match(line) or _BQ_RE.match(line):
        return False
    if _UL_RE.match(line) or _OL_RE.match(line):
        return False
    return True


def markdown_to_mdv2(text: str) -> str:
    """Convert standard Markdown (e.g. Antigravity replies) to Telegram MarkdownV2."""
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = raw.split("\n")
    out: list[str] = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]

        # Fenced code block
        fence_info = _match_fence_open(line)
        if fence_info is not None:
            fence, lang = fence_info
            fence_char = fence[0]
            fence_len = len(fence)
            code_lines: list[str] = []
            i += 1
            close_re = re.compile(rf"^[ \t]{{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$")
            while i < n and not close_re.match(lines[i]):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            out.append(mdv2_pre("\n".join(code_lines), lang))
            continue

        # Markdown table block (header | sep | rows) -> monospace pre block for readability
        if (
            "|" in line
            and not _HEADING_RE.match(line)
            and not _BQ_RE.match(line)
            and i + 1 < n
            and _TABLE_SEP_RE.match(lines[i + 1])
        ):
            expect_leading_pipe = line.lstrip().startswith("|")
            table_lines = [line, lines[i + 1]]
            i += 2
            while i < n and _is_table_body_line(lines[i], expect_leading_pipe):
                table_lines.append(lines[i])
                i += 1
            out.append(mdv2_pre("\n".join(table_lines)))
            continue

        # Heading
        m_h = _HEADING_RE.match(line)
        if m_h:
            heading_text = _strip_heading_content(m_h.group(1))
            if heading_text:
                body = _inline_to_mdv2(heading_text, allow_nested_style=False)
                out.append(f"*{body}*")
            else:
                out.append("")
            i += 1
            continue

        # Horizontal rule
        if _HR_RE.match(line):
            out.append(escape_mdv2("──────────"))
            i += 1
            continue

        # Blockquote
        m_bq = _BQ_RE.match(line)
        if m_bq:
            while i < n:
                mb = _BQ_RE.match(lines[i])
                if not mb:
                    break
                out.append(f">{_inline_to_mdv2(mb.group(1))}")
                i += 1
            continue

        # Unordered list
        m_ul = _UL_RE.match(line)
        if m_ul:
            indent = m_ul.group(1)
            out.append(f"{indent}• {_inline_to_mdv2(m_ul.group(2))}")
            i += 1
            continue

        # Ordered list
        m_ol = _OL_RE.match(line)
        if m_ol:
            indent, num, rest = m_ol.group(1), m_ol.group(2), m_ol.group(3)
            out.append(f"{indent}{num}\\. {_inline_to_mdv2(rest)}")
            i += 1
            continue

        # Normal line
        out.append(_inline_to_mdv2(line))
        i += 1

    return "\n".join(out)


def _split_markdown_blocks(raw: str, limit: int, *, first_limit: int | None = None) -> list[str]:
    """Split raw Markdown into chunks without breaking fenced code blocks."""
    limit = max(1, limit)
    cur_limit = max(1, first_limit) if first_limit is not None else limit
    text = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return []
    if len(text) <= cur_limit:
        return [text]

    lines = text.split("\n")
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    in_fence = False
    fence_marker = ""
    fence_lang = ""
    close_re: re.Pattern[str] | None = None
    cur_fence_has_body = False
    cur_is_reopened_fence = False

    def emit_chunk(chunk_text: str) -> None:
        nonlocal cur_limit
        if chunk_text:
            chunks.append(chunk_text)
            cur_limit = limit

    def flush(*, reopen: bool) -> None:
        nonlocal cur, cur_len, cur_fence_has_body, cur_is_reopened_fence
        if not cur:
            return
        if in_fence:
            if cur_fence_has_body:
                cur.append(fence_marker)
                emit_chunk("\n".join(cur))
            elif not cur_is_reopened_fence and not reopen:
                emit_chunk("\n".join(cur))
            if reopen:
                opener = f"{fence_marker}{fence_lang}"
                cur = [opener]
                cur_len = len(opener) + 1
                cur_fence_has_body = False
                cur_is_reopened_fence = True
            else:
                cur = []
                cur_len = 0
                cur_fence_has_body = False
                cur_is_reopened_fence = False
        else:
            chunk = "\n".join(cur).strip()
            if chunk:
                emit_chunk(chunk)
            cur = []
            cur_len = 0

    for ln in lines:
        if not in_fence:
            fence_info = _match_fence_open(ln)
            if fence_info is not None:
                raw_marker, raw_lang = fence_info
                norm_lang = _normalize_fence_lang(raw_lang)
                opener = f"{raw_marker}{norm_lang}" if len(ln) > cur_limit else ln
                if cur and cur_len + len(opener) + 1 > cur_limit:
                    flush(reopen=False)
                in_fence = True
                fence_marker = raw_marker
                fence_lang = norm_lang
                close_re = re.compile(
                    rf"^[ \t]{{0,3}}{re.escape(fence_marker[0])}{{{len(fence_marker)},}}[ \t]*$"
                )
                cur = [opener]
                cur_len = len(opener) + 1
                cur_fence_has_body = False
                cur_is_reopened_fence = False
                continue

            add_len = len(ln) + 1
            if cur and cur_len + add_len > cur_limit:
                flush(reopen=False)
            if len(ln) > cur_limit:
                rem = ln
                while len(rem) > cur_limit:
                    cut = rem.rfind(" ", 0, cur_limit)
                    if cut < max(1, cur_limit // 3):
                        cut = cur_limit
                    part = rem[:cut].rstrip()
                    if part:
                        if cur and cur_len + len(part) + 1 > cur_limit:
                            flush(reopen=False)
                        cur.append(part)
                        cur_len += len(part) + 1
                        flush(reopen=False)
                    rem = rem[cut:].lstrip()
                if rem:
                    cur.append(rem)
                    cur_len += len(rem) + 1
            else:
                cur.append(ln)
                cur_len += add_len
            continue

        # Inside fenced code block
        if close_re is not None and close_re.match(ln):
            if cur_fence_has_body or not cur_is_reopened_fence:
                cur.append(ln)
                emit_chunk("\n".join(cur))
            cur = []
            cur_len = 0
            in_fence = False
            fence_marker = ""
            fence_lang = ""
            close_re = None
            cur_fence_has_body = False
            cur_is_reopened_fence = False
            continue

        add_len = len(ln) + 1
        close_overhead = len(fence_marker) + 1
        if cur_fence_has_body and cur_len + add_len + close_overhead > cur_limit:
            flush(reopen=True)

        header_len = len(cur[0]) + 1 if cur else 0
        body_budget = max(1, cur_limit - header_len - close_overhead)
        if len(ln) > body_budget:
            rem = ln
            while len(rem) > body_budget:
                cut = rem.rfind(" ", 0, body_budget)
                if cut < max(1, body_budget // 3) or not rem[:cut].strip():
                    cut = body_budget
                    part = rem[:cut]
                    rem = rem[cut:]
                else:
                    part = rem[:cut]
                    rem = rem[cut + 1 :]
                cur.append(part)
                cur_len += len(part) + 1
                cur_fence_has_body = True
                flush(reopen=True)
                header_len = len(cur[0]) + 1 if cur else 0
                body_budget = max(1, cur_limit - header_len - close_overhead)
            if rem:
                cur.append(rem)
                cur_len += len(rem) + 1
                cur_fence_has_body = True
        else:
            cur.append(ln)
            cur_len += add_len
            cur_fence_has_body = True

    if cur:
        if in_fence:
            if cur_fence_has_body:
                cur.append(fence_marker)
                emit_chunk("\n".join(cur))
            elif not cur_is_reopened_fence:
                emit_chunk("\n".join(cur))
        else:
            chunk = "\n".join(cur).strip()
            if chunk:
                emit_chunk(chunk)
    return [c for c in chunks if c]


def _extract_single_fenced_block(src: str) -> tuple[str, str] | None:
    lines = src.split("\n")
    if len(lines) < 2:
        return None
    fence_info = _match_fence_open(lines[0])
    if fence_info is None:
        return None
    fence_marker, raw_lang = fence_info
    close_re = re.compile(
        rf"^[ \t]{{0,3}}{re.escape(fence_marker[0])}{{{len(fence_marker)},}}[ \t]*$"
    )
    if not close_re.match(lines[-1]):
        return None
    for mid in lines[1:-1]:
        if close_re.match(mid):
            return None
    return _normalize_fence_lang(raw_lang), "\n".join(lines[1:-1])


def _split_escaped_plain_mdv2(
    src: str,
    first_prefix: str,
    max_utf16: int,
) -> list[str]:
    chunks: list[str] = []
    rem = src
    prefix = first_prefix
    while rem:
        avail = max_utf16 - utf16_len(prefix)
        if avail <= 0:
            if prefix and utf16_len(prefix) <= max_utf16:
                chunks.append(prefix)
            prefix = ""
            avail = max_utf16
        part, next_rem, _ = _escape_mdv2_prefix_fit(rem, avail, prefer_break=True)
        if not part:
            if prefix:
                if utf16_len(prefix) <= max_utf16:
                    chunks.append(prefix)
                prefix = ""
                continue
            break
        chunks.append(prefix + part)
        prefix = ""
        rem = next_rem
    if prefix and utf16_len(prefix) <= max_utf16:
        chunks.append(prefix)
    return chunks


def _split_fenced_code_mdv2(
    body: str,
    lang: str,
    first_prefix: str,
    max_utf16: int,
) -> list[str]:
    chunks: list[str] = []
    rem = body
    prefix = first_prefix
    clean_lang = _normalize_fence_lang(lang)

    if not rem:
        avail = max_utf16 - utf16_len(prefix)
        empty_fence = "```\n```"
        if avail >= utf16_len(empty_fence):
            return [prefix + empty_fence]
        if prefix and utf16_len(prefix) <= max_utf16:
            return [prefix, empty_fence] if max_utf16 >= utf16_len(empty_fence) else [prefix]
        return [empty_fence] if max_utf16 >= utf16_len(empty_fence) else []

    while rem:
        avail = max_utf16 - utf16_len(prefix)
        if avail <= 0:
            if prefix and utf16_len(prefix) <= max_utf16:
                chunks.append(prefix)
            prefix = ""
            avail = max_utf16

        eff_lang = clean_lang
        head = f"```{eff_lang}\n"
        tail = "\n```"
        overhead = utf16_len(head) + utf16_len(tail)
        if eff_lang and avail - overhead < max(16, avail // 2):
            eff_lang = ""
            head = "```\n"
            overhead = utf16_len(head) + utf16_len(tail)

        if avail >= overhead + 2:
            body_part, next_rem, _ = _escape_mdv2_prefix_fit(
                rem,
                avail - overhead,
                escaper=escape_mdv2_code,
                prefer_newline=True,
            )
            if not body_part:
                if prefix:
                    if utf16_len(prefix) <= max_utf16:
                        chunks.append(prefix)
                    prefix = ""
                    continue
                break
            chunks.append(f"{prefix}{head}{body_part}{tail}")
            prefix = ""
            rem = next_rem
            continue

        # Too little budget for fence markers; fall back to plain escaped chunking
        part, next_rem, _ = _escape_mdv2_prefix_fit(rem, avail, prefer_break=True)
        if not part:
            if prefix:
                if utf16_len(prefix) <= max_utf16:
                    chunks.append(prefix)
                prefix = ""
                continue
            break
        chunks.append(prefix + part)
        prefix = ""
        rem = next_rem
    if prefix and utf16_len(prefix) <= max_utf16:
        chunks.append(prefix)
    return chunks


def split_markdown_to_mdv2(
    raw_markdown: str,
    header_prefix_mdv2: str = "",
    max_utf16: int = 3850,
) -> list[str]:
    """Convert raw Markdown to one or more valid Telegram MarkdownV2 chunks <= max_utf16."""
    raw = raw_markdown.strip()
    if not raw or max_utf16 <= 0:
        return []

    out: list[str] = []
    prefix_active = ""
    if header_prefix_mdv2:
        prefix_u16 = utf16_len(header_prefix_mdv2)
        if prefix_u16 > max_utf16:
            plain_prefix = mdv2_to_plain_fallback(header_prefix_mdv2)
            out.extend(_split_escaped_plain_mdv2(plain_prefix, "", max_utf16))
        elif max_utf16 - prefix_u16 < min(16, max(1, max_utf16 // 4)):
            out.append(header_prefix_mdv2)
        else:
            prefix_active = header_prefix_mdv2

    normal_budget = max(1, min(3200, max_utf16))
    first_budget = (
        max(1, min(normal_budget, max_utf16 - utf16_len(prefix_active)))
        if prefix_active
        else normal_budget
    )
    queue = _split_markdown_blocks(raw, limit=normal_budget, first_limit=first_budget)
    is_first = bool(prefix_active)

    while queue:
        src = queue.pop(0)
        prefix = prefix_active if is_first else ""
        rendered = prefix + markdown_to_mdv2(src)
        if utf16_len(rendered) <= max_utf16:
            out.append(rendered)
            is_first = False
            continue

        # Rendered form expanded due to escapes; split strictly smaller while preserving fences
        sub_limit = min(max(1, int(len(src) * 0.6)), len(src) - 1) if len(src) > 1 else 1
        sub_first = (
            min(sub_limit, max(1, max_utf16 - utf16_len(prefix)))
            if prefix
            else sub_limit
        )
        sub_chunks = (
            _split_markdown_blocks(src, limit=sub_limit, first_limit=sub_first)
            if len(src) > 1
            else [src]
        )
        max_sub_len = max((len(c) for c in sub_chunks), default=len(src))
        progress_limit = max(1, int(len(src) * 0.9)) if len(src) >= 20 else len(src) - 1
        if len(sub_chunks) > 1 and max_sub_len < len(src) and max_sub_len <= progress_limit:
            queue = sub_chunks + queue
            continue

        # Last-resort bounded fallback: never leave dangling fences and never exceed max_utf16
        fenced = _extract_single_fenced_block(src)
        if fenced is not None:
            lang, body = fenced
            out.extend(_split_fenced_code_mdv2(body, lang, prefix, max_utf16))
        else:
            out.extend(_split_escaped_plain_mdv2(src, prefix, max_utf16))
        is_first = False
    return out


def _utf16_prefix_index(text: str, limit_utf16: int) -> int:
    used = 0
    for idx, ch in enumerate(text):
        units = 2 if ord(ch) > 0xFFFF else 1
        if used + units > limit_utf16:
            return idx
        used += units
    return len(text)


def split_text(text: str, limit: int = TELEGRAM_TEXT_LIMIT) -> list[str]:
    text = text.strip()
    if not text or limit <= 0:
        return []
    if utf16_len(text) <= limit:
        return [text]

    chunks: list[str] = []
    remaining = text
    while utf16_len(remaining) > limit:
        max_idx = _utf16_prefix_index(remaining, limit)
        if max_idx <= 0:
            break
        cut = remaining.rfind("\n\n", 0, max_idx)
        if cut <= 0 or utf16_len(remaining[:cut]) < limit // 3:
            cut = remaining.rfind("\n", 0, max_idx)
        if cut <= 0 or utf16_len(remaining[:cut]) < limit // 3:
            cut = remaining.rfind(" ", 0, max_idx)
        if cut <= 0 or utf16_len(remaining[:cut]) < limit // 4:
            cut = max_idx
        chunk = remaining[:cut].rstrip()
        if not chunk:
            cut = max_idx
            chunk = remaining[:cut].rstrip() or remaining[:cut]
        chunks.append(chunk)
        remaining = remaining[cut:].lstrip()
    if remaining and utf16_len(remaining) <= limit:
        chunks.append(remaining)
    return chunks


def extract_user_request_text(raw_content: str) -> str:
    open_tag = "<USER_REQUEST>"
    close_tag = "</USER_REQUEST>"
    start = raw_content.find(open_tag)
    if start != -1:
        body_start = start + len(open_tag)
        end = raw_content.find(close_tag, body_start)
        if end != -1:
            return raw_content[body_start:end].strip()
    return raw_content.strip()


def extract_user_request_title(raw_content: str, max_len: int = 50) -> str:
    text = extract_user_request_text(raw_content)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return "Без названия"
    if len(text) <= max_len:
        return text
    return text[: max_len - 1].rstrip() + "…"


def format_size(num_bytes: int) -> str:
    units = ["B", "KB", "MB", "GB"]
    size = float(num_bytes)
    for unit in units:
        if size < 1024 or unit == units[-1]:
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{num_bytes} B"


IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
SKIP_ARTIFACT_SUFFIXES = {".resolved", ".metadata.json", ".json"}
SKIP_ARTIFACT_NAMES = {".DS_Store"}


def is_image_path(path: Path) -> bool:
    return path.suffix.lower() in IMAGE_EXTS
