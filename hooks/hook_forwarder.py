#!/usr/bin/env python3
"""Antigravity lifecycle hook forwarder for antigravity-tg-bridge.

Reads the hook event JSON from stdin, forwards it immediately to the local
Telegram bridge HTTP server (strictly fail-open with a short timeout), and
always outputs {} on stdout so Antigravity's execution loop is never blocked
or altered.
"""
from __future__ import annotations

import http.client
import json
import os
import sys
import time
import urllib.parse
from pathlib import Path

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = "8765"
TIMEOUT_SEC = 0.5


def _load_env_defaults(keys: tuple[str, ...]) -> dict[str, str]:
    """Read selected keys from the repo .env without importing third-party deps."""
    found: dict[str, str] = {}
    env_path = Path(__file__).resolve().parent.parent / ".env"
    try:
        if not env_path.is_file():
            return found
        wanted = set(keys)
        with env_path.open("r", encoding="utf-8") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if k in wanted and k not in found:
                    val = v.strip().strip('"').strip("'")
                    if val:
                        found[k] = val
                        if len(found) == len(wanted):
                            break
    except Exception:
        pass
    return found


def _load_target_file() -> tuple[str, str]:
    """Read optional loopback hook URL/token written by the IDE extension (mode 0600)."""
    target_path_raw = os.environ.get("AG_TG_HOOK_TARGET_FILE", "").strip()
    if not target_path_raw:
        return "", ""
    try:
        p = Path(os.path.expanduser(target_path_raw))
        if not p.is_file():
            return "", ""
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return "", ""
        url = str(data.get("url") or "").strip()
        token = str(data.get("token") or "").strip()
        return url, token
    except Exception:
        return "", ""


def _resolve_target() -> tuple[str, str]:
    file_url, file_token = _load_target_file()
    env_url = os.environ.get("AG_TG_HOOK_URL", "").strip()
    env_token = os.environ.get("HOOK_SERVER_TOKEN", "").strip()

    needed: list[str] = []
    if not env_token and not file_token:
        needed.append("HOOK_SERVER_TOKEN")
    if not env_url and not file_url:
        needed.extend(("HOOK_SERVER_HOST", "HOOK_SERVER_PORT"))
    fallback = _load_env_defaults(tuple(needed)) if needed else {}

    token = env_token or file_token or fallback.get("HOOK_SERVER_TOKEN", "")
    if env_url:
        url = env_url
    elif file_url:
        url = file_url
    else:
        host = os.environ.get("HOOK_SERVER_HOST", "").strip() or fallback.get(
            "HOOK_SERVER_HOST", DEFAULT_HOST
        )
        port = os.environ.get("HOOK_SERVER_PORT", "").strip() or fallback.get(
            "HOOK_SERVER_PORT", DEFAULT_PORT
        )
        url = f"http://{host}:{port}/hook"
    return url, token


def _post_json(url: str, body: bytes, token: str) -> None:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/hook"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    headers = {
        "Content-Type": "application/json",
        "Content-Length": str(len(body)),
        "Connection": "close",
    }
    if token:
        headers["X-Hook-Token"] = token

    conn_cls = (
        http.client.HTTPSConnection
        if parsed.scheme == "https"
        else http.client.HTTPConnection
    )
    conn = conn_cls(parsed.hostname, port, timeout=TIMEOUT_SEC)
    try:
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        resp.read(256)
    finally:
        try:
            conn.close()
        except Exception:
            pass


def main() -> None:
    try:
        raw = sys.stdin.read()
        if raw.strip():
            payload = json.loads(raw)
            if isinstance(payload, dict):
                forwarded = dict(payload)
                forwarded["forwardedAt"] = time.time()
                url, token = _resolve_target()
                body = json.dumps(
                    forwarded, ensure_ascii=False, separators=(",", ":")
                ).encode("utf-8")
                _post_json(url, body, token)
    except Exception:
        # Always fail open if the bridge is unreachable or input is malformed
        pass
    sys.stdout.write("{}\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
