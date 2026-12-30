from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from dotenv import load_dotenv

log = logging.getLogger(__name__)
BASE_DIR = Path(__file__).resolve().parent
TOKEN_RE = re.compile(r"^\d{6,}:[A-Za-z0-9_-]{30,}$")
SENSITIVE_ENV_VARS: tuple[str, ...] = (
    "TELEGRAM_BOT_TOKEN",
    "HOOK_SERVER_TOKEN",
    "ALLOWED_USER_IDS",
    "FORUM_CHAT_ID",
)
MIN_HOOK_TOKEN_LENGTH = 16


def sanitize_subprocess_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Return a copy of env without bridge secrets for child processes."""
    env = dict(os.environ if base is None else base)
    for key in SENSITIVE_ENV_VARS:
        env.pop(key, None)
    return env


def _expand(value: str) -> Path:
    return Path(os.path.expanduser(value.strip())).resolve()


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on", "да"}


def _parse_int(name: str, value: str | None, default: int, *, minimum: int | None = None, maximum: int | None = None) -> int:
    raw = (value or "").strip()
    if not raw:
        val = default
    else:
        try:
            val = int(raw)
        except ValueError:
            log.warning("Invalid integer for %s=%r; using default %d", name, raw, default)
            val = default
    if minimum is not None:
        val = max(minimum, val)
    if maximum is not None:
        val = min(maximum, val)
    return val


def _parse_float(name: str, value: str | None, default: float, *, minimum: float | None = None, maximum: float | None = None) -> float:
    raw = (value or "").strip()
    if not raw:
        val = default
    else:
        try:
            val = float(raw)
        except ValueError:
            log.warning("Invalid float for %s=%r; using default %s", name, raw, default)
            val = default
    if minimum is not None:
        val = max(minimum, val)
    if maximum is not None:
        val = min(maximum, val)
    return val


def _parse_int_set(value: str | None) -> set[int]:
    if not value:
        return set()
    result: set[int] = set()
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        if part.lstrip("-").isdigit():
            result.add(int(part))
        else:
            log.warning("Ignoring invalid user ID %r in ALLOWED_USER_IDS", part)
    return result


def _parse_paths(value: str | None, fallback: list[str]) -> list[Path]:
    raw = value.split(",") if value and value.strip() else fallback
    return [_expand(p) for p in raw if p.strip()]


def _parse_forum_chat_id(value: str | None) -> int | None:
    if not value:
        return None
    s = value.strip()
    if not s:
        return None
    m = re.search(r"t\.me/c/(\d+)(?:/\d+)?", s)
    if m:
        return int(f"-100{m.group(1)}")
    if s.lstrip("-").isdigit():
        return int(s)
    return None


@dataclass
class Config:
    bot_token: str
    allowed_user_ids: set[int] = field(default_factory=set)
    forum_chat_id: int | None = None
    data_dir: Path = field(default_factory=lambda: _expand("~/.gemini/antigravity"))
    ide_cli: Path = field(
        default_factory=lambda: Path(
            "/Applications/Antigravity IDE.app/Contents/Resources/app/bin/antigravity-ide"
        )
    )
    agy_cli: Path = field(default_factory=lambda: _expand("~/.gemini/bin/agy"))
    app_name: str = "Antigravity IDE"
    storage_json: Path = field(
        default_factory=lambda: _expand(
            "~/Library/Application Support/Antigravity IDE/User/globalStorage/storage.json"
        )
    )
    projects_roots: list[Path] = field(default_factory=lambda: [_expand("~/Documents/repos")])
    browser_default_dir: Path = field(default_factory=lambda: _expand("~/Documents/repos"))
    allow_unrestricted_fs: bool = False
    focus_chat_shortcut: str = "cmd+l"
    submit_key: str = "ctrl+enter"
    auto_submit: bool = True
    mirror_enabled: bool = True
    show_progress: bool = True
    send_temp_media: bool = True
    restore_clipboard: bool = True
    poll_interval_sec: float = 0.8
    poll_fallback_interval_sec: float = 5.0
    realtime_sync_enabled: bool = True
    realtime_debounce_ms: int = 40
    topic_sync_interval_sec: float = 15.0
    info_delete_delay_sec: float = 1.0
    hook_server_enabled: bool = True
    hook_server_host: str = "127.0.0.1"
    hook_server_port: int = 8765
    hook_server_token: str = ""
    hook_server_socket: str = ""
    runtime_dir: Path = field(default_factory=lambda: BASE_DIR / "runtime")
    inbox_dir: Path = field(default_factory=lambda: BASE_DIR / "runtime" / "inbox")
    state_file: Path = field(default_factory=lambda: BASE_DIR / "runtime" / "state.json")

    @property
    def brain_dir(self) -> Path:
        return self.data_dir / "brain"

    def ensure_dirs(self) -> None:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.inbox_dir.mkdir(parents=True, exist_ok=True)
        for d in (self.runtime_dir, self.inbox_dir):
            try:
                os.chmod(d, 0o700)
            except OSError:
                pass


def _resolve_runtime_paths() -> tuple[Path, Path, Path]:
    rt_env = os.getenv("AG_TG_RUNTIME_DIR", "").strip()
    runtime_dir = _expand(rt_env) if rt_env else (BASE_DIR / "runtime")
    inbox_env = os.getenv("AG_TG_INBOX_DIR", "").strip()
    inbox_dir = _expand(inbox_env) if inbox_env else (runtime_dir / "inbox")
    state_env = os.getenv("AG_TG_STATE_FILE", "").strip()
    state_file = _expand(state_env) if state_env else (runtime_dir / "state.json")
    return runtime_dir, inbox_dir, state_file


def load_config(env_path: Path | None = None) -> Config:
    skip_dotenv = _parse_bool(os.getenv("AG_TG_SKIP_DOTENV"), False)
    if not skip_dotenv:
        load_dotenv(env_path or (BASE_DIR / ".env"))
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    runtime_dir, inbox_dir, state_file = _resolve_runtime_paths()
    cfg = Config(
        bot_token=token,
        allowed_user_ids=_parse_int_set(os.getenv("ALLOWED_USER_IDS")),
        forum_chat_id=_parse_forum_chat_id(os.getenv("FORUM_CHAT_ID")),
        data_dir=_expand(os.getenv("ANTIGRAVITY_DATA_DIR", "~/.gemini/antigravity")),
        ide_cli=Path(
            os.path.expanduser(
                os.getenv(
                    "ANTIGRAVITY_IDE_CLI",
                    "/Applications/Antigravity IDE.app/Contents/Resources/app/bin/antigravity-ide",
                )
            )
        ),
        agy_cli=_expand(os.getenv("AGY_CLI_PATH", "~/.gemini/bin/agy")),
        app_name=os.getenv("ANTIGRAVITY_APP_NAME", "Antigravity IDE").strip()
        or "Antigravity IDE",
        storage_json=_expand(
            os.getenv(
                "ANTIGRAVITY_STORAGE_JSON",
                "~/Library/Application Support/Antigravity IDE/User/globalStorage/storage.json",
            )
        ),
        projects_roots=_parse_paths(os.getenv("PROJECTS_ROOTS"), ["~/Documents/repos"]),
        browser_default_dir=_expand(os.getenv("BROWSER_DEFAULT_DIR", "~/Documents/repos")),
        allow_unrestricted_fs=_parse_bool(os.getenv("ALLOW_UNRESTRICTED_FS"), False),
        focus_chat_shortcut=os.getenv("IDE_FOCUS_CHAT_SHORTCUT", "cmd+l").strip().lower(),
        submit_key=os.getenv("IDE_SUBMIT_KEY", "ctrl+enter").strip().lower(),
        auto_submit=_parse_bool(os.getenv("AUTO_SUBMIT"), True),
        mirror_enabled=_parse_bool(os.getenv("MIRROR_ENABLED"), True),
        show_progress=_parse_bool(os.getenv("SHOW_PROGRESS"), True),
        send_temp_media=_parse_bool(os.getenv("SEND_TEMP_MEDIA"), True),
        restore_clipboard=_parse_bool(os.getenv("RESTORE_CLIPBOARD"), True),
        poll_interval_sec=_parse_float("POLL_INTERVAL_SEC", os.getenv("POLL_INTERVAL_SEC"), 0.8, minimum=0.25),
        poll_fallback_interval_sec=_parse_float("POLL_FALLBACK_INTERVAL_SEC", os.getenv("POLL_FALLBACK_INTERVAL_SEC"), 5.0, minimum=0.5),
        realtime_sync_enabled=_parse_bool(os.getenv("REALTIME_SYNC_ENABLED"), True),
        realtime_debounce_ms=_parse_int("REALTIME_DEBOUNCE_MS", os.getenv("REALTIME_DEBOUNCE_MS"), 40, minimum=10),
        topic_sync_interval_sec=_parse_float("TOPIC_SYNC_INTERVAL_SEC", os.getenv("TOPIC_SYNC_INTERVAL_SEC"), 15.0, minimum=1.0),
        info_delete_delay_sec=_parse_float("INFO_DELETE_DELAY_SEC", os.getenv("INFO_DELETE_DELAY_SEC"), 1.0, minimum=0.1),
        hook_server_enabled=_parse_bool(os.getenv("HOOK_SERVER_ENABLED"), True),
        hook_server_host=os.getenv("HOOK_SERVER_HOST", "127.0.0.1").strip() or "127.0.0.1",
        hook_server_port=_parse_int("HOOK_SERVER_PORT", os.getenv("HOOK_SERVER_PORT"), 8765, minimum=1, maximum=65535),
        hook_server_token=os.getenv("HOOK_SERVER_TOKEN", "").strip(),
        hook_server_socket=os.getenv("HOOK_SERVER_SOCKET", "").strip(),
        runtime_dir=runtime_dir,
        inbox_dir=inbox_dir,
        state_file=state_file,
    )
    if cfg.hook_server_token and len(cfg.hook_server_token) < MIN_HOOK_TOKEN_LENGTH:
        log.warning(
            "HOOK_SERVER_TOKEN is shorter than %d characters; consider using a stronger secret",
            MIN_HOOK_TOKEN_LENGTH,
        )
    cfg.ensure_dirs()
    return cfg


def is_valid_bot_token(token: str) -> bool:
    return bool(token and TOKEN_RE.match(token))
