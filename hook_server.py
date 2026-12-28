from __future__ import annotations

import hmac
import ipaddress
import logging
from typing import Awaitable, Callable

from aiohttp import web

from config import Config

log = logging.getLogger(__name__)


def _is_loopback_host(host: str) -> bool:
    h = (host or "").strip().lower()
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _extract_event_name(payload: dict) -> str:
    for key in ("hookEventName", "event", "hook_event_name", "event_name"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


class HookServer:
    """Lightweight localhost HTTP receiver for optional Antigravity lifecycle hooks."""

    def __init__(
        self,
        cfg: Config,
        on_hook_event: Callable[[dict], Awaitable[None]],
    ) -> None:
        self.cfg = cfg
        self.on_hook_event = on_hook_event
        self._runner: web.AppRunner | None = None

    async def _handle_event(self, request: web.Request) -> web.Response:
        # Block cross-site simple requests (e.g. browser fetch with mode: "no-cors")
        if request.content_type != "application/json":
            return web.json_response({"ok": False, "error": "json content-type required"}, status=415)
        if self.cfg.hook_server_token:
            supplied = request.headers.get("X-Hook-Token", "")
            if not hmac.compare_digest(supplied, self.cfg.hook_server_token):
                return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"ok": False, "error": "object expected"}, status=400)
        event_name = _extract_event_name(payload)
        conv_id = str(payload.get("conversation_id") or payload.get("conversationId") or "").strip()
        log.debug(
            "Hook event received: event=%s conversation_id=%s",
            event_name or "unknown",
            conv_id or "-",
        )
        try:
            await self.on_hook_event(payload)
        except Exception:
            log.exception("Failed handling hook event %s", event_name or "unknown")
        return web.json_response({"ok": True, "event": event_name})

    async def _handle_health(self, request: web.Request) -> web.Response:
        return web.json_response({"status": "ok"})

    async def start(self) -> None:
        if not _is_loopback_host(self.cfg.hook_server_host) and not self.cfg.hook_server_token:
            raise ValueError(
                f"Refusing to bind HookServer to non-loopback host {self.cfg.hook_server_host!r} "
                "without HOOK_SERVER_TOKEN configured"
            )
        app = web.Application(client_max_size=256 * 1024)
        app.router.add_get("/health", self._handle_health)
        app.router.add_post("/hook", self._handle_event)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.cfg.hook_server_host, self.cfg.hook_server_port)
        await site.start()
        log.info("Hook server listening on http://%s:%d/hook", self.cfg.hook_server_host, self.cfg.hook_server_port)

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
