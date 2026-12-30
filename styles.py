from __future__ import annotations

import re
import zlib
from collections import Counter
from dataclasses import dataclass
from typing import Any, Iterable

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[@-Z\\-_]")
_CONTROL_DROP_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+")
_CONTROL_SPACE_RE = re.compile(r"[\t\n\r]+")


def _sanitize_topic_text(text: str) -> str:
    s = _ANSI_ESCAPE_RE.sub("", text or "")
    s = _CONTROL_DROP_RE.sub("", s)
    s = _CONTROL_SPACE_RE.sub(" ", s)
    return " ".join(s.split()).strip()


@dataclass(frozen=True)
class WindowStyle:
    style_id: str
    name: str
    color_emoji: str
    icon_emoji: str
    icon_color: int
    default_custom_emoji_id: str


# Official Telegram forum topic icon_color RGB values paired with stickers from
# getForumTopicIconStickers(). First 6 entries each use a distinct Telegram color.
WINDOW_STYLES: tuple[WindowStyle, ...] = (
    WindowStyle(
        style_id="blue_gem",
        name="Синий",
        color_emoji="🔵",
        icon_emoji="💎",
        icon_color=0x6FB9F0,
        default_custom_emoji_id="5309958691854754293",
    ),
    WindowStyle(
        style_id="green_lab",
        name="Зелёный",
        color_emoji="🟢",
        icon_emoji="🧪",
        icon_color=0x8EEE98,
        default_custom_emoji_id="5411138633765757782",
    ),
    WindowStyle(
        style_id="violet_crystal",
        name="Фиолетовый",
        color_emoji="🟣",
        icon_emoji="🔮",
        icon_color=0xCB86DB,
        default_custom_emoji_id="5350367161514732241",
    ),
    WindowStyle(
        style_id="yellow_bolt",
        name="Жёлтый",
        color_emoji="🟡",
        icon_emoji="⚡",
        icon_color=0xFFD67E,
        default_custom_emoji_id="5312016608254762256",
    ),
    WindowStyle(
        style_id="red_fire",
        name="Красный",
        color_emoji="🔴",
        icon_emoji="🔥",
        icon_color=0xFB6F5F,
        default_custom_emoji_id="5312241539987020022",
    ),
    WindowStyle(
        style_id="rose_palette",
        name="Розовый",
        color_emoji="🩷",
        icon_emoji="🎨",
        icon_color=0xFF93B2,
        default_custom_emoji_id="5310039132297242441",
    ),
    WindowStyle(
        style_id="blue_laptop",
        name="Синий (ноутбук)",
        color_emoji="🔵",
        icon_emoji="💻",
        icon_color=0x6FB9F0,
        default_custom_emoji_id="5350554349074391003",
    ),
    WindowStyle(
        style_id="green_books",
        name="Зелёный (книги)",
        color_emoji="🟢",
        icon_emoji="📚",
        icon_color=0x8EEE98,
        default_custom_emoji_id="5350481781306958339",
    ),
    WindowStyle(
        style_id="violet_game",
        name="Фиолетовый (геймпад)",
        color_emoji="🟣",
        icon_emoji="🎮",
        icon_color=0xCB86DB,
        default_custom_emoji_id="5309950797704865693",
    ),
    WindowStyle(
        style_id="yellow_bulb",
        name="Жёлтый (лампа)",
        color_emoji="🟡",
        icon_emoji="💡",
        icon_color=0xFFD67E,
        default_custom_emoji_id="5312536423851630001",
    ),
    WindowStyle(
        style_id="red_flag",
        name="Красный (финиш)",
        color_emoji="🔴",
        icon_emoji="🏁",
        icon_color=0xFB6F5F,
        default_custom_emoji_id="5408906741125490282",
    ),
    WindowStyle(
        style_id="rose_music",
        name="Розовый (музыка)",
        color_emoji="🩷",
        icon_emoji="🎵",
        icon_color=0xFF93B2,
        default_custom_emoji_id="5310045076531978942",
    ),
)

_STYLES_BY_ID: dict[str, WindowStyle] = {s.style_id: s for s in WINDOW_STYLES}


def window_key_for(window: Any) -> str:
    pp = getattr(window, "project_path", None)
    title = getattr(window, "title", "")
    return pp or f"title:{title}"


