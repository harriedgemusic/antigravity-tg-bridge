#!/usr/bin/env python3
"""Install or remove the antigravity-tg-bridge lifecycle hooks in ~/.gemini/config/hooks.json.

Only officially documented Antigravity lifecycle events (from
agy-customizations/docs/hooks.md) are installed:
- SessionStart (flat)
- PreInvocation (flat)
- PostInvocation (flat)
- PreToolUse (grouped)
- PostToolUse (grouped)
- Stop (flat)
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import tempfile
from pathlib import Path

HOOK_NAME = "antigravity-tg-bridge"
DEFAULT_HOOKS_JSON = Path.home() / ".gemini" / "config" / "hooks.json"
FORWARDER = (Path(__file__).resolve().parent / "hook_forwarder.py").resolve()
TOOL_MATCHER = "ask_question|update_steps|write_file|edit_file|invoke_subagent|manage_subagents|send_message"
HOOK_TIMEOUT_SEC = 3
CONFLICTING_TARGET_ENV_VARS = (
    "AG_TG_HOOK_URL",
    "HOOK_SERVER_TOKEN",
    "HOOK_SERVER_HOST",
    "HOOK_SERVER_PORT",
    "HOOK_SERVER_SOCKET",
)


def _resolve_python_executable(python_bin: str) -> str:
    candidate = (python_bin or "").strip()
    if not candidate:
        raise ValueError("Python executable path must not be empty")
    has_sep = os.sep in candidate or (os.altsep is not None and os.altsep in candidate)
    if has_sep:
        p = Path(candidate).expanduser()
        if not p.is_absolute():
            raise ValueError(f"--python must be an absolute path when a path is specified: {python_bin!r}")
        if not (p.is_file() and os.access(p, os.X_OK)):
            raise ValueError(f"Python executable is not found or not executable: {p}")
        return str(p)
    resolved = shutil.which(candidate)
    if not resolved:
        raise ValueError(f"Could not resolve Python executable on PATH: {python_bin!r}")
    return str(Path(resolved))


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".hooks.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def build_hook_spec(
    forwarder: Path = FORWARDER,
    *,
    python_bin: str = "python3",
    hook_target_file: Path | None = None,
) -> dict:
    has_sep = os.sep in python_bin or (os.altsep is not None and os.altsep in python_bin)
    resolved_python = python_bin if has_sep else (shutil.which(python_bin) or python_bin)
    parts: list[str] = []
    if hook_target_file is not None:
        parts.append("env")
        for var in CONFLICTING_TARGET_ENV_VARS:
            parts.extend(("-u", var))
        parts.append(f"AG_TG_HOOK_TARGET_FILE={shlex.quote(str(hook_target_file))}")
    parts.append(shlex.quote(resolved_python))
    parts.append("-s")
    parts.append(shlex.quote(str(forwarder)))
    cmd = " ".join(parts)
    handler = {"type": "command", "command": cmd, "timeout": HOOK_TIMEOUT_SEC}
    return {
        "enabled": True,
        "SessionStart": [dict(handler)],
        "PreInvocation": [dict(handler)],
        "PostInvocation": [dict(handler)],
        "PreToolUse": [
            {
                "matcher": TOOL_MATCHER,
                "hooks": [dict(handler)],
            }
        ],
        "PostToolUse": [
            {
                "matcher": TOOL_MATCHER,
                "hooks": [dict(handler)],
            }
        ],
        "Stop": [dict(handler)],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Manage Telegram bridge lifecycle hooks")
    parser.add_argument("--remove", action="store_true", help="Remove hook from hooks.json")
    parser.add_argument(
        "--hooks-path",
        type=Path,
        default=DEFAULT_HOOKS_JSON,
        help=f"Target hooks.json path (default: {DEFAULT_HOOKS_JSON})",
    )
    parser.add_argument(
        "--hook-target-file",
        type=Path,
        default=None,
        help="Optional path to a 0600 JSON file with loopback hook URL and token",
    )
    parser.add_argument(
        "--python",
        type=str,
        default="python3",
        help="Python executable to invoke hook_forwarder.py (default: python3)",
    )
    args = parser.parse_args()
    hooks_json: Path = args.hooks_path.expanduser()

    if hooks_json.exists():
        data = json.loads(hooks_json.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise SystemExit(f"Unexpected JSON structure in {hooks_json}")
    else:
        data = {}

    if args.remove:
        if HOOK_NAME in data:
            del data[HOOK_NAME]
            _atomic_write_json(hooks_json, data)
            print(f"Removed '{HOOK_NAME}' from {hooks_json}")
        else:
            print(f"Hook '{HOOK_NAME}' is not installed.")
        return

    try:
        resolved_python = _resolve_python_executable(args.python)
    except ValueError as exc:
        raise SystemExit(str(exc))

    target_file: Path | None = None
    if args.hook_target_file is not None:
        raw_target = args.hook_target_file.expanduser()
        if raw_target.is_symlink():
            raise SystemExit(f"Refusing symlink for --hook-target-file: {raw_target}")
        if raw_target.exists() and not raw_target.is_file():
            raise SystemExit(f"--hook-target-file must be a regular file: {raw_target}")
        target_file = raw_target.resolve()

    data[HOOK_NAME] = build_hook_spec(
        FORWARDER,
        python_bin=resolved_python,
        hook_target_file=target_file,
    )
    _atomic_write_json(hooks_json, data)
    print(f"Installed '{HOOK_NAME}' in {hooks_json}")


if __name__ == "__main__":
    main()
