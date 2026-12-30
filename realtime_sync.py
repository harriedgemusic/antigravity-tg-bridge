from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from watchfiles import Change, awatch

from config import Config

log = logging.getLogger(__name__)

# Noise / temporary file filters
_IGNORED_DIR_NAMES = frozenset({"scratch", ".DS_Store", "chunks", "__pycache__", ".git"})
_IGNORED_DIR_NAMES_CASEFOLD = frozenset(name.casefold() for name in _IGNORED_DIR_NAMES)
_IGNORED_FILE_NAMES = frozenset({".DS_Store"})
_IGNORED_FILE_NAMES_CASEFOLD = frozenset(name.casefold() for name in _IGNORED_FILE_NAMES)
_IGNORED_SUFFIXES = (
    ".lock",
    ".tmp",
    ".swp",
    ".swx",
    ".resolved",
    ".metadata.json",
    "-shm",
    ".shm",
    ".pyc",
    ".pyo",
    ".part",
    ".crdownload",
    "~",
)
_DATA_DIR_FILES = frozenset({"conversation_summaries.db", "conversation_summaries.db-wal"})
_WORKSPACE_FILES = frozenset({"state.vscdb", "state.vscdb-wal", "workspace.json"})
_TRANSCRIPT_REL_PATHS = frozenset(
    {
        ("logs", "transcript.jsonl"),
        ("logs", "transcript_full.jsonl"),
    }
)

# macOS CoreFoundation / Accessibility constants
_K_CF_STRING_ENCODING_UTF8 = 0x08000100
_K_AX_ERROR_SUCCESS = 0
_K_AX_ERROR_INVALID_UI_ELEMENT = -25202
_K_AX_ERROR_NOTIFICATION_UNSUPPORTED = -25207
_K_AX_ERROR_NOTIFICATION_ALREADY_REGISTERED = -25209
_K_AX_ERROR_API_DISABLED = -25211
_EXCLUDED_APP_TOKENS = (".helper", ".xpc.", ".shipit", "safariprovider", "themewidget")

_AX_APP_NOTIFICATIONS = (
    "AXWindowCreated",
    "AXFocusedWindowChanged",
    "AXMainWindowChanged",
    "AXTitleChanged",
    "AXWindowMiniaturized",
    "AXWindowDeminiaturized",
)
_AX_WINDOW_NOTIFICATIONS = (
    "AXUIElementDestroyed",
    "AXTitleChanged",
    "AXWindowMiniaturized",
    "AXWindowDeminiaturized",
)
_HEALTH_CHECK_INTERVAL_SEC = 3.0
_MAX_TRACKED_WINDOWS = 256
_DEFAULT_IDE_APP_NAME = "Antigravity IDE"
_DEFAULT_IDE_BUNDLE_ID = "com.google.antigravity-ide"


def _is_noise_name(name: str) -> bool:
    if not name:
        return True
    low = name.casefold()
    if low in _IGNORED_FILE_NAMES_CASEFOLD:
        return True
    if name.startswith(".#") or ".___jb_" in low:
        return True
    return low.endswith(_IGNORED_SUFFIXES)


def _relative_to_root(path: str | Path, root: Path) -> Path | None:
    raw = path if isinstance(path, str) else os.fspath(path)
    root_str = str(root)
    root_norm = root_str.rstrip(os.sep)
    if raw == root_norm or raw == root_str:
        return Path()
    prefix = (root_norm + os.sep) if root_norm else os.sep
    if raw.startswith(prefix):
        rel_str = raw[len(prefix):].lstrip(os.sep)
        if ".." not in rel_str.split(os.sep):
            return Path(rel_str) if rel_str else Path()
    else:
        # Handle common macOS /var, /tmp, /etc <-> /private/... aliases without stat/resolve
        alt_raw = ""
        if raw.startswith("/private/"):
            alt_raw = raw[8:]
        elif raw.startswith(("/var/", "/tmp/", "/etc/")):
            alt_raw = "/private" + raw
        if alt_raw:
            if alt_raw == root_norm:
                return Path()
            if alt_raw.startswith(prefix):
                rel_str = alt_raw[len(prefix):].lstrip(os.sep)
                if ".." not in rel_str.split(os.sep):
                    return Path(rel_str) if rel_str else Path()
        if os.path.isabs(raw) and os.path.isabs(root_str):
            if not raw.casefold().startswith(prefix.casefold()):
                return None
    candidate = Path(raw)
    try:
        return candidate.relative_to(root)
    except ValueError:
        try:
            return candidate.resolve().relative_to(root.resolve())
        except Exception:
            return None


def is_brain_relevant(path: str | Path, brain_dir: Path) -> bool:
    """Return True for transcripts, new conversation dirs, and artifact files."""
    rel = _relative_to_root(path, brain_dir)
    if rel is None or not rel.parts:
        return False
    if any(part.casefold() in _IGNORED_DIR_NAMES_CASEFOLD for part in rel.parts):
        return False
    name = rel.parts[-1]
    if _is_noise_name(name):
        return False
    if len(rel.parts) == 1:
        # New conversation directory (or top-level non-noise entry)
        return True
    if rel.parts[1] == ".system_generated":
        return rel.parts[2:] in _TRANSCRIPT_REL_PATHS
    return True


def is_data_dir_relevant(path: str | Path, data_dir: Path) -> bool:
    """Return True strictly for conversation_summaries.db and its WAL file."""
    rel = _relative_to_root(path, data_dir)
    return rel is not None and len(rel.parts) == 1 and rel.parts[0] in _DATA_DIR_FILES


def is_annotations_relevant(path: str | Path, annotations_dir: Path) -> bool:
    """Return True strictly for top-level *.pbtxt files in annotations/."""
    rel = _relative_to_root(path, annotations_dir)
    if rel is None or len(rel.parts) != 1:
        return False
    name = rel.parts[0]
    return not name.startswith(".") and name.endswith(".pbtxt")


def is_presence_relevant(path: str | Path, presence_dir: Path) -> bool:
    """Return True strictly for top-level *.lock files in presence/."""
    rel = _relative_to_root(path, presence_dir)
    if rel is None or len(rel.parts) != 1:
        return False
    name = rel.parts[0]
    return not name.startswith(".") and name.endswith(".lock")


def is_global_storage_relevant(
    path: str | Path, global_storage_dir: Path, storage_filename: str = "storage.json"
) -> bool:
    """Return True strictly for storage.json, state.vscdb, and state.vscdb-wal."""
    rel = _relative_to_root(path, global_storage_dir)
    if rel is None or len(rel.parts) != 1:
        return False
    return rel.parts[0] in {storage_filename, "state.vscdb", "state.vscdb-wal"}


def is_workspace_storage_relevant(path: str | Path, workspace_storage_dir: Path) -> bool:
    """Return True strictly for workspaceStorage/<id>/{state.vscdb,state.vscdb-wal,workspace.json}."""
    rel = _relative_to_root(path, workspace_storage_dir)
    return rel is not None and len(rel.parts) == 2 and rel.parts[1] in _WORKSPACE_FILES


