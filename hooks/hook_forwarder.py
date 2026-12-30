#!/usr/bin/env python3
"""Antigravity lifecycle hook forwarder for antigravity-tg-bridge.

Reads the hook event JSON from stdin, forwards it immediately to the local
Telegram bridge HTTP server or Unix socket (strictly fail-open with a short
timeout), and always outputs {} on stdout so Antigravity's execution loop is
never blocked or altered.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import os
import socket
import stat
import sys
import time
import urllib.parse
from pathlib import Path

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = "8765"
TIMEOUT_SEC = 0.5
MAX_STDIN_BYTES = 256 * 1024
MAX_TARGET_FILE_BYTES = 16 * 1024


def _strip_brackets(host: str) -> str:
    h = (host or "").strip().lower()
    if h.startswith("[") and h.endswith("]"):
        return h[1:-1]
    return h


def _is_loopback_host(host: str) -> bool:
    h = _strip_brackets(host)
    if h == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped.is_loopback
    return ip.is_loopback


def _format_host_for_url(host: str) -> str:
    clean = _strip_brackets(host)
    if ":" in clean:
        return f"[{clean}]"
    return clean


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


def _load_target_file() -> tuple[str, str, str]:
    """Read optional loopback/Unix hook target file written with mode 0600."""
    target_path_raw = os.environ.get("AG_TG_HOOK_TARGET_FILE", "").strip()
    if not target_path_raw:
        return "", "", ""
    fd: int | None = None
    try:
        p = Path(os.path.expanduser(target_path_raw))
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(p, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return "", "", ""
        if st.st_uid != os.getuid():
            return "", "", ""
        if (st.st_mode & 0o077) != 0:
            return "", "", ""
        if st.st_size > MAX_TARGET_FILE_BYTES:
            return "", "", ""
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = None
            data = json.load(fh)
        if not isinstance(data, dict):
            return "", "", ""
        url = str(data.get("url") or "").strip()
        token = str(data.get("token") or "").strip()
        unix_socket = str(data.get("unix_socket") or "").strip()
        return url, token, unix_socket
    except Exception:
        return "", "", ""
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _resolve_target_full() -> tuple[str, str, str]:
    """Resolve (url, token, unix_socket) atomically from the highest-priority source."""
    if os.environ.get("AG_TG_HOOK_TARGET_FILE", "").strip():
        file_url, file_token, file_sock = _load_target_file()
        if file_sock or file_url:
            return file_url, file_token, file_sock
        return "", "", ""

    env_sock = os.environ.get("HOOK_SERVER_SOCKET", "").strip()
    env_url = os.environ.get("AG_TG_HOOK_URL", "").strip()
    env_token = os.environ.get("HOOK_SERVER_TOKEN", "").strip()
    env_host = os.environ.get("HOOK_SERVER_HOST", "").strip()
    env_port = os.environ.get("HOOK_SERVER_PORT", "").strip()

    if env_sock:
        return "", env_token, env_sock
    if env_url:
        return env_url, env_token, ""
    if env_host or env_port or env_token:
        host = env_host or DEFAULT_HOST
        port = env_port or DEFAULT_PORT
        return f"http://{_format_host_for_url(host)}:{port}/hook", env_token, ""

    fallback = _load_env_defaults(
        ("HOOK_SERVER_SOCKET", "HOOK_SERVER_HOST", "HOOK_SERVER_PORT", "HOOK_SERVER_TOKEN")
    )
    fb_token = fallback.get("HOOK_SERVER_TOKEN", "")
    fb_sock = fallback.get("HOOK_SERVER_SOCKET", "")
    if fb_sock:
        return "", fb_token, fb_sock
    host = fallback.get("HOOK_SERVER_HOST", DEFAULT_HOST)
    port = fallback.get("HOOK_SERVER_PORT", DEFAULT_PORT)
    return f"http://{_format_host_for_url(host)}:{port}/hook", fb_token, ""


def _resolve_target() -> tuple[str, str]:
    url, token, _unix_socket = _resolve_target_full()
    return url, token


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float = TIMEOUT_SEC) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self._socket_path)
        except Exception:
            sock.close()
            raise
        self.sock = sock


def _post_json(url: str, body: bytes, token: str, unix_socket: str = "") -> None:
    headers = {
        "Content-Type": "application/json",
        "Content-Length": str(len(body)),
        "Connection": "close",
    }
    if token:
        headers["X-Hook-Token"] = token

    if unix_socket:
        sock_path = Path(os.path.expanduser(unix_socket))
        if not sock_path.is_absolute():
            return
        st = os.lstat(sock_path)
        if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid():
            return
        if (st.st_mode & 0o077) != 0:
            return
        conn: http.client.HTTPConnection = _UnixHTTPConnection(str(sock_path), timeout=TIMEOUT_SEC)
        path = "/hook"
    else:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return
        if parsed.scheme == "http" and not _is_loopback_host(parsed.hostname):
            return
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        path = parsed.path or "/hook"
        if parsed.query:
            path = f"{path}?{parsed.query}"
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
        raw_bytes = sys.stdin.buffer.read(MAX_STDIN_BYTES + 1)
        if len(raw_bytes) <= MAX_STDIN_BYTES:
            raw = raw_bytes.decode("utf-8")
            if raw.strip():
                payload = json.loads(raw)
                if isinstance(payload, dict):
                    forwarded = dict(payload)
                    forwarded["forwardedAt"] = time.time()
                    body = json.dumps(
                        forwarded, ensure_ascii=False, separators=(",", ":")
                    ).encode("utf-8")
                    if len(body) <= MAX_STDIN_BYTES:
                        url, token, unix_socket = _resolve_target_full()
                        if unix_socket or url:
                            _post_json(url, body, token, unix_socket=unix_socket)
    except Exception:
        # Always fail open if the bridge is unreachable or input is malformed
        pass
    sys.stdout.write("{}\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
