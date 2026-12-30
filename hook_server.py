from __future__ import annotations

from collections import OrderedDict, deque
import hmac
import ipaddress
import logging
import os
from pathlib import Path
import re
import ssl
import stat
import time
from typing import Awaitable, Callable
import urllib.parse

from aiohttp import web

from config import Config, MIN_HOOK_TOKEN_LENGTH

log = logging.getLogger(__name__)

_LOOPBACK_NAMES = frozenset({"127.0.0.1", "localhost", "::1"})
_UNSPECIFIED_HOSTS = frozenset({"0.0.0.0", "::"})
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")

RATE_LIMIT_MAX_REQUESTS = 30
RATE_LIMIT_WINDOW_SEC = 10.0
AUTH_FAIL_MAX_ATTEMPTS = 10
AUTH_FAIL_WINDOW_SEC = 60.0
MAX_TRACKED_CLIENTS = 1024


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


def _sanitize_log_value(value: object, max_len: int = 64) -> str:
    cleaned = _CONTROL_CHARS_RE.sub("", str(value))
    return cleaned[:max_len]


def _parse_host_header(raw_host: str) -> tuple[str, int | None] | None:
    if not raw_host or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_host):
        return None
    if any(ch in raw_host for ch in ("/", "\\", "@", "?", "#")):
        return None
    if raw_host.startswith("["):
        end = raw_host.find("]")
        if end <= 1:
            return None
        host = raw_host[1:end].lower()
        rest = raw_host[end + 1 :]
        if not rest:
            return host, None
        if not rest.startswith(":"):
            return None
        port_str = rest[1:]
    elif raw_host.count(":") == 0:
        return raw_host.lower(), None
    elif raw_host.count(":") == 1:
        host_part, port_str = raw_host.split(":", 1)
        if not host_part:
            return None
        host = host_part.lower()
    else:
        return None
    if not port_str.isascii() or not port_str.isdigit():
        return None
    port = int(port_str)
    if not (1 <= port <= 65535):
        return None
    return host, port