def _matches_ide_app(running_app: Any, app_name: str) -> bool:
    try:
        if running_app.isTerminated():
            return False
        bid = str(running_app.bundleIdentifier() or "").lower()
        name = str(running_app.localizedName() or "")
    except Exception:
        return False

    if any(token in bid for token in _EXCLUDED_APP_TOKENS):
        return False
    target_name = (app_name or "").strip()
    if target_name.casefold() == _DEFAULT_IDE_APP_NAME.casefold():
        if bid == _DEFAULT_IDE_BUNDLE_ID:
            return True
        if bid:
            return False
        return name.casefold() == target_name.casefold()
    return bool(target_name and name.casefold() == target_name.casefold())


def _find_ide_pid(ws: Any, app_name: str) -> int:
    try:
        for app in ws.runningApplications():
            if _matches_ide_app(app, app_name):
                pid = int(app.processIdentifier())
                if pid > 0:
                    return pid
    except Exception:
        log.debug("Failed enumerating running applications", exc_info=True)
    return 0


class _AXBindings:
    """Typed ctypes bindings for macOS ApplicationServices AXObserver + CoreFoundation."""

    def __init__(self) -> None:
        self.app_svc = ctypes.CDLL(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        self.cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")

        c_void_p = ctypes.c_void_p
        c_int32 = ctypes.c_int32
        c_uint32 = ctypes.c_uint32
        c_long = ctypes.c_long
        c_ulong = ctypes.c_ulong
        c_double = ctypes.c_double
        c_bool = ctypes.c_bool
        c_char_p = ctypes.c_char_p

        self.ax_callback_type = ctypes.CFUNCTYPE(None, c_void_p, c_void_p, c_void_p, c_void_p)
        self.timer_callback_type = ctypes.CFUNCTYPE(None, c_void_p, c_void_p)

        # CoreFoundation
        self.cf.CFStringCreateWithCString.argtypes = [c_void_p, c_char_p, c_uint32]
        self.cf.CFStringCreateWithCString.restype = c_void_p
        self.cf.CFStringGetLength.argtypes = [c_void_p]
        self.cf.CFStringGetLength.restype = c_long
        self.cf.CFStringGetMaximumSizeForEncoding.argtypes = [c_long, c_uint32]
        self.cf.CFStringGetMaximumSizeForEncoding.restype = c_long
        self.cf.CFStringGetCString.argtypes = [c_void_p, c_char_p, c_long, c_uint32]
        self.cf.CFStringGetCString.restype = c_bool
        self.cf.CFStringGetTypeID.argtypes = []
        self.cf.CFStringGetTypeID.restype = c_ulong
        self.cf.CFArrayGetTypeID.argtypes = []
        self.cf.CFArrayGetTypeID.restype = c_ulong
        self.cf.CFArrayGetCount.argtypes = [c_void_p]
        self.cf.CFArrayGetCount.restype = c_long
        self.cf.CFArrayGetValueAtIndex.argtypes = [c_void_p, c_long]
        self.cf.CFArrayGetValueAtIndex.restype = c_void_p
        self.cf.CFGetTypeID.argtypes = [c_void_p]
        self.cf.CFGetTypeID.restype = c_ulong
        self.cf.CFEqual.argtypes = [c_void_p, c_void_p]
        self.cf.CFEqual.restype = c_bool
        self.cf.CFRetain.argtypes = [c_void_p]
        self.cf.CFRetain.restype = c_void_p
        self.cf.CFRelease.argtypes = [c_void_p]
        self.cf.CFRelease.restype = None

        self.cf.CFRunLoopGetCurrent.argtypes = []
        self.cf.CFRunLoopGetCurrent.restype = c_void_p
        self.cf.CFRunLoopAddSource.argtypes = [c_void_p, c_void_p, c_void_p]
        self.cf.CFRunLoopAddSource.restype = None
        self.cf.CFRunLoopRemoveSource.argtypes = [c_void_p, c_void_p, c_void_p]
        self.cf.CFRunLoopRemoveSource.restype = None
        self.cf.CFRunLoopRunInMode.argtypes = [c_void_p, c_double, c_bool]
        self.cf.CFRunLoopRunInMode.restype = c_int32
        self.cf.CFRunLoopStop.argtypes = [c_void_p]
        self.cf.CFRunLoopStop.restype = None
        self.cf.CFRunLoopWakeUp.argtypes = [c_void_p]
        self.cf.CFRunLoopWakeUp.restype = None
        self.cf.CFAbsoluteTimeGetCurrent.argtypes = []
        self.cf.CFAbsoluteTimeGetCurrent.restype = c_double
        self.cf.CFRunLoopTimerCreate.argtypes = [
            c_void_p,
            c_double,
            c_double,
            c_ulong,
            c_long,
            self.timer_callback_type,
            c_void_p,
        ]
        self.cf.CFRunLoopTimerCreate.restype = c_void_p
        self.cf.CFRunLoopAddTimer.argtypes = [c_void_p, c_void_p, c_void_p]
        self.cf.CFRunLoopAddTimer.restype = None
        self.cf.CFRunLoopRemoveTimer.argtypes = [c_void_p, c_void_p, c_void_p]
        self.cf.CFRunLoopRemoveTimer.restype = None
        self.cf.CFRunLoopTimerInvalidate.argtypes = [c_void_p]
        self.cf.CFRunLoopTimerInvalidate.restype = None
        self.k_default_mode = c_void_p.in_dll(self.cf, "kCFRunLoopDefaultMode")

        # ApplicationServices Accessibility
        self.app_svc.AXIsProcessTrusted.argtypes = []
        self.app_svc.AXIsProcessTrusted.restype = c_bool
        self.app_svc.AXUIElementCreateApplication.argtypes = [c_int32]
        self.app_svc.AXUIElementCreateApplication.restype = c_void_p
        self.app_svc.AXUIElementCopyAttributeValue.argtypes = [
            c_void_p,
            c_void_p,
            ctypes.POINTER(c_void_p),
        ]
        self.app_svc.AXUIElementCopyAttributeValue.restype = c_int32
        self.app_svc.AXUIElementGetTypeID.argtypes = []
        self.app_svc.AXUIElementGetTypeID.restype = c_ulong
        self.app_svc.AXObserverCreate.argtypes = [
            c_int32,
            self.ax_callback_type,
            ctypes.POINTER(c_void_p),
        ]
        self.app_svc.AXObserverCreate.restype = c_int32
        self.app_svc.AXObserverAddNotification.argtypes = [c_void_p, c_void_p, c_void_p, c_void_p]
        self.app_svc.AXObserverAddNotification.restype = c_int32
        self.app_svc.AXObserverRemoveNotification.argtypes = [c_void_p, c_void_p, c_void_p]
        self.app_svc.AXObserverRemoveNotification.restype = c_int32
        self.app_svc.AXObserverGetRunLoopSource.argtypes = [c_void_p]
        self.app_svc.AXObserverGetRunLoopSource.restype = c_void_p

    def cf_string(self, text: str) -> int:
        ptr = self.cf.CFStringCreateWithCString(
            None, text.encode("utf-8"), _K_CF_STRING_ENCODING_UTF8
        )
        if not ptr:
            raise MemoryError(f"CFStringCreateWithCString failed for {text!r}")
        return int(ptr)

    def read_cf_string(self, cf_str_ptr: int | None) -> str:
        if not cf_str_ptr:
            return ""
        if self.cf.CFGetTypeID(cf_str_ptr) != self.cf.CFStringGetTypeID():
            return ""
        length = int(self.cf.CFStringGetLength(cf_str_ptr))
        if length <= 0:
            return ""
        max_bytes = int(
            self.cf.CFStringGetMaximumSizeForEncoding(length, _K_CF_STRING_ENCODING_UTF8)
        )
        buf_size = max(256, min(max_bytes + 1, 1024 * 1024))
        buf = ctypes.create_string_buffer(buf_size)
        if self.cf.CFStringGetCString(cf_str_ptr, buf, buf_size, _K_CF_STRING_ENCODING_UTF8):
            return buf.value.decode("utf-8", errors="ignore")
        return ""


_NS_OBSERVER_CLS: Any = None
_NS_OBSERVER_LOCK = threading.Lock()


def _get_ns_workspace_observer_class(foundation: Any, objc_mod: Any) -> Any:
    """Create the Objective-C observer class once per process."""
    global _NS_OBSERVER_CLS
    with _NS_OBSERVER_LOCK:
        if _NS_OBSERVER_CLS is not None:
            return _NS_OBSERVER_CLS

        class _AGWorkspaceObserver(foundation.NSObject):
            def initWithCallback_(self, callback: Any) -> Any:
                self = objc_mod.super(_AGWorkspaceObserver, self).init()
                if self is None:
                    return None
                self._callback = callback
                return self

            def handleWorkspaceNotification_(self, notification: Any) -> None:
                cb = getattr(self, "_callback", None)
                if cb is not None:
                    try:
                        cb(notification)
                    except Exception:
                        log.exception("Unhandled error in NSWorkspace notification callback")

        _NS_OBSERVER_CLS = _AGWorkspaceObserver
        return _NS_OBSERVER_CLS


class MacWindowMonitor:
    """Native macOS NSWorkspace + AXObserver monitor on a dedicated CFRunLoop thread.

    Gracefully falls back to NSWorkspace-only (or no-op on non-macOS) if
    Accessibility permission is unavailable or AXObserver setup fails.
    """

    def __init__(self, app_name: str, on_event: Callable[[str], None]) -> None:
        self.app_name = app_name
        self._on_event = on_event

        self._lock = threading.Lock()
        self._ax_lock = threading.RLock()
        self._ready = threading.Event()
        self._poll_stop_event = threading.Event()
        self._stop_requested = False
        self._thread: threading.Thread | None = None
        self._runloop: int | None = None

        self._appkit: Any = None
        self._foundation: Any = None
        self._objc: Any = None
        self._ws: Any = None
        self._nc: Any = None
        self._ns_observer: Any = None

        self._ax: _AXBindings | None = None
        self._ax_callback: Any = None
        self._timer_callback: Any = None
        self._timer_ref: int | None = None
        self._ax_strings: dict[str, int] = {}
        self._ax_observer: int | None = None
        self._ax_app_el: int | None = None
        self._tracked_windows: list[int] = []
        self._attached_pid: int = 0
        self._last_seen_pid: int = 0
        self._ax_trusted: bool = False
        self._warned_untrusted: bool = False
        self._warned_ax_error: bool = False

    def _is_stop_requested(self) -> bool:
        with self._lock:
            return self._stop_requested

    @property
    def is_running(self) -> bool:
        with self._lock:
            t = self._thread
        return bool(t is not None and t.is_alive())

    @property
    def status(self) -> dict[str, Any]:
        with self._ax_lock:
            ax_trusted = self._ax_trusted
            ax_attached = self._ax_observer is not None
            attached_pid = self._attached_pid
            tracked_windows = len(self._tracked_windows)
            ns_attached = self._ns_observer is not None
        return {
            "platform_supported": sys.platform == "darwin",
            "running": self.is_running,
            "nsworkspace_attached": ns_attached,
            "ax_trusted": ax_trusted,
            "ax_attached": ax_attached,
            "attached_pid": attached_pid,
            "tracked_windows": tracked_windows,
        }

    def start(self) -> None:
        if sys.platform != "darwin":
            log.info("MacWindowMonitor disabled on non-macOS platform (%s)", sys.platform)
            return
        with self._lock:
            if self._stop_requested:
                self._ready.set()
                return
            if self._thread is not None and self._thread.is_alive():
                return
            self._poll_stop_event.clear()
            self._ready.clear()
            self._thread = threading.Thread(
                target=self._run_thread,
                name="ag-mac-window-monitor",
                daemon=True,
            )
            self._thread.start()
        self._ready.wait(timeout=2.0)

    def request_stop(self) -> None:
        with self._lock:
            self._stop_requested = True
            self._poll_stop_event.set()
            rl = self._runloop
            ax = self._ax
            if rl and ax is not None:
                try:
                    ax.cf.CFRunLoopStop(rl)
                    ax.cf.CFRunLoopWakeUp(rl)
                except Exception:
                    log.debug("Error waking CFRunLoop during stop", exc_info=True)

    def stop(self, timeout: float = 3.0) -> None:
        self.request_stop()
        with self._lock:
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        with self._lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None

    def _emit(self, reason: str) -> None:
        try:
            self._on_event(reason)
        except Exception:
            log.exception("Window event callback raised for %s", reason)

    def _init_frameworks(self) -> bool:
        try:
            import AppKit
            import Foundation
            import objc

            self._appkit = AppKit
            self._foundation = Foundation
            self._objc = objc
            self._ws = AppKit.NSWorkspace.sharedWorkspace()
            self._nc = self._ws.notificationCenter()
        except Exception as exc:
            log.warning("PyObjC AppKit unavailable; MacWindowMonitor disabled (%s)", exc)
            return False

        try:
            self._ax = _AXBindings()
            self._ax_trusted = bool(self._ax.app_svc.AXIsProcessTrusted())
            for key in (
                "AXWindows",
                "AXRole",
                *_AX_APP_NOTIFICATIONS,
                *_AX_WINDOW_NOTIFICATIONS,
            ):
                if key not in self._ax_strings:
                    self._ax_strings[key] = self._ax.cf_string(key)
            # Keep C callback trampolines strongly referenced for object lifetime
            self._ax_callback = self._ax.ax_callback_type(self._handle_ax_callback)
            self._timer_callback = self._ax.timer_callback_type(self._handle_health_timer)
        except Exception as exc:
            log.warning("AXObserver bindings unavailable; falling back to NSWorkspace (%s)", exc)
            self._release_ax_strings()
            self._ax = None
        return True

    def _release_ax_strings(self) -> None:
        with self._ax_lock:
            if self._ax is not None:
                for ptr in self._ax_strings.values():
                    try:
                        self._ax.cf.CFRelease(ptr)
                    except Exception:
                        pass
            self._ax_strings.clear()

    def _attach_ns_workspace(self) -> None:
        if self._nc is None or self._foundation is None or self._appkit is None:
            return
        try:
            obs_cls = _get_ns_workspace_observer_class(self._foundation, self._objc)
            observer = obs_cls.alloc().initWithCallback_(self._handle_workspace_notification)
            names = [
                self._appkit.NSWorkspaceDidLaunchApplicationNotification,
                self._appkit.NSWorkspaceDidTerminateApplicationNotification,
                self._appkit.NSWorkspaceDidActivateApplicationNotification,
            ]
            for name in names:
                self._nc.addObserver_selector_name_object_(
                    observer,
                    "handleWorkspaceNotification:",
                    name,
                    None,
                )
            with self._ax_lock:
                self._ns_observer = observer
        except Exception as exc:
            log.warning("Failed subscribing to NSWorkspace notifications (%s)", exc)

    def _detach_ns_workspace(self) -> None:
        with self._ax_lock:
            observer = self._ns_observer
            self._ns_observer = None
        if observer is not None:
            try:
                observer._callback = None
            except Exception:
                pass
            if self._nc is not None:
                try:
                    self._nc.removeObserver_(observer)
                except Exception:
                    log.debug("Failed removing NSWorkspace observer", exc_info=True)

    def _handle_workspace_notification(self, notification: Any) -> None:
        if self._is_stop_requested():
            return
        try:
            name = str(notification.name() or "")
            info = notification.userInfo()
            app = info.objectForKey_(self._appkit.NSWorkspaceApplicationKey) if info else None
            if app is None or not _matches_ide_app(app, self.app_name):
                return
            pid = int(app.processIdentifier())
            if name == str(self._appkit.NSWorkspaceDidLaunchApplicationNotification):
                log.debug("IDE launched (pid=%d)", pid)
                with self._ax_lock:
                    self._last_seen_pid = pid
                    self._sync_ax_attachment(preferred_pid=pid)
                self._emit("workspace:launch")
            elif name == str(self._appkit.NSWorkspaceDidTerminateApplicationNotification):
                log.debug("IDE terminated (pid=%d)", pid)
                with self._ax_lock:
                    if pid == self._last_seen_pid:
                        self._last_seen_pid = 0
                    if pid == self._attached_pid:
                        self._detach_ax_observer()
                self._emit("workspace:terminate")
            elif name == str(self._appkit.NSWorkspaceDidActivateApplicationNotification):
                log.debug("IDE activated (pid=%d)", pid)
                with self._ax_lock:
                    self._last_seen_pid = pid
                    if pid != self._attached_pid:
                        self._sync_ax_attachment(preferred_pid=pid)
                self._emit("workspace:activate")
        except Exception:
            log.exception("Failed handling NSWorkspace notification")

    def _read_element_role_with_err(self, element_ptr: int) -> tuple[str, int]:
        with self._ax_lock:
            ax = self._ax
            role_key = self._ax_strings.get("AXRole")
            if ax is None or not element_ptr or not role_key:
                return "", -1
            val = ctypes.c_void_p()
            err = int(
                ax.app_svc.AXUIElementCopyAttributeValue(element_ptr, role_key, ctypes.byref(val))
            )
            if err != _K_AX_ERROR_SUCCESS or not val.value:
                return "", err
            try:
                return ax.read_cf_string(int(val.value)), err
            finally:
                ax.cf.CFRelease(val.value)

    def _read_element_role(self, element_ptr: int) -> str:
        role, _ = self._read_element_role_with_err(element_ptr)
        return role

    def _is_tracked_window(self, element_ptr: int) -> bool:
        with self._ax_lock:
            ax = self._ax
            if ax is None or not element_ptr:
                return False
            for win_ptr in self._tracked_windows:
                if win_ptr == element_ptr:
                    return True
                try:
                    if ax.cf.CFEqual(win_ptr, element_ptr):
                        return True
                except Exception:
                    pass
            return False

    def _subscribe_window_element(self, element_ptr: int) -> None:
        with self._ax_lock:
            ax = self._ax
            obs = self._ax_observer
            if ax is None or obs is None or not element_ptr:
                return
            if self._is_tracked_window(element_ptr):
                return
            if len(self._tracked_windows) >= _MAX_TRACKED_WINDOWS:
                log.debug(
                    "Tracked AX window limit reached (%d); skipping new subscription",
                    _MAX_TRACKED_WINDOWS,
                )
                return
            subscribed_any = False
            destroyed_ok = False
            for notif_name in _AX_WINDOW_NOTIFICATIONS:
                notif_key = self._ax_strings.get(notif_name)
                if not notif_key:
                    continue
                err = ax.app_svc.AXObserverAddNotification(obs, element_ptr, notif_key, None)
                if err in (_K_AX_ERROR_SUCCESS, _K_AX_ERROR_NOTIFICATION_ALREADY_REGISTERED):
                    subscribed_any = True
                    if notif_name == "AXUIElementDestroyed":
                        destroyed_ok = True
                elif err != _K_AX_ERROR_NOTIFICATION_UNSUPPORTED:
                    log.debug("AXObserverAddNotification(%s on window) returned %d", notif_name, err)
            if not (destroyed_ok or subscribed_any):
                return
            retained = ax.cf.CFRetain(element_ptr)
            if retained:
                self._tracked_windows.append(int(retained))

    def _release_tracked_window(self, element_ptr: int) -> bool:
        with self._ax_lock:
            ax = self._ax
            if ax is None or not element_ptr:
                return False
            for idx, win_ptr in enumerate(self._tracked_windows):
                matched = win_ptr == element_ptr
                if not matched:
                    try:
                        matched = bool(ax.cf.CFEqual(win_ptr, element_ptr))
                    except Exception:
                        matched = False
                if matched:
                    self._tracked_windows.pop(idx)
                    if self._ax_observer is not None:
                        for notif_name in _AX_WINDOW_NOTIFICATIONS:
                            notif_key = self._ax_strings.get(notif_name)
                            if notif_key:
                                try:
                                    ax.app_svc.AXObserverRemoveNotification(
                                        self._ax_observer, win_ptr, notif_key
                                    )
                                except Exception:
                                    pass
                    try:
                        ax.cf.CFRelease(win_ptr)
                    except Exception:
                        pass
                    return True
            return False

    def _copy_current_ax_windows(self) -> tuple[list[int], bool]:
        with self._ax_lock:
            ax = self._ax
            app_el = self._ax_app_el
            key = self._ax_strings.get("AXWindows")
            if ax is None or app_el is None or not key:
                return [], False
            val = ctypes.c_void_p()
            err = ax.app_svc.AXUIElementCopyAttributeValue(app_el, key, ctypes.byref(val))
            if err != _K_AX_ERROR_SUCCESS or not val.value:
                return [], False
            retained_list: list[int] = []
            try:
                if ax.cf.CFGetTypeID(val.value) != ax.cf.CFArrayGetTypeID():
                    return [], False
                count = min(int(ax.cf.CFArrayGetCount(val.value)), _MAX_TRACKED_WINDOWS)
                ui_type = ax.app_svc.AXUIElementGetTypeID()
                for i in range(count):
                    win_ptr = ax.cf.CFArrayGetValueAtIndex(val.value, i)
                    if win_ptr and ax.cf.CFGetTypeID(win_ptr) == ui_type:
                        retained = ax.cf.CFRetain(win_ptr)
                        if retained:
                            retained_list.append(int(retained))
                return retained_list, True
            finally:
                ax.cf.CFRelease(val.value)

    def _subscribe_existing_windows(self) -> None:
        with self._ax_lock:
            ax = self._ax
            if ax is None or self._ax_app_el is None or self._ax_observer is None:
                return
            current_wins, ok = self._copy_current_ax_windows()
            if not ok:
                return
            try:
                for win_ptr in current_wins:
                    self._subscribe_window_element(win_ptr)
            finally:
                for win_ptr in current_wins:
                    try:
                        ax.cf.CFRelease(win_ptr)
                    except Exception:
                        pass

    def _reconcile_tracked_windows(self) -> None:
        with self._ax_lock:
            ax = self._ax
            if ax is None or self._ax_observer is None or self._ax_app_el is None:
                return
            current_wins, got_current = self._copy_current_ax_windows()
            try:
                for win_ptr in list(self._tracked_windows):
                    _role, err = self._read_element_role_with_err(win_ptr)
                    stale = err == _K_AX_ERROR_INVALID_UI_ELEMENT
                    if not stale and got_current:
                        still_present = False
                        for cur_ptr in current_wins:
                            if cur_ptr == win_ptr:
                                still_present = True
                                break
                            try:
                                if ax.cf.CFEqual(cur_ptr, win_ptr):
                                    still_present = True
                                    break
                            except Exception:
                                pass
                        if not still_present:
                            stale = True
                    if stale:
                        self._release_tracked_window(win_ptr)

                if got_current:
                    for cur_ptr in current_wins:
                        if not self._is_tracked_window(cur_ptr):
                            self._subscribe_window_element(cur_ptr)
            finally:
                for cur_ptr in current_wins:
                    try:
                        ax.cf.CFRelease(cur_ptr)
                    except Exception:
                        pass

    def _handle_ax_callback(
        self, observer_ptr: int, element_ptr: int, notif_ptr: int, refcon: int
    ) -> None:
        ax = self._ax
        if ax is None or self._is_stop_requested():
            return
        ctx = self._objc.autorelease_pool() if self._objc is not None else None
        if ctx is not None:
            ctx.__enter__()
        try:
            notif_name = ax.read_cf_string(notif_ptr)
            if not notif_name:
                return
            if notif_name == "AXWindowCreated":
                if element_ptr and self._read_element_role(int(element_ptr)) == "AXWindow":
                    self._subscribe_window_element(int(element_ptr))
                self._emit("ax:AXWindowCreated")
            elif notif_name == "AXUIElementDestroyed":
                if element_ptr and self._release_tracked_window(int(element_ptr)):
                    self._emit("ax:AXUIElementDestroyed")
            elif notif_name == "AXTitleChanged":
                if element_ptr:
                    role = self._read_element_role(int(element_ptr))
                    if role and role not in ("AXWindow", "AXApplication"):
                        return
                self._emit("ax:AXTitleChanged")
            elif notif_name in (
                "AXFocusedWindowChanged",
                "AXMainWindowChanged",
                "AXWindowMiniaturized",
                "AXWindowDeminiaturized",
            ):
                self._emit(f"ax:{notif_name}")
        except Exception:
            log.exception("Unhandled error in AXObserver callback")
        finally:
            if ctx is not None:
                ctx.__exit__(None, None, None)

    def _attach_ax_observer(self, pid: int) -> bool:
        with self._ax_lock:
            ax = self._ax
            with self._lock:
                rl = self._runloop
            if ax is None or not rl or pid <= 0:
                return False
            self._detach_ax_observer()

            obs = ctypes.c_void_p()
            err = ax.app_svc.AXObserverCreate(pid, self._ax_callback, ctypes.byref(obs))
            if err != _K_AX_ERROR_SUCCESS or not obs.value:
                if not self._warned_ax_error:
                    self._warned_ax_error = True
                    log.warning(
                        "AXObserverCreate failed for pid=%d (err=%d); falling back to polling + FSEvents",
                        pid,
                        err,
                    )
                return False

            app_el = ax.app_svc.AXUIElementCreateApplication(pid)
            if not app_el:
                ax.cf.CFRelease(obs.value)
                return False

            self._ax_observer = int(obs.value)
            self._ax_app_el = int(app_el)
            self._attached_pid = pid

            subscribed_any = False
            for notif_name in _AX_APP_NOTIFICATIONS:
                notif_key = self._ax_strings.get(notif_name)
                if not notif_key:
                    continue
                add_err = ax.app_svc.AXObserverAddNotification(
                    self._ax_observer, self._ax_app_el, notif_key, None
                )
                if add_err in (_K_AX_ERROR_SUCCESS, _K_AX_ERROR_NOTIFICATION_ALREADY_REGISTERED):
                    subscribed_any = True
                elif add_err == _K_AX_ERROR_API_DISABLED:
                    self._ax_trusted = False
                    if not self._warned_untrusted:
                        self._warned_untrusted = True
                        log.warning(
                            "Accessibility API disabled; falling back to polling + FSEvents"
                        )
                    self._detach_ax_observer()
                    return False
                elif add_err != _K_AX_ERROR_NOTIFICATION_UNSUPPORTED:
                    log.debug("AXObserverAddNotification(%s) returned %d", notif_name, add_err)

            if not subscribed_any:
                if not self._warned_ax_error:
                    self._warned_ax_error = True
                    log.warning(
                        "AXObserver could not subscribe to any notification for pid=%d; using fallback",
                        pid,
                    )
                self._detach_ax_observer()
                return False

            self._subscribe_existing_windows()

            source = ax.app_svc.AXObserverGetRunLoopSource(self._ax_observer)
            if not source:
                self._detach_ax_observer()
                return False
            missing_runloop = False
            with self._lock:
                if not self._runloop:
                    missing_runloop = True
                else:
                    ax.cf.CFRunLoopAddSource(self._runloop, source, ax.k_default_mode)
            if missing_runloop:
                self._detach_ax_observer()
                return False
            self._warned_ax_error = False
            self._warned_untrusted = False
            log.info(
                "AXObserver attached to %s (pid=%d, windows=%d)",
                self.app_name,
                pid,
                len(self._tracked_windows),
            )
            return True

    def _detach_ax_observer(self) -> None:
        with self._ax_lock:
            ax = self._ax
            if ax is None:
                self._ax_observer = None
                self._ax_app_el = None
                self._tracked_windows.clear()
                self._attached_pid = 0
                return

            obs = self._ax_observer
            app_el = self._ax_app_el
            windows = self._tracked_windows
            self._ax_observer = None
            self._ax_app_el = None
            self._tracked_windows = []
            self._attached_pid = 0

            if obs is not None:
                for win_ptr in windows:
                    for notif_name in _AX_WINDOW_NOTIFICATIONS:
                        notif_key = self._ax_strings.get(notif_name)
                        if notif_key:
                            try:
                                ax.app_svc.AXObserverRemoveNotification(obs, win_ptr, notif_key)
                            except Exception:
                                pass
                    try:
                        ax.cf.CFRelease(win_ptr)
                    except Exception:
                        pass
                if app_el is not None:
                    for notif_name in _AX_APP_NOTIFICATIONS:
                        notif_key = self._ax_strings.get(notif_name)
                        if notif_key:
                            try:
                                ax.app_svc.AXObserverRemoveNotification(obs, app_el, notif_key)
                            except Exception:
                                pass
                with self._lock:
                    rl = self._runloop
                    if rl is not None:
                        try:
                            source = ax.app_svc.AXObserverGetRunLoopSource(obs)
                            if source:
                                ax.cf.CFRunLoopRemoveSource(rl, source, ax.k_default_mode)
                        except Exception:
                            pass
                try:
                    ax.cf.CFRelease(obs)
                except Exception:
                    pass
            else:
                for win_ptr in windows:
                    try:
                        ax.cf.CFRelease(win_ptr)
                    except Exception:
                        pass

            if app_el is not None:
                try:
                    ax.cf.CFRelease(app_el)
                except Exception:
                    pass

    def _poll_running_app_pid(self) -> int:
        cur_pid = _find_ide_pid(self._ws, self.app_name)
        emit_reason: str | None = None
        with self._ax_lock:
            prev_seen = self._last_seen_pid
            if cur_pid != prev_seen:
                self._last_seen_pid = cur_pid
                if prev_seen == 0 and cur_pid > 0:
                    emit_reason = "workspace:launch"
                elif prev_seen > 0 and cur_pid == 0:
                    emit_reason = "workspace:terminate"
                else:
                    emit_reason = "workspace:pid_changed"
        if emit_reason is not None:
            self._emit(emit_reason)
        return cur_pid

    def _sync_ax_attachment(self, preferred_pid: int = 0) -> None:
        with self._ax_lock:
            ax = self._ax
            if ax is None or self._is_stop_requested():
                return
            trusted = bool(ax.app_svc.AXIsProcessTrusted())
            self._ax_trusted = trusted
            if not trusted:
                if not self._warned_untrusted:
                    self._warned_untrusted = True
                    log.warning(
                        "Accessibility permission not granted; MacWindowMonitor using polling + FSEvents fallback"
                    )
                if self._ax_observer is not None:
                    self._detach_ax_observer()
                return

            pid = preferred_pid or _find_ide_pid(self._ws, self.app_name)
            if pid <= 0:
                if self._ax_observer is not None:
                    self._detach_ax_observer()
                return
            if pid != self._attached_pid or self._ax_observer is None:
                self._attach_ax_observer(pid)

    def _handle_health_timer(self, timer_ptr: int, info_ptr: int) -> None:
        if self._is_stop_requested():
            with self._lock:
                rl = self._runloop
                ax = self._ax
                if rl and ax is not None:
                    try:
                        ax.cf.CFRunLoopStop(rl)
                    except Exception:
                        pass
            return
        ctx = self._objc.autorelease_pool() if self._objc is not None else None
        if ctx is not None:
            ctx.__enter__()
        try:
            cur_pid = self._poll_running_app_pid()
            with self._ax_lock:
                self._sync_ax_attachment(preferred_pid=cur_pid)
                self._reconcile_tracked_windows()
        except Exception:
            log.debug("MacWindowMonitor health timer error", exc_info=True)
        finally:
            if ctx is not None:
                ctx.__exit__(None, None, None)

    def _run_polling_fallback(self) -> None:
        """Keep monitoring IDE launch/terminate/PID changes even without AXObserver/CFRunLoop."""
        with self._ax_lock:
            self._last_seen_pid = _find_ide_pid(self._ws, self.app_name)
        self._ready.set()
        while not self._is_stop_requested():
            if self._poll_stop_event.wait(_HEALTH_CHECK_INTERVAL_SEC):
                break
            if self._is_stop_requested():
                break
            ctx = self._objc.autorelease_pool() if self._objc is not None else None
            if ctx is not None:
                ctx.__enter__()
            try:
                self._poll_running_app_pid()
            except Exception:
                log.debug("MacWindowMonitor polling fallback error", exc_info=True)
            finally:
                if ctx is not None:
                    ctx.__exit__(None, None, None)

    def _run_thread(self) -> None:
        pool_ctx: Any = None
        retained_rl: int | None = None
        try:
            if self._is_stop_requested():
                self._ready.set()
                return
            if not self._init_frameworks():
                self._ready.set()
                return
            pool_ctx = self._objc.autorelease_pool()
            pool_ctx.__enter__()

            if self._is_stop_requested():
                self._ready.set()
                return

            self._attach_ns_workspace()
            if self._ax is None:
                self._run_polling_fallback()
                return

            raw_rl = self._ax.cf.CFRunLoopGetCurrent()
            if raw_rl:
                retained_rl = int(self._ax.cf.CFRetain(raw_rl))
            with self._lock:
                self._runloop = retained_rl
                already_stopped = self._stop_requested

            if not already_stopped and retained_rl:
                initial_pid = _find_ide_pid(self._ws, self.app_name)
                with self._ax_lock:
                    self._last_seen_pid = initial_pid
                self._sync_ax_attachment(preferred_pid=initial_pid)
                fire_time = self._ax.cf.CFAbsoluteTimeGetCurrent() + _HEALTH_CHECK_INTERVAL_SEC
                timer = self._ax.cf.CFRunLoopTimerCreate(
                    None,
                    fire_time,
                    _HEALTH_CHECK_INTERVAL_SEC,
                    0,
                    0,
                    self._timer_callback,
                    None,
                )
                if timer:
                    self._timer_ref = int(timer)
                    self._ax.cf.CFRunLoopAddTimer(retained_rl, self._timer_ref, self._ax.k_default_mode)
                self._ready.set()
                while not self._is_stop_requested():
                    self._ax.cf.CFRunLoopRunInMode(self._ax.k_default_mode, 1.0, False)
            else:
                self._ready.set()
        except Exception:
            log.exception("MacWindowMonitor thread crashed; falling back to FSEvents")
            self._ready.set()
        finally:
            self._ready.set()
            try:
                if self._ax is not None and self._timer_ref is not None:
                    try:
                        self._ax.cf.CFRunLoopTimerInvalidate(self._timer_ref)
                        if retained_rl is not None:
                            self._ax.cf.CFRunLoopRemoveTimer(
                                retained_rl, self._timer_ref, self._ax.k_default_mode
                            )
                        self._ax.cf.CFRelease(self._timer_ref)
                    except Exception:
                        pass
                    self._timer_ref = None
                self._detach_ax_observer()
                self._detach_ns_workspace()
                with self._lock:
                    rl_to_release = self._runloop
                    self._runloop = None
                    if self._ax is not None and rl_to_release is not None:
                        try:
                            self._ax.cf.CFRelease(rl_to_release)
                        except Exception:
                            pass
                self._release_ax_strings()
            finally:
                with self._lock:
                    self._runloop = None
                if pool_ctx is not None:
                    try:
                        pool_ctx.__exit__(None, None, None)
                    except Exception:
                        pass


class RealtimeSync:
    """Real-time FSEvents + macOS AX/NSWorkspace event detector with micro-debounce."""

    def __init__(
        self,
        cfg: Config,
        on_transcript_event: Callable[[str], None],
        on_chat_event: Callable[[str], None],
        on_window_event: Callable[[str], None],
        debounce_ms: int = 40,
        enable_window_monitor: bool = True,
    ) -> None:
        self.cfg = cfg
        self._callbacks: dict[str, Callable[[str], None]] = {
            "transcript": on_transcript_event,
            "chat": on_chat_event,
            "window": on_window_event,
        }
        self.debounce_ms = max(1, int(debounce_ms))
        self._debounce_sec = self.debounce_ms / 1000.0
        self._max_wait_sec = max(self._debounce_sec * 4.0, 0.16)
        self._rust_debounce_ms = min(max(self.debounce_ms // 2, 10), 25)
        self._enable_window_monitor = enable_window_monitor

        self.brain_dir = cfg.brain_dir.resolve()
        self.data_dir = cfg.data_dir.resolve()
        self.annotations_dir = (self.data_dir / "annotations").resolve()
        self.presence_dir = (self.data_dir / "presence").resolve()
        self.storage_json = cfg.storage_json.resolve()
        self.global_storage_dir = self.storage_json.parent
        self.workspace_storage_dir = (self.storage_json.parent.parent / "workspaceStorage").resolve()

        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_event: asyncio.Event | None = None
        self._dir_appear_events: dict[str, asyncio.Event] = {}
        self._waiting_dirs: set[str] = set()
        self._tasks: list[asyncio.Task[None]] = []
        self._running = False
        self._stop_requested = False

        # Trailing-edge debounce state per category
        self._pending_handles: dict[str, asyncio.TimerHandle] = {}
        self._pending_first_ts: dict[str, float] = {}
        self._pending_last_reason: dict[str, str] = {}
        self._pending_count: dict[str, int] = {}

        self._window_monitor = (
            MacWindowMonitor(cfg.app_name, self._on_native_window_event)
            if enable_window_monitor
            else None
        )

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def window_monitor_status(self) -> dict[str, Any]:
        if self._window_monitor is None:
            return {"enabled": False, "running": False}
        info = self._window_monitor.status
        info["enabled"] = True
        return info

    def _on_native_window_event(self, reason: str) -> None:
        loop = self._loop
        if loop is None or loop.is_closed() or self._stop_requested:
            return
        try:
            loop.call_soon_threadsafe(self._schedule_event, "window", reason)
        except RuntimeError:
            pass

    def _schedule_event(self, category: str, reason: str, count: int = 1) -> None:
        loop = self._loop
        if loop is None or loop.is_closed() or self._stop_requested:
            return
        now = loop.time()
        first_ts = self._pending_first_ts.get(category)
        if first_ts is None:
            first_ts = now
            self._pending_first_ts[category] = first_ts
            self._pending_count[category] = 0

        self._pending_last_reason[category] = reason
        self._pending_count[category] = self._pending_count.get(category, 0) + max(1, count)

        old_handle = self._pending_handles.pop(category, None)
        if old_handle is not None:
            old_handle.cancel()

        target = min(now + self._debounce_sec, first_ts + self._max_wait_sec)
        delay = max(0.0, target - now)
        self._pending_handles[category] = loop.call_later(delay, self._flush_category, category)

    def _flush_category(self, category: str) -> None:
        self._pending_handles.pop(category, None)
        self._pending_first_ts.pop(category, None)
        last_reason = self._pending_last_reason.pop(category, category)
        count = self._pending_count.pop(category, 1)
        if self._stop_requested:
            return
        summary = last_reason if count <= 1 else f"{last_reason} (+{count - 1})"
        cb = self._callbacks[category]
        try:
            cb(summary)
        except Exception:
            log.exception("RealtimeSync callback failed for %s (%s)", category, summary)

    def _cancel_pending_timers(self) -> None:
        for handle in self._pending_handles.values():
            handle.cancel()
        self._pending_handles.clear()
        self._pending_first_ts.clear()
        self._pending_last_reason.clear()
        self._pending_count.clear()

    def _get_appear_event(self, label: str) -> asyncio.Event:
        ev = self._dir_appear_events.get(label)
        if ev is None:
            ev = asyncio.Event()
            self._dir_appear_events[label] = ev
        return ev

    async def _wait_for_dir(self, path: Path, label: str) -> bool:
        assert self._stop_event is not None
        appear_ev = self._get_appear_event(label)
        logged = False
        try:
            while not self._stop_event.is_set():
                if path.is_dir():
                    return True
                self._waiting_dirs.add(label)
                if not logged:
                    logged = True
                    log.debug("Waiting for watch directory to appear: %s (%s)", label, path)
                appear_ev.clear()
                if path.is_dir():
                    return True
                stop_wait = asyncio.create_task(self._stop_event.wait())
                appear_wait = asyncio.create_task(appear_ev.wait())
                try:
                    await asyncio.wait(
                        {stop_wait, appear_wait},
                        timeout=0.5,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    for t in (stop_wait, appear_wait):
                        if not t.done():
                            t.cancel()
                            try:
                                await t
                            except asyncio.CancelledError:
                                pass
            return False
        finally:
            self._waiting_dirs.discard(label)

    async def _watch_loop(
        self,
        label: str,
        directory: Path,
        *,
        recursive: bool,
        watch_filter: Callable[[Change, str], bool],
        on_changes: Callable[[set[tuple[Change, str]]], None],
    ) -> None:
        assert self._stop_event is not None
        while not self._stop_event.is_set():
            if not await self._wait_for_dir(directory, label):
                return
            try:
                async for changes in awatch(
                    directory,
                    watch_filter=watch_filter,
                    debounce=self._rust_debounce_ms,
                    step=10,
                    stop_event=self._stop_event,
                    recursive=recursive,
                    ignore_permission_denied=True,
                ):
                    if self._stop_event.is_set():
                        return
                    if changes:
                        on_changes(changes)
                if not self._stop_event.is_set():
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=0.25)
                    except asyncio.TimeoutError:
                        pass
            except asyncio.CancelledError:
                raise
            except FileNotFoundError:
                log.debug("Watch directory disappeared (%s): %s", label, directory)
                await asyncio.sleep(0.25)
            except Exception:
                log.exception("Watcher loop error (%s) on %s; retrying", label, directory)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    pass

    def _handle_brain_changes(self, changes: set[tuple[Change, str]]) -> None:
        if not changes:
            return
        last_reason = "brain:change"
        for _change, raw_path in changes:
            rel = _relative_to_root(raw_path, self.brain_dir)
            last_reason = f"brain:{rel.as_posix()}" if rel is not None else "brain:change"
        self._schedule_event("transcript", last_reason, count=len(changes))

    def _handle_data_dir_changes(self, changes: set[tuple[Change, str]]) -> None:
        if not changes:
            return
        last_reason: str | None = None
        data_count = 0
        for _change, raw_path in changes:
            name = Path(raw_path).name
            if name in _DATA_DIR_FILES:
                last_reason = f"data:{name}"
                data_count += 1
            elif name in {"brain", "annotations", "presence"}:
                ev = self._dir_appear_events.get(name)
                if ev is not None:
                    ev.set()
        if data_count and last_reason is not None:
            self._schedule_event("chat", last_reason, count=data_count)

    def _handle_annotations_changes(self, changes: set[tuple[Change, str]]) -> None:
        if not changes:
            return
        last_name = Path(next(reversed(list(changes)))[1]).name
        self._schedule_event("chat", f"annotations:{last_name}", count=len(changes))

    def _handle_presence_changes(self, changes: set[tuple[Change, str]]) -> None:
        if not changes:
            return
        last_name = Path(next(reversed(list(changes)))[1]).name
        self._schedule_event("chat", f"presence:{last_name}", count=len(changes))

    def _handle_global_storage_changes(self, changes: set[tuple[Change, str]]) -> None:
        if not changes:
            return
        last_name = Path(next(reversed(list(changes)))[1]).name
        reason = f"globalStorage:{last_name}"
        self._schedule_event("chat", reason, count=len(changes))
        self._schedule_event("window", reason, count=len(changes))

    def _handle_workspace_storage_changes(self, changes: set[tuple[Change, str]]) -> None:
        if not changes:
            return
        last_reason = "workspaceStorage:change"
        for _change, raw_path in changes:
            rel = _relative_to_root(raw_path, self.workspace_storage_dir)
            suffix = rel.as_posix() if rel is not None else Path(raw_path).name
            last_reason = f"workspaceStorage:{suffix}"
        self._schedule_event("chat", last_reason, count=len(changes))
        self._schedule_event("window", last_reason, count=len(changes))

    def _data_dir_filter(self, _change: Change, raw_path: str) -> bool:
        if is_data_dir_relevant(raw_path, self.data_dir):
            return True
        rel = _relative_to_root(raw_path, self.data_dir)
        if rel is None or len(rel.parts) != 1:
            return False
        name = rel.parts[0]
        if name in {"brain", "annotations", "presence"}:
            target_dir = self.data_dir / name
            if name in self._waiting_dirs and target_dir.is_dir():
                return True
            if not target_dir.is_dir():
                return True
        return False

    async def run(self) -> None:
        if self._running:
            return
        self._loop = asyncio.get_running_loop()
        self._stop_requested = False
        self._stop_event = asyncio.Event()
        self._dir_appear_events = {
            name: asyncio.Event() for name in ("brain", "annotations", "presence")
        }
        self._waiting_dirs.clear()
        self._running = True

        storage_name = self.storage_json.name
        watch_specs = [
            (
                "brain",
                self.brain_dir,
                True,
                lambda _c, p: is_brain_relevant(p, self.brain_dir),
                self._handle_brain_changes,
            ),
            (
                "data_dir",
                self.data_dir,
                False,
                self._data_dir_filter,
                self._handle_data_dir_changes,
            ),
            (
                "annotations",
                self.annotations_dir,
                False,
                lambda _c, p: is_annotations_relevant(p, self.annotations_dir),
                self._handle_annotations_changes,
            ),
            (
                "presence",
                self.presence_dir,
                False,
                lambda _c, p: is_presence_relevant(p, self.presence_dir),
                self._handle_presence_changes,
            ),
            (
                "globalStorage",
                self.global_storage_dir,
                False,
                lambda _c, p: is_global_storage_relevant(p, self.global_storage_dir, storage_name),
                self._handle_global_storage_changes,
            ),
            (
                "workspaceStorage",
                self.workspace_storage_dir,
                True,
                lambda _c, p: is_workspace_storage_relevant(p, self.workspace_storage_dir),
                self._handle_workspace_storage_changes,
            ),
        ]

        try:
            self._tasks = [
                asyncio.create_task(
                    self._watch_loop(
                        label, directory, recursive=rec, watch_filter=flt, on_changes=cb
                    ),
                    name=f"realtime-watch-{label}",
                )
                for label, directory, rec, flt, cb in watch_specs
            ]

            if self._window_monitor is not None and not self._stop_requested:
                try:
                    await asyncio.to_thread(self._window_monitor.start)
                except Exception:
                    log.exception("Failed starting MacWindowMonitor; continuing with FSEvents only")

            await asyncio.gather(*self._tasks)
        except asyncio.CancelledError:
            raise
        finally:
            await self.close()

    def stop(self) -> None:
        self._stop_requested = True
        loop = self._loop
        stop_ev = self._stop_event
        appear_evs = list(self._dir_appear_events.values())

        def _stop_on_loop() -> None:
            self._cancel_pending_timers()
            if stop_ev is not None:
                stop_ev.set()
            for ev in appear_evs:
                ev.set()

        if loop is not None and not loop.is_closed():
            try:
                on_loop = asyncio.get_running_loop() is loop
            except RuntimeError:
                on_loop = False
            if on_loop:
                _stop_on_loop()
            else:
                try:
                    loop.call_soon_threadsafe(_stop_on_loop)
                except RuntimeError:
                    pass
        else:
            self._cancel_pending_timers()

        if self._window_monitor is not None:
            self._window_monitor.request_stop()

    async def close(self) -> None:
        self.stop()
        tasks = list(self._tasks)
        self._tasks.clear()
        current = asyncio.current_task()
        pending = [t for t in tasks if t is not current and not t.done()]
        if pending:
            done, still_pending = await asyncio.wait(pending, timeout=2.0)
            _ = done
            for t in still_pending:
                t.cancel()
            if still_pending:
                await asyncio.gather(*still_pending, return_exceptions=True)

        if self._window_monitor is not None and self._window_monitor.is_running:
            try:
                await asyncio.to_thread(self._window_monitor.stop, 3.0)
            except Exception:
                log.debug("Error stopping MacWindowMonitor", exc_info=True)

        self._cancel_pending_timers()
        self._running = False
