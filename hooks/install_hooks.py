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
import tempfile
from pathlib import Path

HOOK_NAME = "antigravity-tg-bridge"
DEFAULT_HOOKS_JSON = Path.home() / ".gemini" / "config" / "hooks.json"
FORWARDER = (Path(__file__).resolve().parent / "hook_forwarder.py").resolve()
TOOL_MATCHER = "ask_question|update_steps|write_file|edit_file|invoke_subagent|manage_subagents|send_message"
HOOK_TIMEOUT_SEC = 3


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
    parts: list[str] = []
    if hook_target_file is not None:
        parts.append(f"AG_TG_HOOK_TARGET_FILE={shlex.quote(str(hook_target_file))}")
    parts.append(shlex.quote(python_bin))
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

    target_file = args.hook_target_file.expanduser().resolve() if args.hook_target_file else None
    data[HOOK_NAME] = build_hook_spec(
        FORWARDER,
        python_bin=args.python,
        hook_target_file=target_file,
    )
    _atomic_write_json(hooks_json, data)
    print(f"Installed '{HOOK_NAME}' in {hooks_json}")


if __name__ == "__main__":
    main()