def normalize_emoji(emoji: str) -> str:
    return (emoji or "").replace("\ufe0f", "").replace("\ufe0e", "").strip()


def resolve_custom_emoji_ids(stickers: Iterable[Any]) -> dict[str, str]:
    """Map normalized emoji character -> custom_emoji_id from Telegram icon stickers."""
    out: dict[str, str] = {}
    for st in stickers:
        em = normalize_emoji(getattr(st, "emoji", "") or "")
        cid = str(getattr(st, "custom_emoji_id", "") or "").strip()
        if em and cid and em not in out:
            out[em] = cid
    return out


def get_style_by_id(style_id: str | None) -> WindowStyle | None:
    if not style_id:
        return None
    return _STYLES_BY_ID.get(str(style_id))


def get_icon_custom_emoji_id(
    style: WindowStyle, live_map: dict[str, str] | None = None
) -> str:
    if live_map:
        found = live_map.get(normalize_emoji(style.icon_emoji))
        if found:
            return found
    return style.default_custom_emoji_id


def pick_style_for_window(
    window_key: str,
    existing_assignments: dict[str, str],
    active_keys: Iterable[str] | None = None,
) -> WindowStyle:
    """Return an existing persistent style or assign the least-used color/icon."""
    cur_id = existing_assignments.get(window_key)
    cur = get_style_by_id(cur_id)
    if cur is not None:
        return cur

    scope_keys = set(active_keys) if active_keys is not None else set(existing_assignments.keys())
    scope_keys.discard(window_key)
    # Count usage across active windows (and all known assignments as secondary tie-break)
    active_color_counts: Counter[int] = Counter()
    active_style_counts: Counter[str] = Counter()
    all_color_counts: Counter[int] = Counter()
    all_style_counts: Counter[str] = Counter()

    for wk, sid in existing_assignments.items():
        if wk == window_key:
            continue
        st = get_style_by_id(sid)
        if st is None:
            continue
        all_color_counts[st.icon_color] += 1
        all_style_counts[st.style_id] += 1
        if wk in scope_keys:
            active_color_counts[st.icon_color] += 1
            active_style_counts[st.style_id] += 1

    seed = zlib.crc32(window_key.encode("utf-8"))
    n = len(WINDOW_STYLES)
    best = min(
        enumerate(WINDOW_STYLES),
        key=lambda item: (
            active_color_counts[item[1].icon_color],
            active_style_counts[item[1].style_id],
            all_color_counts[item[1].icon_color],
            all_style_counts[item[1].style_id],
            item[0] // 6,
            (item[0] - seed) % n,
        ),
    )[1]
    return best


def format_window_badge(
    style: WindowStyle | None, label: str, *, include_icon: bool = True
) -> str:
    clean = (label or "").strip()
    if style is None:
        return clean
    if include_icon:
        return f"{style.color_emoji} {style.icon_emoji} {clean}".strip()
    return f"{style.color_emoji} {clean}".strip()


def format_window_topic_name(
    title: str,
    project_name: str | None,
    style: WindowStyle | None,
) -> str:
    proj_clean = _sanitize_topic_text(project_name) if project_name else ""
    if proj_clean:
        base = proj_clean
        prefix = f"{style.color_emoji} " if style else "📁 "
    else:
        base = _sanitize_topic_text(title or "") or "Antigravity IDE"
        prefix = f"{style.color_emoji} 🪟 " if style else "🪟 "
    return f"{prefix}{base}"[:128]


def format_chat_topic_name(
    title: str | None,
    style: WindowStyle | None = None,
) -> str:
    clean = _sanitize_topic_text(title or "") or "Новый чат"
    if style:
        return f"{style.color_emoji} 💬 {clean}"[:128]
    return f"💬 {clean}"[:128]


def format_subagent_topic_name(
    role: str | None,
    window_label: str = "",
    style: WindowStyle | None = None,
) -> str:
    role_clean = _sanitize_topic_text(role or "") or "Subagent"
    wl_clean = _sanitize_topic_text(window_label or "")
    if style:
        if wl_clean:
            return f"{style.color_emoji} 🤖 {role_clean} · {wl_clean}"[:128]
        return f"{style.color_emoji} 🤖 {role_clean}"[:128]
    if wl_clean:
        return f"🤖 {role_clean} · {wl_clean}"[:128]
    return f"🤖 {role_clean}"[:128]