def _extract_event_name(payload: dict) -> str:
    for key in ("hookEventName", "event", "hook_event_name", "event_name"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _prepare_unix_socket_path(raw_path: str) -> Path:
    sock_path = Path(os.path.expanduser(raw_path.strip()))
    if not sock_path.is_absolute():
        raise ValueError(f"HookServer unix socket path must be absolute: {raw_path!r}")
    parent = sock_path.parent
    if not parent.exists():
        parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.chmod(parent, 0o700)
    parent_st = os.lstat(parent)
    if not stat.S_ISDIR(parent_st.st_mode):
        raise ValueError(f"HookServer unix socket parent is not a directory: {parent!r}")
    uid = os.getuid()
    if parent_st.st_uid != uid:
        raise ValueError(f"HookServer unix socket parent is not owned by current user: {parent!r}")
    if (parent_st.st_mode & 0o077) != 0:
        raise ValueError(f"HookServer unix socket parent must have 0700 permissions: {parent!r}")
    try:
        sock_st = os.lstat(sock_path)
    except FileNotFoundError:
        return sock_path
    if not stat.S_ISSOCK(sock_st.st_mode) or sock_st.st_uid != uid:
        raise ValueError(f"Refusing to replace non-socket or unowned path: {sock_path!r}")
    sock_path.unlink()
    return sock_path


class HookServer:
    """Lightweight localhost/Unix-socket receiver for Antigravity lifecycle hooks."""

    def __init__(
        self,
        cfg: Config,
        on_hook_event: Callable[[dict], Awaitable[None]],
    ) -> None:
        self.cfg = cfg
        self.on_hook_event = on_hook_event
        self._runner: web.AppRunner | None = None
        self._using_unix_socket = False
        self._socket_path: Path | None = None
        self._bound_port: int | None = None
        self._rate_windows: OrderedDict[str, deque[float]] = OrderedDict()
        self._auth_failures: OrderedDict[str, deque[float]] = OrderedDict()

    def _allowed_hosts(self) -> set[str]:
        allowed = set(_LOOPBACK_NAMES)
        bound = _strip_brackets(self.cfg.hook_server_host)
        if bound and bound not in _UNSPECIFIED_HOSTS:
            allowed.add(bound)
        return allowed

    def _expected_port(self) -> int | None:
        if self._bound_port is not None:
            return self._bound_port
        if 1 <= self.cfg.hook_server_port <= 65535:
            return self.cfg.hook_server_port
        return None

    def _client_key(self, request: web.Request) -> str:
        if self._using_unix_socket:
            return "unix"
        return request.remote or "unknown"

    def _prune_buckets(
        self,
        buckets: OrderedDict[str, deque[float]],
        cutoff: float,
    ) -> None:
        stale_keys: list[str] = []
        for key, dq in buckets.items():
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if not dq:
                stale_keys.append(key)
        for key in stale_keys:
            buckets.pop(key, None)

    def _record_and_check_limit(
        self,
        buckets: OrderedDict[str, deque[float]],
        key: str,
        *,
        window_sec: float,
        max_events: int,
        record: bool,
    ) -> bool:
        now = time.monotonic()
        cutoff = now - window_sec
        dq = buckets.get(key)
        if dq is not None:
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if not dq and not record:
                buckets.pop(key, None)
                return False
            buckets.move_to_end(key)
        if not record:
            return dq is not None and len(dq) >= max_events
        if dq is not None and len(dq) >= max_events:
            return True
        if dq is None:
            if len(buckets) >= MAX_TRACKED_CLIENTS:
                self._prune_buckets(buckets, cutoff)
            while len(buckets) >= MAX_TRACKED_CLIENTS:
                buckets.popitem(last=False)
            dq = deque()
            buckets[key] = dq
        dq.append(now)
        return False

    def _validate_host_and_origin(self, request: web.Request) -> web.Response | None:
        sec_fetch_site = request.headers.get("Sec-Fetch-Site", "").strip().lower()
        if sec_fetch_site == "cross-site":
            return web.json_response({"ok": False, "error": "forbidden"}, status=403)

        allowed_hosts = self._allowed_hosts()
        expected_port = self._expected_port()

        if not self._using_unix_socket:
            hosts = request.headers.getall("Host", [])
            if len(hosts) != 1:
                return web.json_response({"ok": False, "error": "forbidden"}, status=403)
            parsed_host = _parse_host_header(hosts[0].strip())
            if parsed_host is None:
                return web.json_response({"ok": False, "error": "forbidden"}, status=403)
            req_host, req_port = parsed_host
            if req_host not in allowed_hosts:
                return web.json_response({"ok": False, "error": "forbidden"}, status=403)
            if req_port is not None and expected_port is not None and req_port != expected_port:
                return web.json_response({"ok": False, "error": "forbidden"}, status=403)

        origins = request.headers.getall("Origin", [])
        if len(origins) > 1:
            return web.json_response({"ok": False, "error": "forbidden"}, status=403)
        if len(origins) == 1:
            raw_origin = origins[0].strip()
            if raw_origin:
                if raw_origin.lower() == "null":
                    return web.json_response({"ok": False, "error": "forbidden"}, status=403)
                parsed = urllib.parse.urlsplit(raw_origin)
                origin_host = (parsed.hostname or "").lower()
                if (
                    parsed.scheme not in ("http", "https")
                    or not origin_host
                    or parsed.username is not None
                    or parsed.password is not None
                    or parsed.path not in ("", "/")
                    or parsed.query
                    or parsed.fragment
                ):
                    return web.json_response({"ok": False, "error": "forbidden"}, status=403)
                if origin_host not in allowed_hosts:
                    return web.json_response({"ok": False, "error": "forbidden"}, status=403)
                try:
                    origin_port = parsed.port
                except ValueError:
                    return web.json_response({"ok": False, "error": "forbidden"}, status=403)
                if (
                    not self._using_unix_socket
                    and origin_port is not None
                    and expected_port is not None
                    and origin_port != expected_port
                ):
                    return web.json_response({"ok": False, "error": "forbidden"}, status=403)
        return None

    def _check_rate_limit(self, client_key: str) -> web.Response | None:
        limited = self._record_and_check_limit(
            self._rate_windows,
            client_key,
            window_sec=RATE_LIMIT_WINDOW_SEC,
            max_events=RATE_LIMIT_MAX_REQUESTS,
            record=True,
        )
        if limited:
            return web.json_response({"ok": False, "error": "rate limit exceeded"}, status=429)
        return None

    async def _handle_event(self, request: web.Request) -> web.Response:
        forbidden = self._validate_host_and_origin(request)
        if forbidden is not None:
            return forbidden
        client_key = self._client_key(request)
        limited = self._check_rate_limit(client_key)
        if limited is not None:
            return limited

        expected_token = self.cfg.hook_server_token
        if expected_token and self._record_and_check_limit(
            self._auth_failures,
            client_key,
            window_sec=AUTH_FAIL_WINDOW_SEC,
            max_events=AUTH_FAIL_MAX_ATTEMPTS,
            record=False,
        ):
            return web.json_response({"ok": False, "error": "too many failed auth attempts"}, status=429)

        # Block cross-site simple requests (e.g. browser fetch with mode: "no-cors")
        if request.content_type != "application/json":
            return web.json_response({"ok": False, "error": "json content-type required"}, status=415)
        if expected_token:
            supplied = request.headers.get("X-Hook-Token", "")
            matched = hmac.compare_digest(
                supplied.encode("utf-8", "surrogateescape"),
                expected_token.encode("utf-8"),
            )
            if not matched:
                self._record_and_check_limit(
                    self._auth_failures,
                    client_key,
                    window_sec=AUTH_FAIL_WINDOW_SEC,
                    max_events=AUTH_FAIL_MAX_ATTEMPTS,
                    record=True,
                )
                return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
            self._auth_failures.pop(client_key, None)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"ok": False, "error": "object expected"}, status=400)
        event_name = _extract_event_name(payload)
        safe_event = _sanitize_log_value(event_name or "unknown")
        safe_conv_id = _sanitize_log_value(
            payload.get("conversation_id") or payload.get("conversationId") or "-"
        )
        log.debug(
            "Hook event received: event=%r conversation_id=%r",
            safe_event,
            safe_conv_id,
        )
        try:
            await self.on_hook_event(payload)
        except Exception:
            log.exception("Failed handling hook event %r", safe_event)
        return web.json_response({"ok": True, "event": event_name})

    async def _handle_health(self, request: web.Request) -> web.Response:
        forbidden = self._validate_host_and_origin(request)
        if forbidden is not None:
            return forbidden
        limited = self._check_rate_limit(self._client_key(request))
        if limited is not None:
            return limited
        return web.json_response({"status": "ok"})

    async def start(
        self,
        *,
        ssl_context: ssl.SSLContext | None = None,
        socket_path: str | Path | None = None,
    ) -> None:
        raw_sock = str(socket_path).strip() if socket_path is not None else self.cfg.hook_server_socket.strip()
        if not raw_sock and not _is_loopback_host(self.cfg.hook_server_host):
            if not self.cfg.hook_server_token:
                raise ValueError(
                    f"Refusing to bind HookServer to non-loopback host {self.cfg.hook_server_host!r} "
                    "without HOOK_SERVER_TOKEN configured"
                )
            if len(self.cfg.hook_server_token) < MIN_HOOK_TOKEN_LENGTH:
                raise ValueError(
                    f"Refusing to bind HookServer to non-loopback host {self.cfg.hook_server_host!r} "
                    f"with HOOK_SERVER_TOKEN shorter than {MIN_HOOK_TOKEN_LENGTH} characters"
                )
            if ssl_context is None:
                raise ValueError(
                    f"Refusing to bind non-loopback HookServer host {self.cfg.hook_server_host!r} "
                    "without TLS (ssl_context)"
                )

        app = web.Application(client_max_size=256 * 1024)
        app.router.add_get("/health", self._handle_health)
        app.router.add_post("/hook", self._handle_event)
        self._runner = web.AppRunner(app)
        try:
            await self._runner.setup()
            if raw_sock:
                prepared_sock = _prepare_unix_socket_path(raw_sock)
                site = web.UnixSite(self._runner, str(prepared_sock), ssl_context=ssl_context)
                await site.start()
                os.chmod(prepared_sock, 0o600)
                self._using_unix_socket = True
                self._socket_path = prepared_sock
                self._bound_port = None
                log.info("Hook server listening on unix://%s", prepared_sock)
            else:
                site = web.TCPSite(
                    self._runner,
                    self.cfg.hook_server_host,
                    self.cfg.hook_server_port,
                    ssl_context=ssl_context,
                )
                await site.start()
                self._using_unix_socket = False
                self._socket_path = None
                bound_port = self.cfg.hook_server_port
                if site._server and getattr(site._server, "sockets", None):
                    sockname = site._server.sockets[0].getsockname()
                    if isinstance(sockname, tuple) and len(sockname) >= 2:
                        bound_port = int(sockname[1])
                self._bound_port = bound_port
                scheme = "https" if ssl_context is not None else "http"
                log.info(
                    "Hook server listening on %s://%s:%d/hook",
                    scheme,
                    _format_host_for_url(self.cfg.hook_server_host),
                    bound_port,
                )
        except Exception:
            await self.stop()
            raise

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
        if self._socket_path is not None:
            try:
                st = os.lstat(self._socket_path)
                if stat.S_ISSOCK(st.st_mode) and st.st_uid == os.getuid():
                    self._socket_path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass
            self._socket_path = None
        self._using_unix_socket = False
        self._bound_port = None
