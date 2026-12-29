from __future__ import annotations

import ctypes
import re
import sys
import threading
import time
from ctypes import (
    POINTER,
    byref,
    c_bool,
    c_char_p,
    c_double,
    c_float,
    c_int32,
    c_int64,
    c_long,
    c_uint16,
    c_uint32,
    c_uint64,
    c_ulong,
    c_void_p,
)
from dataclasses import dataclass
from typing import Any, Callable

# CoreFoundation / ApplicationServices / CoreGraphics constants
_K_CF_STRING_ENCODING_UTF8 = 0x08000100
_K_CF_NUMBER_SINT64_TYPE = 4
_K_CF_NUMBER_FLOAT64_TYPE = 6
_K_AX_ERROR_SUCCESS = 0
_K_CG_WINDOW_LIST_OPTION_ALL = 0
_K_CG_NULL_WINDOW_ID = 0
_K_CG_EVENT_FLAG_SHIFT = 1 << 17
_K_CG_EVENT_FLAG_CONTROL = 1 << 18
_K_CG_EVENT_FLAG_COMMAND = 1 << 20
_K_NS_APP_ACTIVATE_IGNORING_OTHER_APPS = 2

_EXCLUDED_APP_TOKENS = (".helper", ".xpc.", ".shipit", "safariprovider", "themewidget")
# Roles that never host interactive controls, textareas, menus, or nested buttons.
_SAFE_LEAF_ROLES = frozenset({"AXStaticText", "AXImage", "AXListMarker"})
_POPUP_ROLES = frozenset(
    {"AXButton", "AXPopUpButton", "AXMenuButton", "AXMenuItem", "AXCheckBox", "AXRadioButton"}
)

_RE_MESSAGE_INPUT_EXACT = re.compile(r"^message input$", re.IGNORECASE)
_RE_MESSAGE_INPUT = re.compile(r"message input", re.IGNORECASE)
_RE_PROMPT_LABEL = re.compile(
    r"(message|ask|prompt|введите|сообщение|chat|follow.?up|reply|запрос|чат)",
    re.IGNORECASE,
)
_RE_SEND_BTN = re.compile(r"^(send message|submit|send)$", re.IGNORECASE)
_RE_PASTE_TITLE = re.compile(r"^(Paste|Вставить)$", re.IGNORECASE)
_RE_CONVERSATION = re.compile(r"^Conversation:\s*", re.IGNORECASE)
_RE_MODEL = re.compile(r"^Select model,\s*current:\s*", re.IGNORECASE)
_RE_PERMISSION = re.compile(r"^Agent permissions preset selector,\s*current:\s*", re.IGNORECASE)
_RE_PULSE = re.compile(r"^pulse AGY", re.IGNORECASE)
_RE_ACCEPT_ALL = re.compile(r"^accept\s+all$", re.IGNORECASE)
_RE_STOP_GEN = re.compile(r"^(stop|cancel)(\s+generation|\s+response|\s+streaming)?$", re.IGNORECASE)
_RE_REVIEW = re.compile(r"^Review$", re.IGNORECASE)
_RE_UNDO = re.compile(r"^Undo to this point$", re.IGNORECASE)
_RE_FORK = re.compile(r"^Fork Conversation$", re.IGNORECASE)
_RE_SEARCH_CONVS = re.compile(r"^Search Conversations$", re.IGNORECASE)
_RE_SEARCH_CONV_PH = re.compile(r"search.*conversation", re.IGNORECASE)
_RE_LEADING_BULLET = re.compile(r"^[✓✔•▸›\-\s]+")
_RE_WHITESPACE = re.compile(r"\s+")

_AX_MSG_TIMEOUT_SEC = 2.5
_MAX_CF_STRING_BYTES = 4 * 1024 * 1024


def _norm_ws(text: str) -> str:
    return _RE_WHITESPACE.sub(" ", text or "").strip()


def _norm_popup_label(text: str) -> str:
    return _norm_ws(_RE_LEADING_BULLET.sub("", text or "")).lower()


class _CFBag:
    """Tracks owned CoreFoundation/ObjC references and releases them on close."""

    def __init__(self, cf: Any, objc_release: Callable[[int], None] | None = None) -> None:
        self._cf = cf
        self._objc_release = objc_release
        self._cf_refs: list[int] = []
        self._objc_refs: list[int] = []

    def own(self, ptr: int | None) -> int | None:
        if ptr:
            self._cf_refs.append(int(ptr))
            return int(ptr)
        return None

    def retain(self, ptr: int | None) -> int | None:
        if not ptr:
            return None
        retained = self._cf.CFRetain(ptr)
        if retained:
            p = int(retained)
            self._cf_refs.append(p)
            return p
        return None

    def own_objc(self, ptr: int | None) -> int | None:
        if ptr and self._objc_release is not None:
            self._objc_refs.append(int(ptr))
            return int(ptr)
        return None

    def close(self) -> None:
        while self._cf_refs:
            ref = self._cf_refs.pop()
            try:
                self._cf.CFRelease(ref)
            except Exception:
                pass
        if self._objc_release is not None:
            while self._objc_refs:
                ref = self._objc_refs.pop()
                try:
                    self._objc_release(ref)
                except Exception:
                    pass

    def __enter__(self) -> _CFBag:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class _ElementBucketSet:
    """CFHash-bucketed element membership check with exact CFEqual verification."""

    def __init__(self, ax: _MacAX) -> None:
        self._ax = ax
        self._buckets: dict[int, list[int]] = {}

    def add(self, el: int) -> None:
        h = self._ax.cf_hash(el)
        bucket = self._buckets.setdefault(h, [])
        for existing in bucket:
            if self._ax.is_same_element(existing, el):
                return
        bucket.append(el)

    def pop(self, el: int) -> None:
        h = self._ax.cf_hash(el)
        bucket = self._buckets.get(h)
        if not bucket:
            return
        for i in range(len(bucket) - 1, -1, -1):
            if self._ax.is_same_element(bucket[i], el):
                bucket.pop(i)
                break
        if not bucket:
            self._buckets.pop(h, None)

    def __contains__(self, el: int) -> bool:
        bucket = self._buckets.get(self._ax.cf_hash(el))
        if not bucket:
            return False
        for existing in bucket:
            if self._ax.is_same_element(existing, el):
                return True
        return False


class _AutoReleasePool:
    def __init__(self, objc: Any) -> None:
        self._objc = objc
        self._pool: int | None = None

    def __enter__(self) -> _AutoReleasePool:
        self._pool = self._objc.objc_autoreleasePoolPush()
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._pool is not None:
            self._objc.objc_autoreleasePoolPop(self._pool)
            self._pool = None


@dataclass
class _WindowInfo:
    win: int
    title: str
    minimized: bool
    is_main: bool
    win_count: int
    source: str


@dataclass
class _WindowCtx:
    info: _WindowInfo | None
    prev_app: int | None
    was_active: bool


@dataclass
class _PromptPair:
    ta: int | None
    send_btn: int | None
    walk: dict[str, Any]


class _MacAX:
    """Typed ctypes bindings for macOS Accessibility, CoreGraphics, and NSWorkspace."""

    def __init__(self) -> None:
        self.cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        self.app_svc = ctypes.CDLL(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        self.cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
        self.objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")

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
        self.cf.CFBooleanGetTypeID.argtypes = []
        self.cf.CFBooleanGetTypeID.restype = c_ulong
        self.cf.CFBooleanGetValue.argtypes = [c_void_p]
        self.cf.CFBooleanGetValue.restype = c_bool
        self.cf.CFNumberGetTypeID.argtypes = []
        self.cf.CFNumberGetTypeID.restype = c_ulong
        self.cf.CFNumberGetValue.argtypes = [c_void_p, c_long, c_void_p]
        self.cf.CFNumberGetValue.restype = c_bool
        self.cf.CFArrayGetTypeID.argtypes = []
        self.cf.CFArrayGetTypeID.restype = c_ulong
        self.cf.CFArrayGetCount.argtypes = [c_void_p]
        self.cf.CFArrayGetCount.restype = c_long
        self.cf.CFArrayGetValueAtIndex.argtypes = [c_void_p, c_long]
        self.cf.CFArrayGetValueAtIndex.restype = c_void_p
        self.cf.CFDictionaryGetTypeID.argtypes = []
        self.cf.CFDictionaryGetTypeID.restype = c_ulong
        self.cf.CFDictionaryGetValue.argtypes = [c_void_p, c_void_p]
        self.cf.CFDictionaryGetValue.restype = c_void_p
        self.cf.CFGetTypeID.argtypes = [c_void_p]
        self.cf.CFGetTypeID.restype = c_ulong
        self.cf.CFHash.argtypes = [c_void_p]
        self.cf.CFHash.restype = c_ulong
        self.cf.CFEqual.argtypes = [c_void_p, c_void_p]
        self.cf.CFEqual.restype = c_bool
        self.cf.CFRetain.argtypes = [c_void_p]
        self.cf.CFRetain.restype = c_void_p
        self.cf.CFRelease.argtypes = [c_void_p]
        self.cf.CFRelease.restype = None

        self._t_string = int(self.cf.CFStringGetTypeID())
        self._t_bool = int(self.cf.CFBooleanGetTypeID())
        self._t_number = int(self.cf.CFNumberGetTypeID())
        self._t_array = int(self.cf.CFArrayGetTypeID())
        self._t_dict = int(self.cf.CFDictionaryGetTypeID())
        self._k_true = int(c_void_p.in_dll(self.cf, "kCFBooleanTrue").value or 0)
        self._k_false = int(c_void_p.in_dll(self.cf, "kCFBooleanFalse").value or 0)

        # ApplicationServices Accessibility
        self.app_svc.AXUIElementCreateApplication.argtypes = [c_int32]
        self.app_svc.AXUIElementCreateApplication.restype = c_void_p
        self.app_svc.AXUIElementCopyAttributeValue.argtypes = [c_void_p, c_void_p, POINTER(c_void_p)]
        self.app_svc.AXUIElementCopyAttributeValue.restype = c_int32
        self.app_svc.AXUIElementSetAttributeValue.argtypes = [c_void_p, c_void_p, c_void_p]
        self.app_svc.AXUIElementSetAttributeValue.restype = c_int32
        self.app_svc.AXUIElementPerformAction.argtypes = [c_void_p, c_void_p]
        self.app_svc.AXUIElementPerformAction.restype = c_int32
        self.app_svc.AXUIElementCopyActionNames.argtypes = [c_void_p, POINTER(c_void_p)]
        self.app_svc.AXUIElementCopyActionNames.restype = c_int32
        self.app_svc.AXUIElementSetMessagingTimeout.argtypes = [c_void_p, c_float]
        self.app_svc.AXUIElementSetMessagingTimeout.restype = c_int32
        self.app_svc.AXUIElementGetTypeID.argtypes = []
        self.app_svc.AXUIElementGetTypeID.restype = c_ulong
        self._t_ax_el = int(self.app_svc.AXUIElementGetTypeID())

        # CoreGraphics
        self.cg.CGWindowListCopyWindowInfo.argtypes = [c_uint32, c_uint32]
        self.cg.CGWindowListCopyWindowInfo.restype = c_void_p
        self.cg.CGEventCreateKeyboardEvent.argtypes = [c_void_p, c_uint16, c_bool]
        self.cg.CGEventCreateKeyboardEvent.restype = c_void_p
        self.cg.CGEventSetFlags.argtypes = [c_void_p, c_uint64]
        self.cg.CGEventSetFlags.restype = None
        self.cg.CGEventPostToPid.argtypes = [c_int32, c_void_p]
        self.cg.CGEventPostToPid.restype = None

        # Objective-C runtime (scalar/pointer returns only -> valid on arm64 & x86_64)
        self.objc.objc_getClass.argtypes = [c_char_p]
        self.objc.objc_getClass.restype = c_void_p
        self.objc.sel_registerName.argtypes = [c_char_p]
        self.objc.sel_registerName.restype = c_void_p
        self.objc.objc_autoreleasePoolPush.argtypes = []
        self.objc.objc_autoreleasePoolPush.restype = c_void_p
        self.objc.objc_autoreleasePoolPop.argtypes = [c_void_p]
        self.objc.objc_autoreleasePoolPop.restype = None

        self._msg_id = ctypes.CFUNCTYPE(c_void_p, c_void_p, c_void_p)(("objc_msgSend", self.objc))
        self._msg_id_ulong = ctypes.CFUNCTYPE(c_void_p, c_void_p, c_void_p, c_ulong)(
            ("objc_msgSend", self.objc)
        )
        self._msg_ulong = ctypes.CFUNCTYPE(c_ulong, c_void_p, c_void_p)(("objc_msgSend", self.objc))
        self._msg_int = ctypes.CFUNCTYPE(c_int32, c_void_p, c_void_p)(("objc_msgSend", self.objc))
        self._msg_bool = ctypes.CFUNCTYPE(c_bool, c_void_p, c_void_p)(("objc_msgSend", self.objc))
        self._msg_bool_ulong = ctypes.CFUNCTYPE(c_bool, c_void_p, c_void_p, c_ulong)(
            ("objc_msgSend", self.objc)
        )
        self._msg_cstr = ctypes.CFUNCTYPE(c_char_p, c_void_p, c_void_p)(("objc_msgSend", self.objc))
        self._msg_void = ctypes.CFUNCTYPE(None, c_void_p, c_void_p)(("objc_msgSend", self.objc))

        self._cls_ws = self.objc.objc_getClass(b"NSWorkspace")
        self._sel_shared_ws = self.objc.sel_registerName(b"sharedWorkspace")
        self._sel_running_apps = self.objc.sel_registerName(b"runningApplications")
        self._sel_front_app = self.objc.sel_registerName(b"frontmostApplication")
        self._sel_count = self.objc.sel_registerName(b"count")
        self._sel_obj_at = self.objc.sel_registerName(b"objectAtIndex:")
        self._sel_bid = self.objc.sel_registerName(b"bundleIdentifier")
        self._sel_name = self.objc.sel_registerName(b"localizedName")
        self._sel_pid = self.objc.sel_registerName(b"processIdentifier")
        self._sel_terminated = self.objc.sel_registerName(b"isTerminated")
        self._sel_active = self.objc.sel_registerName(b"isActive")
        self._sel_activate = self.objc.sel_registerName(b"activateWithOptions:")
        self._sel_utf8 = self.objc.sel_registerName(b"UTF8String")
        self._sel_retain = self.objc.sel_registerName(b"retain")
        self._sel_release = self.objc.sel_registerName(b"release")

        # Interned immortal CFStrings (kept for process lifetime)
        self._cf_keys: dict[str, int] = {}
        for name in (
            "AXManualAccessibility",
            "AXWindows",
            "AXMainWindow",
            "AXFocusedWindow",
            "AXFocusedUIElement",
            "AXMenuBar",
            "AXMenuItemMarkChar",
            "AXChildren",
            "AXParent",
            "AXRole",
            "AXSubrole",
            "AXTitle",
            "AXDescription",
            "AXPlaceholderValue",
            "AXValue",
            "AXIdentifier",
            "AXMinimized",
            "AXMain",
            "AXFocused",
            "AXEnabled",
            "AXPress",
            "AXRaise",
            "AXCancel",
            "kCGWindowOwnerPID",
            "kCGWindowLayer",
            "kCGWindowName",
            "kCGWindowBounds",
            "kCGWindowNumber",
            "kCGWindowIsOnscreen",
            "Width",
            "Height",
        ):
            self._cf_keys[name] = self._make_cf_string(name)

    def _make_cf_string(self, text: str) -> int:
        ptr = self.cf.CFStringCreateWithCString(None, text.encode("utf-8"), _K_CF_STRING_ENCODING_UTF8)
        if not ptr:
            raise MemoryError(f"CFStringCreateWithCString failed for {text!r}")
        return int(ptr)

    def key(self, name: str) -> int:
        k = self._cf_keys.get(name)
        if k is None:
            k = self._make_cf_string(name)
            self._cf_keys[name] = k
        return k

    def cf_hash(self, ptr: int) -> int:
        return int(self.cf.CFHash(ptr))

    def is_same_element(self, a: int | None, b: int | None) -> bool:
        if not a or not b:
            return False
        if a == b:
            return True
        return bool(self.cf.CFEqual(a, b))

    def _ns_str(self, obj_ptr: int | None) -> str:
        if not obj_ptr:
            return ""
        p = self._msg_cstr(obj_ptr, self._sel_utf8)
        if not p:
            return ""
        return p.decode("utf-8", errors="replace")

    def retain_objc(self, obj_ptr: int | None) -> int | None:
        if not obj_ptr:
            return None
        r = self._msg_id(obj_ptr, self._sel_retain)
        return int(r) if r else None

    def release_objc(self, obj_ptr: int) -> None:
        if obj_ptr:
            self._msg_void(obj_ptr, self._sel_release)

    def new_bag(self) -> _CFBag:
        return _CFBag(self.cf, self.release_objc)

    def read_cf_string(self, ptr: int | None) -> str:
        if not ptr or int(self.cf.CFGetTypeID(ptr)) != self._t_string:
            return ""
        length = int(self.cf.CFStringGetLength(ptr))
        if length <= 0:
            return ""
        max_bytes = int(self.cf.CFStringGetMaximumSizeForEncoding(length, _K_CF_STRING_ENCODING_UTF8))
        if max_bytes <= 0:
            return ""
        buf_size = min(max_bytes + 1, _MAX_CF_STRING_BYTES)
        buf = ctypes.create_string_buffer(buf_size)
        if self.cf.CFStringGetCString(ptr, buf, buf_size, _K_CF_STRING_ENCODING_UTF8):
            return buf.value.decode("utf-8", errors="replace")
        return ""

    def read_cf_bool(self, ptr: int | None) -> bool | None:
        if not ptr or int(self.cf.CFGetTypeID(ptr)) != self._t_bool:
            return None
        return bool(self.cf.CFBooleanGetValue(ptr))

    def read_cf_number(self, ptr: int | None) -> float | None:
        if not ptr or int(self.cf.CFGetTypeID(ptr)) != self._t_number:
            return None
        i64 = c_int64()
        if self.cf.CFNumberGetValue(ptr, _K_CF_NUMBER_SINT64_TYPE, byref(i64)):
            return float(i64.value)
        f64 = c_double()
        if self.cf.CFNumberGetValue(ptr, _K_CF_NUMBER_FLOAT64_TYPE, byref(f64)):
            return float(f64.value)
        return None

    def set_msg_timeout(self, el: int, timeout_sec: float = _AX_MSG_TIMEOUT_SEC) -> None:
        try:
            self.app_svc.AXUIElementSetMessagingTimeout(el, float(timeout_sec))
        except Exception:
            pass

    def copy_attr(self, el: int | None, name: str) -> int | None:
        if not el:
            return None
        val = c_void_p()
        err = int(self.app_svc.AXUIElementCopyAttributeValue(el, self.key(name), byref(val)))
        if err == _K_AX_ERROR_SUCCESS and val.value:
            return int(val.value)
        return None

    def get_str(self, el: int | None, name: str) -> str:
        ptr = self.copy_attr(el, name)
        if not ptr:
            return ""
        try:
            return self.read_cf_string(ptr)
        finally:
            self.cf.CFRelease(ptr)

    def get_bool(self, el: int | None, name: str) -> bool | None:
        ptr = self.copy_attr(el, name)
        if not ptr:
            return None
        try:
            return self.read_cf_bool(ptr)
        finally:
            self.cf.CFRelease(ptr)

    def get_el(self, el: int | None, name: str, bag: _CFBag) -> int | None:
        ptr = self.copy_attr(el, name)
        if not ptr:
            return None
        if int(self.cf.CFGetTypeID(ptr)) != self._t_ax_el:
            self.cf.CFRelease(ptr)
            return None
        self.set_msg_timeout(ptr)
        return bag.own(ptr)

    def copy_children_owned(self, el: int | None, attr_name: str = "AXChildren") -> list[int]:
        arr_ptr = self.copy_attr(el, attr_name)
        if not arr_ptr:
            return []
        out: list[int] = []
        try:
            if int(self.cf.CFGetTypeID(arr_ptr)) != self._t_array:
                return []
            cnt = int(self.cf.CFArrayGetCount(arr_ptr))
            for i in range(cnt):
                child = self.cf.CFArrayGetValueAtIndex(arr_ptr, i)
                if child:
                    retained = self.cf.CFRetain(child)
                    if retained:
                        cptr = int(retained)
                        self.set_msg_timeout(cptr)
                        out.append(cptr)
            return out
        finally:
            self.cf.CFRelease(arr_ptr)

    def set_bool_attr(self, el: int | None, name: str, value: bool) -> int:
        if not el:
            return -1
        bref = self._k_true if value else self._k_false
        if not bref:
            return -1
        return int(self.app_svc.AXUIElementSetAttributeValue(el, self.key(name), bref))

    def perform_action(self, el: int | None, action_name: str) -> int:
        if not el:
            return -1
        return int(self.app_svc.AXUIElementPerformAction(el, self.key(action_name)))

    def has_action(self, el: int | None, action_name: str) -> bool:
        if not el or not action_name:
            return False
        arr_ptr = c_void_p()
        err = int(self.app_svc.AXUIElementCopyActionNames(el, byref(arr_ptr)))
        if err != _K_AX_ERROR_SUCCESS or not arr_ptr.value:
            return False
        try:
            if int(self.cf.CFGetTypeID(arr_ptr.value)) != self._t_array:
                return False
            cnt = int(self.cf.CFArrayGetCount(arr_ptr.value))
            for i in range(cnt):
                item = self.cf.CFArrayGetValueAtIndex(arr_ptr.value, i)
                if item and self.read_cf_string(int(item)) == action_name:
                    return True
            return False
        finally:
            self.cf.CFRelease(arr_ptr.value)

    def get_front_app(self) -> int | None:
        ws = self._msg_id(self._cls_ws, self._sel_shared_ws)
        if not ws:
            return None
        app = self._msg_id(ws, self._sel_front_app)
        return int(app) if app else None

    def get_app_pid(self, app_ptr: int | None) -> int:
        if not app_ptr:
            return 0
        return int(self._msg_int(app_ptr, self._sel_pid))

    def is_app_active(self, app_ptr: int | None) -> bool:
        if not app_ptr:
            return False
        return bool(self._msg_bool(app_ptr, self._sel_active))

    def activate_app(self, app_ptr: int | None) -> bool:
        if not app_ptr:
            return False
        return bool(
            self._msg_bool_ulong(app_ptr, self._sel_activate, _K_NS_APP_ACTIVATE_IGNORING_OTHER_APPS)
        )

    def find_running_app(self, app_name: str) -> int | None:
        ws = self._msg_id(self._cls_ws, self._sel_shared_ws)
        if not ws:
            return None
        apps = self._msg_id(ws, self._sel_running_apps)
        if not apps:
            return None
        want = str(app_name or "")
        low = want.lower()
        fallback: int | None = None
        cnt = int(self._msg_ulong(apps, self._sel_count))
        for i in range(cnt):
            app = self._msg_id_ulong(apps, self._sel_obj_at, i)
            if not app:
                continue
            if self._msg_bool(app, self._sel_terminated):
                continue
            nm = self._ns_str(self._msg_id(app, self._sel_name))
            bid_low = self._ns_str(self._msg_id(app, self._sel_bid)).lower()
            if any(tok in bid_low for tok in _EXCLUDED_APP_TOKENS):
                continue
            if bid_low == "com.google.antigravity-ide":
                return int(app)
            if want and nm == want:
                return int(app)
            if fallback is None and ((low and nm.lower() == low) or "antigravity-ide" in bid_low):
                fallback = int(app)
        return fallback

    def restore_front_app(self, prev_app: int | None, target_pid: int) -> None:
        if not prev_app:
            return
        prev_pid = self.get_app_pid(prev_app)
        if not prev_pid or prev_pid == target_pid:
            return
        cur = self.get_front_app()
        if self.get_app_pid(cur) == target_pid:
            self.activate_app(prev_app)

    def create_app_element(self, pid: int, bag: _CFBag) -> int | None:
        ptr = self.app_svc.AXUIElementCreateApplication(int(pid))
        if not ptr:
            return None
        p = int(ptr)
        self.set_msg_timeout(p)
        return bag.own(p)

    def enable_manual_accessibility(self, root: int | None) -> tuple[bool, int]:
        if not root:
            return False, -1
        if self.get_bool(root, "AXManualAccessibility") is True:
            return True, 0
        err = self.set_bool_attr(root, "AXManualAccessibility", True)
        if err == _K_AX_ERROR_SUCCESS:
            time.sleep(0.15)
            return True, 0
        return False, err

    def send_key_to_pid(self, pid: int, key_code: int, flags: int = 0) -> bool:
        if pid <= 0:
            return False
        down = self.cg.CGEventCreateKeyboardEvent(None, int(key_code), True)
        up = self.cg.CGEventCreateKeyboardEvent(None, int(key_code), False)
        if not down or not up:
            if down:
                self.cf.CFRelease(down)
            if up:
                self.cf.CFRelease(up)
            return False
        try:
            mask = int(flags or 0)
            self.cg.CGEventSetFlags(down, mask)
            self.cg.CGEventSetFlags(up, mask)
            self.cg.CGEventPostToPid(int(pid), down)
            time.sleep(0.03)
            self.cg.CGEventPostToPid(int(pid), up)
            return True
        finally:
            self.cf.CFRelease(down)
            self.cf.CFRelease(up)

    def walk_ax(
        self,
        root: int | None,
        visitor: Callable[[int, str, int, list[tuple[int, str]]], bool | None],
        *,
        max_depth: int = 80,
        max_nodes: int = 25000,
        deadline: float | None = None,
        leaf_roles: frozenset[str] = _SAFE_LEAF_ROLES,
    ) -> dict[str, Any]:
        visited = 0
        truncated = False
        reason = ""
        ancestors: list[tuple[int, str]] = []
        ancestor_set = _ElementBucketSet(self)

        def step(el: int, depth: int) -> bool:
            nonlocal visited, truncated, reason
            if not el:
                return True
            if deadline is not None and time.monotonic() >= deadline:
                truncated = True
                reason = "timeout"
                return False
            if depth > max_depth:
                truncated = True
                if not reason:
                    reason = "max_depth"
                return True
            if visited >= max_nodes:
                truncated = True
                reason = "max_nodes"
                return False
            if el in ancestor_set:
                truncated = True
                if not reason:
                    reason = "cycle"
                return True
            visited += 1
            role = self.get_str(el, "AXRole")
            keep_going = visitor(el, role, depth, ancestors)
            if keep_going is False:
                return False
            if role in leaf_roles:
                return True
            children = self.copy_children_owned(el)
            if children:
                ancestors.append((el, role))
                ancestor_set.add(el)
                try:
                    for ch in children:
                        if step(ch, depth + 1) is False:
                            return False
                finally:
                    for ch in children:
                        self.cf.CFRelease(ch)
                    ancestor_set.pop(el)
                    ancestors.pop()
            return True

        if root:
            step(root, 0)
        return {"visited": visited, "truncated": truncated, "reason": reason}

    def list_cg_windows(self, pid: int) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        arr_ptr = self.cg.CGWindowListCopyWindowInfo(_K_CG_WINDOW_LIST_OPTION_ALL, _K_CG_NULL_WINDOW_ID)
        if not arr_ptr:
            return out
        k_pid = self.key("kCGWindowOwnerPID")
        k_layer = self.key("kCGWindowLayer")
        k_name = self.key("kCGWindowName")
        k_bounds = self.key("kCGWindowBounds")
        k_num = self.key("kCGWindowNumber")
        k_onscreen = self.key("kCGWindowIsOnscreen")
        k_width = self.key("Width")
        k_height = self.key("Height")
        try:
            if int(self.cf.CFGetTypeID(arr_ptr)) != self._t_array:
                return out
            cnt = int(self.cf.CFArrayGetCount(arr_ptr))
            for i in range(cnt):
                d = self.cf.CFArrayGetValueAtIndex(arr_ptr, i)
                if not d or int(self.cf.CFGetTypeID(d)) != self._t_dict:
                    continue
                owner_pid = self.read_cf_number(self.cf.CFDictionaryGetValue(d, k_pid))
                if owner_pid is None or int(owner_pid) != pid:
                    continue
                layer = self.read_cf_number(self.cf.CFDictionaryGetValue(d, k_layer))
                if layer is None or int(layer) != 0:
                    continue
                name = self.read_cf_string(self.cf.CFDictionaryGetValue(d, k_name)).strip()
                if not name:
                    continue
                bounds = self.cf.CFDictionaryGetValue(d, k_bounds)
                if not bounds or int(self.cf.CFGetTypeID(bounds)) != self._t_dict:
                    continue
                w = self.read_cf_number(self.cf.CFDictionaryGetValue(bounds, k_width)) or 0.0
                h = self.read_cf_number(self.cf.CFDictionaryGetValue(bounds, k_height)) or 0.0
                if w < 100 or h < 45:
                    continue
                wid = self.read_cf_number(self.cf.CFDictionaryGetValue(d, k_num)) or 0.0
                onscreen = bool(self.read_cf_bool(self.cf.CFDictionaryGetValue(d, k_onscreen)))
                out.append({"id": int(wid), "title": name, "onScreen": onscreen})
            return out
        finally:
            self.cf.CFRelease(arr_ptr)

    def is_standard_window(self, win: int | None) -> bool:
        if not win:
            return False
        sr = self.get_str(win, "AXSubrole")
        return (not sr) or sr == "AXStandardWindow"

    def find_window_menu_items(self, root: int | None, bag: _CFBag) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        mb = self.get_el(root, "AXMenuBar", bag)
        if not mb:
            return results
        top_items = self.copy_children_owned(mb)
        try:
            for top_item in top_items:
                subs = self.copy_children_owned(top_item)
                try:
                    if not subs:
                        continue
                    menu_items = self.copy_children_owned(subs[0])
                    try:
                        for it in menu_items:
                            if self.get_str(it, "AXIdentifier") == "makeKeyAndOrderFront:":
                                title = self.get_str(it, "AXTitle").strip()
                                if title:
                                    retained = bag.retain(it)
                                    if retained:
                                        results.append(
                                            {
                                                "el": retained,
                                                "title": title,
                                                "mark": self.get_str(it, "AXMenuItemMarkChar"),
                                            }
                                        )
                    finally:
                        for it in menu_items:
                            self.cf.CFRelease(it)
                finally:
                    for sub in subs:
                        self.cf.CFRelease(sub)
        finally:
            for top_item in top_items:
                self.cf.CFRelease(top_item)
        return results

    def press_edit_paste_menu(self, root: int | None, bag: _CFBag) -> bool:
        mb = self.get_el(root, "AXMenuBar", bag)
        if not mb:
            return False
        top_items = self.copy_children_owned(mb)
        try:
            for top_item in top_items:
                subs = self.copy_children_owned(top_item)
                try:
                    if not subs:
                        continue
                    items = self.copy_children_owned(subs[0])
                    try:
                        for it in items:
                            ident = self.get_str(it, "AXIdentifier")
                            title = self.get_str(it, "AXTitle")
                            if ident == "paste:" or _RE_PASTE_TITLE.match(title):
                                return self.perform_action(it, "AXPress") == _K_AX_ERROR_SUCCESS
                    finally:
                        for it in items:
                            self.cf.CFRelease(it)
                finally:
                    for sub in subs:
                        self.cf.CFRelease(sub)
        finally:
            for top_item in top_items:
                self.cf.CFRelease(top_item)
        return False

    def find_ax_window_direct(self, root: int | None, want_title: str, bag: _CFBag) -> _WindowInfo | None:
        wins = self.copy_children_owned(root, "AXWindows")
        std_count = 0
        first_std: int | None = None
        main_std: int | None = None
        try:
            for cand in wins:
                if not self.is_standard_window(cand):
                    continue
                std_count += 1
                ct = self.get_str(cand, "AXTitle").strip()
                is_main = self.get_bool(cand, "AXMain") is True
                if first_std is None:
                    first_std = cand
                if main_std is None and is_main:
                    main_std = cand
                if want_title and ct == want_title:
                    retained = bag.retain(cand)
                    if retained:
                        return _WindowInfo(
                            win=retained,
                            title=want_title,
                            minimized=self.get_bool(cand, "AXMinimized") is True,
                            is_main=is_main,
                            win_count=std_count,
                            source="AXWindows",
                        )
            if not want_title and (main_std or first_std):
                chosen = main_std or first_std
                retained = bag.retain(chosen)
                if retained:
                    return _WindowInfo(
                        win=retained,
                        title=self.get_str(chosen, "AXTitle").strip(),
                        minimized=self.get_bool(chosen, "AXMinimized") is True,
                        is_main=self.get_bool(chosen, "AXMain") is True,
                        win_count=std_count,
                        source="AXWindows",
                    )
        finally:
            for cand in wins:
                self.cf.CFRelease(cand)

        for attr in ("AXMainWindow", "AXFocusedWindow"):
            ew = self.get_el(root, attr, bag)
            if not ew or not self.is_standard_window(ew):
                continue
            et = self.get_str(ew, "AXTitle").strip()
            if not want_title or et == want_title:
                return _WindowInfo(
                    win=ew,
                    title=et,
                    minimized=self.get_bool(ew, "AXMinimized") is True,
                    is_main=(attr == "AXMainWindow") or (self.get_bool(ew, "AXMain") is True),
                    win_count=std_count,
                    source=attr,
                )
        return None

    def unminimize_and_raise(self, win: int | None) -> None:
        if not win:
            return
        if self.get_bool(win, "AXMinimized") is True:
            self.set_bool_attr(win, "AXMinimized", False)
            time.sleep(0.3)
        self.set_bool_attr(win, "AXMain", True)
        self.perform_action(win, "AXRaise")

    def ensure_target_window(
        self,
        root: int,
        app_ptr: int,
        want_title: str,
        bag: _CFBag,
        *,
        allow_menu_switch: bool,
        make_key: bool,
    ) -> _WindowCtx:
        prev_app = bag.own_objc(self.retain_objc(self.get_front_app()))
        was_active = self.is_app_active(app_ptr)
        res = self.find_ax_window_direct(root, want_title, bag)
        did_menu_switch = False

        if res and make_key:
            if res.minimized:
                self.unminimize_and_raise(res.win)
                res.minimized = self.get_bool(res.win, "AXMinimized") is True
            elif res.win_count > 1 and not res.is_main:
                self.set_bool_attr(res.win, "AXMain", True)
                self.perform_action(res.win, "AXRaise")
                time.sleep(0.15)
                res.is_main = self.get_bool(res.win, "AXMain") is True

        if not res and allow_menu_switch and want_title:
            menu_items = self.find_window_menu_items(root, bag)
            match = next((it for it in menu_items if it["title"] == want_title), None)
            if match:
                self.perform_action(match["el"], "AXPress")
                did_menu_switch = True
                for _ in range(8):
                    time.sleep(0.15)
                    res = self.find_ax_window_direct(root, want_title, bag)
                    if res:
                        break
                if res and make_key:
                    self.unminimize_and_raise(res.win)

        if res and make_key and not res.is_main and want_title and allow_menu_switch and not did_menu_switch:
            for it in self.find_window_menu_items(root, bag):
                if it["title"] == want_title:
                    self.perform_action(it["el"], "AXPress")
                    time.sleep(0.2)
                    refreshed = self.find_ax_window_direct(root, want_title, bag)
                    if refreshed:
                        res = refreshed
                    break

        return _WindowCtx(info=res, prev_app=prev_app, was_active=was_active)

    def _find_paired_send_button(
        self, ta: int, bag: _CFBag, *, deadline: float | None = None
    ) -> int | None:
        ancestor: int | None = ta
        for _ in range(8):
            ancestor = self.get_el(ancestor, "AXParent", bag)
            if not ancestor:
                break
            found_btn: int | None = None
            ta_count = 0

            def visit(node: int, role: str, _depth: int, _anc: list[tuple[int, str]]) -> bool:
                nonlocal found_btn, ta_count
                if role == "AXTextArea":
                    ta_count += 1
                    if ta_count > 1:
                        return False
                elif role == "AXButton" and found_btn is None:
                    lbl = _norm_ws(self.get_str(node, "AXTitle") or self.get_str(node, "AXDescription"))
                    if _RE_SEND_BTN.match(lbl):
                        found_btn = bag.retain(node)
                return True

            self.walk_ax(ancestor, visit, max_depth=10, max_nodes=400, deadline=deadline)
            if found_btn is not None and ta_count <= 1:
                return found_btn
            if ta_count > 1:
                break
        return None

    def find_prompt_and_send(
        self, win: int, bag: _CFBag, *, deadline: float | None = None
    ) -> _PromptPair:
        candidates: list[dict[str, Any]] = []
        fallback_tas: list[tuple[int, int]] = []

        def visit(el: int, role: str, depth: int, _anc: list[tuple[int, str]]) -> bool:
            if role == "AXTextArea":
                desc = self.get_str(el, "AXDescription").strip()
                title = self.get_str(el, "AXTitle").strip()
                ph = self.get_str(el, "AXPlaceholderValue").strip()
                label = desc or title or ph
                score = 0
                if _RE_MESSAGE_INPUT_EXACT.match(desc):
                    score = 100
                elif _RE_MESSAGE_INPUT.search(label):
                    score = 80
                elif _RE_PROMPT_LABEL.search(label):
                    score = 50
                retained = bag.retain(el)
                if retained:
                    if score > 0:
                        candidates.append({"el": retained, "score": score, "depth": depth})
                    else:
                        fallback_tas.append((retained, depth))
            return True

        stats = self.walk_ax(win, visit, max_depth=80, max_nodes=25000, deadline=deadline)

        # Only probe unlabelled textareas (e.g. code editors/Output panels) when no labelled prompt matched.
        if not candidates:
            for ta_el, depth in fallback_tas:
                if deadline is not None and time.monotonic() >= deadline:
                    stats = {**stats, "truncated": True, "reason": "timeout"}
                    break
                btn = self._find_paired_send_button(ta_el, bag, deadline=deadline)
                if btn is not None:
                    candidates.append({"el": ta_el, "score": 25, "depth": depth, "send_btn": btn})

        if not candidates:
            return _PromptPair(ta=None, send_btn=None, walk=stats)

        candidates.sort(key=lambda c: (-c["score"], c["depth"]))
        chosen = candidates[0]
        send_btn = chosen.get("send_btn")
        if send_btn is None:
            send_btn = self._find_paired_send_button(chosen["el"], bag, deadline=deadline)
        return _PromptPair(ta=chosen["el"], send_btn=send_btn, walk=stats)

    def read_active_conversation(
        self, win: int, *, deadline: float | None = None
    ) -> tuple[str, dict[str, Any]]:
        cur_conv = ""

        def visit(el: int, role: str, _depth: int, _anc: list[tuple[int, str]]) -> bool:
            nonlocal cur_conv
            if role in ("AXButton", "AXPopUpButton"):
                blbl = _norm_ws(
                    self.get_str(el, "AXTitle")
                    or self.get_str(el, "AXDescription")
                    or self.get_str(el, "AXValue")
                )
                if _RE_CONVERSATION.match(blbl):
                    cur_conv = _RE_CONVERSATION.sub("", blbl).strip()
                    return False
            return True

        stats = self.walk_ax(win, visit, max_depth=80, max_nodes=25000, deadline=deadline)
        return cur_conv, stats


_INSTANCE: _MacAX | None = None
_INSTANCE_FAILED = False
_INSTANCE_LOCK = threading.Lock()


def _get_ax() -> _MacAX | None:
    global _INSTANCE, _INSTANCE_FAILED
    if sys.platform != "darwin":
        return None
    if _INSTANCE is not None:
        return _INSTANCE
    if _INSTANCE_FAILED:
        return None
    with _INSTANCE_LOCK:
        if _INSTANCE is not None:
            return _INSTANCE
        if _INSTANCE_FAILED:
            return None
        try:
            _INSTANCE = _MacAX()
        except Exception:
            _INSTANCE_FAILED = True
            return None
        return _INSTANCE


def is_available() -> bool:
    return _get_ax() is not None


def _is_walk_timeout(walk: Any) -> bool:
    return isinstance(walk, dict) and walk.get("reason") == "timeout"


def list_windows(app_name: str, timeout_sec: float = 6.0) -> dict[str, Any]:
    """List IDE windows and report timeout/unavailability explicitly."""
    ax = _get_ax()
    if ax is None:
        return {"ok": False, "error": "UNAVAILABLE"}
    deadline = time.monotonic() + timeout_sec
    with _AutoReleasePool(ax.objc), ax.new_bag() as bag:
        app_ptr = ax.find_running_app(app_name)
        if not app_ptr:
            return {"ok": True, "windows": []}
        pid = ax.get_app_pid(app_ptr)
        active = ax.is_app_active(app_ptr)
        root = ax.create_app_element(pid, bag)
        if not root:
            return {"ok": True, "windows": []}

        by_title: dict[str, dict[str, Any]] = {}
        order: list[str] = []

        def add(title: str, minimized: bool, is_front: bool) -> None:
            t = str(title or "").strip()
            if not t:
                return
            entry = by_title.get(t)
            if entry is None:
                by_title[t] = {"title": t, "minimized": bool(minimized), "is_front": bool(is_front)}
                order.append(t)
            else:
                if minimized:
                    entry["minimized"] = True
                if is_front:
                    entry["is_front"] = True

        timed_out = False

        # 1. AXWindows
        wins = ax.copy_children_owned(root, "AXWindows")
        try:
            for w in wins:
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                if not ax.is_standard_window(w):
                    continue
                wt = ax.get_str(w, "AXTitle")
                is_min = ax.get_bool(w, "AXMinimized") is True
                is_main = ax.get_bool(w, "AXMain") is True
                add(wt, is_min, active and is_main)
        finally:
            for w in wins:
                ax.cf.CFRelease(w)

        # 2. AXMainWindow / AXFocusedWindow
        for attr in ("AXMainWindow", "AXFocusedWindow"):
            if time.monotonic() >= deadline:
                timed_out = True
                break
            win = ax.get_el(root, attr, bag)
            if win and ax.is_standard_window(win):
                add(ax.get_str(win, "AXTitle"), ax.get_bool(win, "AXMinimized") is True, active)

        # 3. Window menu bar items
        if time.monotonic() >= deadline:
            timed_out = True
        else:
            for mi in ax.find_window_menu_items(root, bag):
                mark = mi["mark"]
                is_min = mark in ("♦", "◆", "◊")
                is_check = mark in ("✓", "•")
                add(mi["title"], is_min, active and is_check)

        # 4. CGWindowList fallback
        if time.monotonic() >= deadline:
            timed_out = True
        else:
            for cw in ax.list_cg_windows(pid):
                add(cw["title"], False, False)

        if timed_out:
            return {"ok": False, "error": "TIMEOUT"}
        return {"ok": True, "windows": [by_title[t] for t in order]}


def focus_window(
    app_name: str, want_title: str, restore_focus: bool = True
) -> dict[str, Any]:
    ax = _get_ax()
    if ax is None:
        return {"ok": False, "error": "UNAVAILABLE"}
    with _AutoReleasePool(ax.objc), ax.new_bag() as bag:
        app_ptr = ax.find_running_app(app_name)
        if not app_ptr:
            return {"ok": False, "error": "not_running"}
        pid = ax.get_app_pid(app_ptr)
        root = ax.create_app_element(pid, bag)
        if not root:
            return {"ok": False, "error": "not_running"}

        ctx = ax.ensure_target_window(
            root, app_ptr, want_title, bag, allow_menu_switch=True, make_key=True
        )
        if not ctx.info:
            return {"ok": False, "error": "no_window"}
        win_title = ctx.info.title or want_title
        if restore_focus and not ctx.was_active:
            ax.restore_front_app(ctx.prev_app, pid)
        elif not restore_focus:
            ax.set_bool_attr(ctx.info.win, "AXMain", True)
            ax.perform_action(ctx.info.win, "AXRaise")
            ax.activate_app(app_ptr)
        return {"ok": True, "title": win_title}


def paste_submit(
    app_name: str,
    want_title: str,
    shortcut: str,
    do_paste: bool,
    do_submit: bool,
    submit_flags: int,
    verify_change: bool,
    timeout_sec: float = 14.0,
) -> dict[str, Any]:
    ax = _get_ax()
    if ax is None:
        return {"ok": False, "error": "UNAVAILABLE"}
    deadline = time.monotonic() + timeout_sec
    with _AutoReleasePool(ax.objc), ax.new_bag() as bag:
        app_ptr = ax.find_running_app(app_name)
        if not app_ptr:
            return {"ok": False, "error": "NOT_RUNNING"}
        pid = ax.get_app_pid(app_ptr)
        root = ax.create_app_element(pid, bag)
        if not root:
            return {"ok": False, "error": "NOT_RUNNING"}

        manual_tried = False
        ax_manual_err = 0

        def try_enable_manual() -> bool:
            nonlocal manual_tried, ax_manual_err
            if manual_tried:
                return False
            manual_tried = True
            _ok, ax_manual_err = ax.enable_manual_accessibility(root)
            return True

        ctx = ax.ensure_target_window(
            root, app_ptr, want_title, bag, allow_menu_switch=True, make_key=False
        )
        if not ctx.info:
            if try_enable_manual():
                ctx = ax.ensure_target_window(
                    root, app_ptr, want_title, bag, allow_menu_switch=True, make_key=False
                )
        if not ctx.info:
            return {"ok": False, "error": "WINDOW_NOT_FOUND", "ax_manual_err": ax_manual_err}

        win = ctx.info.win
        win_title = ctx.info.title or want_title

        def ensure_key() -> None:
            nonlocal win
            ctx2 = ax.ensure_target_window(
                root, app_ptr, win_title, bag, allow_menu_switch=True, make_key=True
            )
            if ctx2.info:
                win = ctx2.info.win
                ctx.info = ctx2.info
            time.sleep(0.12)

        def finish(payload: dict[str, Any]) -> dict[str, Any]:
            payload["ax_manual_err"] = ax_manual_err
            if not ctx.was_active:
                time.sleep(0.08)
                ax.restore_front_app(ctx.prev_app, pid)
            return payload

        if ctx.info.win_count > 1 and not ctx.info.is_main:
            ensure_key()

        pair = ax.find_prompt_and_send(win, bag, deadline=deadline)
        if not pair.ta and _is_walk_timeout(pair.walk):
            return finish({"ok": False, "error": "TIMEOUT", "walk": pair.walk})

        if not pair.ta and try_enable_manual():
            pair = ax.find_prompt_and_send(win, bag, deadline=deadline)
            if not pair.ta and _is_walk_timeout(pair.walk):
                return finish({"ok": False, "error": "TIMEOUT", "walk": pair.walk})

        if not pair.ta and shortcut in ("cmd+l", "cmd+shift+l"):
            ensure_key()
            l_flags = (
                (_K_CG_EVENT_FLAG_COMMAND | _K_CG_EVENT_FLAG_SHIFT)
                if shortcut == "cmd+shift+l"
                else _K_CG_EVENT_FLAG_COMMAND
            )
            ax.send_key_to_pid(pid, 37, l_flags)
            time.sleep(0.35)
            pair = ax.find_prompt_and_send(win, bag, deadline=deadline)

        if not pair.ta:
            err_code = "TIMEOUT" if _is_walk_timeout(pair.walk) else "PROMPT_NOT_FOUND"
            return finish({"ok": False, "error": err_code, "walk": pair.walk})

        def focus_textarea() -> bool:
            if not pair.ta:
                return False
            ax.set_bool_attr(pair.ta, "AXFocused", True)
            time.sleep(0.12)
            cur = ax.get_el(root, "AXFocusedUIElement", bag)
            if ax.is_same_element(cur, pair.ta):
                return True
            ax.perform_action(pair.ta, "AXPress")
            time.sleep(0.1)
            ax.set_bool_attr(pair.ta, "AXFocused", True)
            time.sleep(0.1)
            cur = ax.get_el(root, "AXFocusedUIElement", bag)
            return ax.is_same_element(cur, pair.ta)

        if do_paste:
            before_val = ax.get_str(pair.ta, "AXValue")
            was_send_ready = bool(pair.send_btn and ax.get_bool(pair.send_btn, "AXEnabled") is True)
            focused = focus_textarea()

            if not focused:
                ensure_key()
                pair = ax.find_prompt_and_send(win, bag, deadline=deadline)
                if not pair.ta:
                    err_code = "TIMEOUT" if _is_walk_timeout(pair.walk) else "PROMPT_NOT_FOUND"
                    return finish({"ok": False, "error": err_code, "walk": pair.walk})
                focused = focus_textarea()
            if not focused:
                return finish({"ok": False, "error": "PROMPT_FOCUS_FAILED", "walk": pair.walk})

            if not ax.send_key_to_pid(pid, 9, _K_CG_EVENT_FLAG_COMMAND):
                return finish({"ok": False, "error": "KEY_EVENT_FAILED", "walk": pair.walk})
            time.sleep(0.35)

            if verify_change:
                after_val = ax.get_str(pair.ta, "AXValue")
                send_ready_now = bool(
                    pair.send_btn and ax.get_bool(pair.send_btn, "AXEnabled") is True
                )
                changed = (after_val != before_val) or (not was_send_ready and send_ready_now)
                if not changed:
                    ensure_key()
                    pair = ax.find_prompt_and_send(win, bag, deadline=deadline)
                    if not pair.ta:
                        err_code = "TIMEOUT" if _is_walk_timeout(pair.walk) else "PROMPT_NOT_FOUND"
                        return finish({"ok": False, "error": err_code, "walk": pair.walk})
                    if not focus_textarea():
                        return finish({"ok": False, "error": "PROMPT_FOCUS_FAILED", "walk": pair.walk})
                    before_val2 = ax.get_str(pair.ta, "AXValue")
                    was_send_ready2 = bool(
                        pair.send_btn and ax.get_bool(pair.send_btn, "AXEnabled") is True
                    )
                    if not ax.press_edit_paste_menu(root, bag):
                        if not ax.send_key_to_pid(pid, 9, _K_CG_EVENT_FLAG_COMMAND):
                            return finish({"ok": False, "error": "KEY_EVENT_FAILED", "walk": pair.walk})
                    time.sleep(0.35)
                    after_val2 = ax.get_str(pair.ta, "AXValue")
                    send_ready_now2 = bool(
                        pair.send_btn and ax.get_bool(pair.send_btn, "AXEnabled") is True
                    )
                    if after_val2 == before_val2 and not (not was_send_ready2 and send_ready_now2):
                        return finish({"ok": False, "error": "PASTE_NOT_VERIFIED", "walk": pair.walk})

        submitted_by = "none"
        if do_submit:
            btn_ready = False
            for t in range(4):
                # Reuse the already-located textarea/send button on the first attempt.
                if t > 0 or pair.send_btn is None:
                    pair = ax.find_prompt_and_send(win, bag, deadline=deadline)
                if pair.send_btn and ax.get_bool(pair.send_btn, "AXEnabled") is True:
                    if ax.perform_action(pair.send_btn, "AXPress") == _K_AX_ERROR_SUCCESS:
                        submitted_by = "ax_send"
                        btn_ready = True
                        break
                time.sleep(0.12)
            if not btn_ready:
                if ctx.info.win_count > 1 and not ctx.info.is_main:
                    ensure_key()
                    pair = ax.find_prompt_and_send(win, bag, deadline=deadline)
                if not pair.ta or not focus_textarea():
                    return finish({"ok": False, "error": "SUBMIT_FOCUS_FAILED", "walk": pair.walk})
                if not ax.send_key_to_pid(pid, 36, submit_flags):
                    return finish({"ok": False, "error": "KEY_EVENT_FAILED", "walk": pair.walk})
                submitted_by = "pid_key"

        return finish({"ok": True, "title": win_title, "submitted": submitted_by, "walk": pair.walk})


def send_escape(app_name: str, want_title: str) -> dict[str, Any]:
    ax = _get_ax()
    if ax is None:
        return {"ok": False, "error": "UNAVAILABLE"}
    with _AutoReleasePool(ax.objc), ax.new_bag() as bag:
        app_ptr = ax.find_running_app(app_name)
        if not app_ptr:
            return {"ok": False, "error": "NOT_RUNNING"}
        pid = ax.get_app_pid(app_ptr)
        root = ax.create_app_element(pid, bag)
        if not root:
            return {"ok": False, "error": "NOT_RUNNING"}
        ctx = ax.ensure_target_window(
            root, app_ptr, want_title, bag, allow_menu_switch=True, make_key=False
        )
        if not ctx.info:
            return {"ok": False, "error": "WINDOW_NOT_FOUND"}
        if ctx.info.win_count > 1 and not ctx.info.is_main:
            ax.ensure_target_window(
                root, app_ptr, ctx.info.title or want_title, bag, allow_menu_switch=True, make_key=True
            )
            time.sleep(0.1)
        sent = ax.send_key_to_pid(pid, 53, 0)
        if not ctx.was_active:
            time.sleep(0.05)
            ax.restore_front_app(ctx.prev_app, pid)
        if not sent:
            return {"ok": False, "error": "KEY_EVENT_FAILED"}
        return {"ok": True, "title": ctx.info.title or want_title}


def read_chat_state(app_name: str, want_title: str, timeout_sec: float = 8.0) -> dict[str, Any]:
    ax = _get_ax()
    if ax is None:
        return {"ok": False, "reason": "unavailable"}
    deadline = time.monotonic() + timeout_sec
    with _AutoReleasePool(ax.objc), ax.new_bag() as bag:
        app_ptr = ax.find_running_app(app_name)
        if not app_ptr:
            return {"ok": False, "reason": "not_running"}
        pid = ax.get_app_pid(app_ptr)
        root = ax.create_app_element(pid, bag)
        if not root:
            return {"ok": False, "reason": "not_running"}

        ax_manual_err = 0
        info = ax.find_ax_window_direct(root, want_title, bag)
        if not info:
            _ok, ax_manual_err = ax.enable_manual_accessibility(root)
            info = ax.find_ax_window_direct(root, want_title, bag)
        if not info:
            return {
                "ok": False,
                "window_title": want_title,
                "reason": "unavailable",
                "ax_manual_err": ax_manual_err,
            }

        state: dict[str, Any] = {
            "ok": True,
            "window_title": info.title or ax.get_str(info.win, "AXTitle"),
            "minimized": info.minimized,
            "conversation": "",
            "model": "",
            "permission_mode": "",
            "status_pulse": "",
            "has_accept_all": False,
            "is_running": False,
            "has_review": False,
            "has_undo": False,
            "has_fork": False,
            "ax_manual_err": ax_manual_err,
        }
        roles = ("AXButton", "AXPopUpButton", "AXMenuButton", "AXToggleButton")

        def visit(el: int, role: str, _depth: int, _anc: list[tuple[int, str]]) -> bool:
            if role in roles:
                lbl = _norm_ws(
                    ax.get_str(el, "AXTitle")
                    or ax.get_str(el, "AXDescription")
                    or ax.get_str(el, "AXValue")
                )
                if lbl:
                    if _RE_CONVERSATION.match(lbl):
                        state["conversation"] = _RE_CONVERSATION.sub("", lbl)
                    elif _RE_MODEL.match(lbl):
                        state["model"] = _RE_MODEL.sub("", lbl)
                    elif _RE_PERMISSION.match(lbl):
                        state["permission_mode"] = _RE_PERMISSION.sub("", lbl)
                    elif _RE_PULSE.match(lbl):
                        state["status_pulse"] = lbl
                    elif _RE_ACCEPT_ALL.match(lbl):
                        state["has_accept_all"] = True
                    elif _RE_STOP_GEN.match(lbl):
                        state["is_running"] = True
                    elif _RE_REVIEW.match(lbl):
                        state["has_review"] = True
                    elif _RE_UNDO.match(lbl):
                        state["has_undo"] = True
                    elif _RE_FORK.match(lbl):
                        state["has_fork"] = True
            return True

        stats = ax.walk_ax(info.win, visit, max_depth=80, max_nodes=20000, deadline=deadline)
        state["walk"] = stats
        if _is_walk_timeout(stats):
            return {"ok": False, "window_title": state["window_title"], "reason": "timeout", "walk": stats}
        return state


def switch_to_conversation(
    app_name: str,
    want_title: str,
    want_conv: str,
    proj_name: str,
    do_paste_filter: bool,
    timeout_sec: float = 16.0,
) -> dict[str, Any]:
    ax = _get_ax()
    if ax is None:
        return {"ok": False, "error": "UNAVAILABLE"}
    deadline = time.monotonic() + timeout_sec
    want_low = want_conv.lower()
    proj_low = (proj_name or "").strip().lower()

    with _AutoReleasePool(ax.objc), ax.new_bag() as bag:
        app_ptr = ax.find_running_app(app_name)
        if not app_ptr:
            return {"ok": False, "error": "NOT_RUNNING"}
        pid = ax.get_app_pid(app_ptr)
        root = ax.create_app_element(pid, bag)
        if not root:
            return {"ok": False, "error": "NOT_RUNNING"}

        manual_tried = False
        ax_manual_err = 0

        def try_enable_manual() -> bool:
            nonlocal manual_tried, ax_manual_err
            if manual_tried:
                return False
            manual_tried = True
            _ok, ax_manual_err = ax.enable_manual_accessibility(root)
            return True

        ctx = ax.ensure_target_window(
            root, app_ptr, want_title, bag, allow_menu_switch=True, make_key=False
        )
        if not ctx.info and try_enable_manual():
            ctx = ax.ensure_target_window(
                root, app_ptr, want_title, bag, allow_menu_switch=True, make_key=False
            )
        if not ctx.info:
            return {"ok": False, "error": "NO_WINDOWS", "ax_manual_err": ax_manual_err}
        win = ctx.info.win

        def finish(obj: dict[str, Any]) -> dict[str, Any]:
            obj["ax_manual_err"] = ax_manual_err
            if not ctx.was_active:
                ax.restore_front_app(ctx.prev_app, pid)
            return obj

        def find_controls() -> dict[str, Any]:
            out: dict[str, Any] = {
                "cur_conv": "",
                "links": [],
                "search_btn": None,
                "combo": None,
                "walk": None,
            }

            def visit(el: int, role: str, _depth: int, _anc: list[tuple[int, str]]) -> bool:
                if role in ("AXButton", "AXPopUpButton"):
                    blbl = _norm_ws(
                        ax.get_str(el, "AXTitle")
                        or ax.get_str(el, "AXDescription")
                        or ax.get_str(el, "AXValue")
                    )
                    if not out["cur_conv"] and _RE_CONVERSATION.match(blbl):
                        out["cur_conv"] = _RE_CONVERSATION.sub("", blbl).strip()
                    elif out["search_btn"] is None and _RE_SEARCH_CONVS.match(blbl):
                        out["search_btn"] = bag.retain(el)
                elif role == "AXLink":
                    llbl = _norm_ws(
                        ax.get_str(el, "AXTitle")
                        or ax.get_str(el, "AXDescription")
                        or ax.get_str(el, "AXValue")
                    )
                    if llbl:
                        retained = bag.retain(el)
                        if retained:
                            out["links"].append({"el": retained, "label": llbl})
                elif out["combo"] is None and role in ("AXComboBox", "AXTextField"):
                    ph = ax.get_str(el, "AXPlaceholderValue")
                    if ph and _RE_SEARCH_CONV_PH.search(ph):
                        out["combo"] = bag.retain(el)
                return True

            out["walk"] = ax.walk_ax(win, visit, max_depth=80, max_nodes=25000, deadline=deadline)
            return out

        def collect_static_texts(root_el: int, max_nodes: int = 32) -> list[str]:
            texts: list[str] = []
            seen = 0
            stack: list[tuple[int, bool]] = [(root_el, False)]
            while stack and seen < max_nodes:
                el, owned = stack.pop()
                try:
                    seen += 1
                    role = ax.get_str(el, "AXRole")
                    if role == "AXStaticText":
                        v = _norm_ws(
                            ax.get_str(el, "AXValue")
                            or ax.get_str(el, "AXTitle")
                            or ax.get_str(el, "AXDescription")
                        )
                        if v:
                            texts.append(v.lower())
                        continue
                    kids = ax.copy_children_owned(el)
                    for i in range(len(kids) - 1, -1, -1):
                        stack.append((kids[i], True))
                finally:
                    if owned:
                        ax.cf.CFRelease(el)
            while stack:
                el, owned = stack.pop()
                if owned:
                    ax.cf.CFRelease(el)
            return texts

        def find_matching_menu_item() -> dict[str, Any] | None:
            best: dict[str, Any] | None = None
            best_score = 0

            def visit(el: int, role: str, _depth: int, _anc: list[tuple[int, str]]) -> bool:
                nonlocal best, best_score
                if role != "AXMenuItem":
                    return True
                lbl = _norm_ws(
                    ax.get_str(el, "AXTitle")
                    or ax.get_str(el, "AXDescription")
                    or ax.get_str(el, "AXValue")
                )
                lbl_low = lbl.lower()
                texts = collect_static_texts(el, 32)

                exact_text = want_low in texts
                proj_exact = bool(proj_low and proj_low in texts)
                prefix_match = (lbl_low == want_low) or lbl_low.startswith(want_low + " ")
                if not exact_text and not prefix_match:
                    return True

                proj_match = False
                if proj_low:
                    proj_match = (
                        proj_exact
                        or (f" {proj_low} " in lbl_low)
                        or (len(lbl_low) > len(proj_low) and lbl_low.endswith(" " + proj_low))
                    )

                score = 0
                if exact_text and proj_match:
                    score = 4
                elif exact_text and not proj_low:
                    score = 3
                elif prefix_match and proj_match:
                    score = 2
                elif prefix_match and not proj_low:
                    score = 1
                elif exact_text:
                    score = 1

                if score > best_score and ax.has_action(el, "AXPress"):
                    retained = bag.retain(el)
                    if retained:
                        best_score = score
                        best = {"el": retained, "label": lbl, "score": score}
                return True

            ax.walk_ax(win, visit, max_depth=80, max_nodes=25000, deadline=deadline)
            return best

        controls = find_controls()
        if not controls["cur_conv"] and not controls["search_btn"] and not controls["links"]:
            if _is_walk_timeout(controls["walk"]):
                return finish({"ok": False, "error": "TIMEOUT", "walk": controls["walk"]})
            if try_enable_manual():
                controls = find_controls()

        if not controls["cur_conv"] and not controls["search_btn"] and not controls["links"]:
            ax.send_key_to_pid(pid, 37, _K_CG_EVENT_FLAG_COMMAND)
            for _ in range(4):
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.25)
                controls = find_controls()
                if controls["cur_conv"] or controls["search_btn"] or controls["links"]:
                    break
            if not controls["cur_conv"] and not controls["search_btn"] and not controls["links"]:
                if ctx.info.win_count > 1 and not ctx.info.is_main:
                    ax.set_bool_attr(win, "AXMain", True)
                    ax.perform_action(win, "AXRaise")
                    time.sleep(0.15)
                ax.send_key_to_pid(pid, 37, _K_CG_EVENT_FLAG_COMMAND)
                for _ in range(4):
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.25)
                    controls = find_controls()
                    if controls["cur_conv"] or controls["search_btn"] or controls["links"]:
                        break

        if controls["cur_conv"] and controls["cur_conv"].lower() == want_low:
            return finish(
                {"ok": True, "status": "already_active", "title": controls["cur_conv"], "walk": controls["walk"]}
            )

        def verify_switch(method: str) -> dict[str, Any]:
            active_after = ""
            last_walk: dict[str, Any] | None = None
            for _ in range(8):
                if time.monotonic() >= deadline:
                    return finish({"ok": False, "error": "TIMEOUT", "current": active_after, "walk": last_walk or controls["walk"]})
                time.sleep(0.2)
                active_after, last_walk = ax.read_active_conversation(win, deadline=deadline)
                if active_after and active_after.lower() == want_low:
                    time.sleep(0.15)
                    return finish(
                        {"ok": True, "status": method, "title": active_after, "walk": controls["walk"]}
                    )
                if _is_walk_timeout(last_walk):
                    return finish({"ok": False, "error": "TIMEOUT", "current": active_after, "walk": last_walk})
            return finish(
                {
                    "ok": False,
                    "error": "SWITCH_NOT_VERIFIED",
                    "current": active_after,
                    "walk": controls["walk"],
                }
            )

        link_match = next(
            (lnk for lnk in controls["links"] if lnk["label"].lower() == want_low), None
        )
        if link_match and ax.perform_action(link_match["el"], "AXPress") == _K_AX_ERROR_SUCCESS:
            return verify_switch("switched_link")

        if controls["search_btn"] is None:
            err_code = "TIMEOUT" if _is_walk_timeout(controls["walk"]) else "CONV_NOT_FOUND"
            return finish(
                {"ok": False, "error": err_code, "current": controls["cur_conv"], "walk": controls["walk"]}
            )
        if ax.perform_action(controls["search_btn"], "AXPress") != _K_AX_ERROR_SUCCESS:
            return finish(
                {
                    "ok": False,
                    "error": "SEARCH_OPEN_FAILED",
                    "current": controls["cur_conv"],
                    "walk": controls["walk"],
                }
            )
        time.sleep(0.45)

        item_match = find_matching_menu_item()
        if not item_match and do_paste_filter:
            after_open = find_controls()
            if after_open["combo"] is not None:
                ax.set_bool_attr(after_open["combo"], "AXFocused", True)
                time.sleep(0.1)
                ax.send_key_to_pid(pid, 9, _K_CG_EVENT_FLAG_COMMAND)
                time.sleep(0.45)
                item_match = find_matching_menu_item()

        if not item_match:
            ax.send_key_to_pid(pid, 53, 0)
            time.sleep(0.1)
            return finish(
                {
                    "ok": False,
                    "error": "CONV_NOT_FOUND",
                    "current": controls["cur_conv"],
                    "walk": controls["walk"],
                }
            )
        if ax.perform_action(item_match["el"], "AXPress") != _K_AX_ERROR_SUCCESS:
            ax.send_key_to_pid(pid, 53, 0)
            time.sleep(0.1)
            return finish({"ok": False, "error": "PRESS_FAILED", "walk": controls["walk"]})
        return verify_switch("switched_search")


def press_ide_button(
    app_name: str,
    pattern_str: str,
    want_title: str,
    pick_last: bool = False,
    timeout_sec: float = 10.0,
) -> dict[str, Any]:
    ax = _get_ax()
    if ax is None:
        return {"ok": False, "error": "UNAVAILABLE"}
    pattern = re.compile(pattern_str, re.IGNORECASE)
    deadline = time.monotonic() + timeout_sec
    with _AutoReleasePool(ax.objc), ax.new_bag() as bag:
        app_ptr = ax.find_running_app(app_name)
        if not app_ptr:
            return {"ok": False, "error": "NOT_RUNNING"}
        pid = ax.get_app_pid(app_ptr)
        root = ax.create_app_element(pid, bag)
        if not root:
            return {"ok": False, "error": "NOT_RUNNING"}

        manual_tried = False
        ax_manual_err = 0

        def try_enable_manual() -> bool:
            nonlocal manual_tried, ax_manual_err
            if manual_tried:
                return False
            manual_tried = True
            _ok, ax_manual_err = ax.enable_manual_accessibility(root)
            return True

        ctx = ax.ensure_target_window(
            root, app_ptr, want_title, bag, allow_menu_switch=True, make_key=False
        )
        if not ctx.info and try_enable_manual():
            ctx = ax.ensure_target_window(
                root, app_ptr, want_title, bag, allow_menu_switch=True, make_key=False
            )
        if not ctx.info:
            return {"ok": False, "error": "NO_WINDOWS", "ax_manual_err": ax_manual_err}

        roles = ("AXButton", "AXPopUpButton", "AXMenuButton", "AXToggleButton")

        def scan() -> tuple[list[dict[str, Any]], dict[str, Any]]:
            matches: list[dict[str, Any]] = []

            def visit(el: int, role: str, _depth: int, _anc: list[tuple[int, str]]) -> bool:
                if role in roles:
                    lbl = _norm_ws(
                        ax.get_str(el, "AXTitle")
                        or ax.get_str(el, "AXDescription")
                        or ax.get_str(el, "AXValue")
                    )
                    if lbl and pattern.search(lbl):
                        retained = bag.retain(el)
                        if retained:
                            matches.append({"el": retained, "role": role, "label": lbl})
                return True

            stats = ax.walk_ax(ctx.info.win, visit, max_depth=80, max_nodes=25000, deadline=deadline)
            return matches, stats

        matches, stats = scan()
        if not matches and not _is_walk_timeout(stats) and try_enable_manual():
            matches, stats = scan()

        if not matches:
            if not ctx.was_active:
                ax.restore_front_app(ctx.prev_app, pid)
            err_code = "TIMEOUT" if _is_walk_timeout(stats) else "NOT_FOUND"
            return {"ok": False, "error": err_code, "ax_manual_err": ax_manual_err, "walk": stats}

        cand = matches[-1] if pick_last else matches[0]
        ok = False
        via = ""
        if ax.perform_action(cand["el"], "AXPress") == _K_AX_ERROR_SUCCESS:
            ok = True
            via = "AXPress"
        else:
            par = ax.get_el(cand["el"], "AXParent", bag)
            if par and ax.perform_action(par, "AXPress") == _K_AX_ERROR_SUCCESS:
                ok = True
                via = "AXPress_parent"
        if not ctx.was_active:
            ax.restore_front_app(ctx.prev_app, pid)
        if ok:
            return {
                "ok": True,
                "via": via,
                "label": cand["label"],
                "ax_manual_err": ax_manual_err,
                "walk": stats,
            }
        return {"ok": False, "error": "PRESS_FAILED", "ax_manual_err": ax_manual_err, "walk": stats}


def press_changes_button(
    app_name: str,
    pattern_str: str,
    want_title: str,
    timeout_sec: float = 10.0,
) -> dict[str, Any]:
    ax = _get_ax()
    if ax is None:
        return {"ok": False, "error": "UNAVAILABLE"}
    pattern = re.compile(pattern_str, re.IGNORECASE)
    deadline = time.monotonic() + timeout_sec
    with _AutoReleasePool(ax.objc), ax.new_bag() as bag:
        app_ptr = ax.find_running_app(app_name)
        if not app_ptr:
            return {"ok": False, "error": "NOT_RUNNING"}
        pid = ax.get_app_pid(app_ptr)
        root = ax.create_app_element(pid, bag)
        if not root:
            return {"ok": False, "error": "NOT_RUNNING"}

        manual_tried = False
        ax_manual_err = 0

        def try_enable_manual() -> bool:
            nonlocal manual_tried, ax_manual_err
            if manual_tried:
                return False
            manual_tried = True
            _ok, ax_manual_err = ax.enable_manual_accessibility(root)
            return True

        ctx = ax.ensure_target_window(
            root, app_ptr, want_title, bag, allow_menu_switch=True, make_key=False
        )
        if not ctx.info and try_enable_manual():
            ctx = ax.ensure_target_window(
                root, app_ptr, want_title, bag, allow_menu_switch=True, make_key=False
            )
        if not ctx.info:
            return {"ok": False, "error": "NO_WINDOWS", "ax_manual_err": ax_manual_err}

        def is_interactive(el: int, role: str) -> bool:
            if role in ("AXButton", "AXLink", "AXMenuItem"):
                return True
            if role == "AXGroup" and ax.has_action(el, "AXPress"):
                return True
            return False

        def scan() -> tuple[list[dict[str, Any]], dict[str, Any]]:
            matches: list[dict[str, Any]] = []

            def visit(el: int, role: str, _depth: int, _anc: list[tuple[int, str]]) -> bool:
                if not is_interactive(el, role):
                    return True
                title = ax.get_str(el, "AXTitle").strip()
                desc = ax.get_str(el, "AXDescription").strip()
                if (title and pattern.search(title)) or (desc and pattern.search(desc)):
                    retained = bag.retain(el)
                    if retained:
                        matches.append({"el": retained, "role": role, "label": title or desc})
                return True

            stats = ax.walk_ax(ctx.info.win, visit, max_depth=80, max_nodes=25000, deadline=deadline)
            return matches, stats

        matches, stats = scan()
        if not matches and not _is_walk_timeout(stats) and try_enable_manual():
            matches, stats = scan()

        if not matches:
            if not ctx.was_active:
                ax.restore_front_app(ctx.prev_app, pid)
            err_code = "TIMEOUT" if _is_walk_timeout(stats) else "NOT_FOUND"
            return {"ok": False, "error": err_code, "ax_manual_err": ax_manual_err, "walk": stats}

        rank = {"AXButton": 0, "AXLink": 1, "AXMenuItem": 2}
        matches.sort(key=lambda m: rank.get(m["role"], 3))

        for m in matches:
            cand = m["el"]
            if ax.perform_action(cand, "AXPress") == _K_AX_ERROR_SUCCESS:
                if not ctx.was_active:
                    ax.restore_front_app(ctx.prev_app, pid)
                return {
                    "ok": True,
                    "via": "AXPress",
                    "role": m["role"],
                    "label": m["label"],
                    "ax_manual_err": ax_manual_err,
                    "walk": stats,
                }
            par = ax.get_el(cand, "AXParent", bag)
            if par:
                prole = ax.get_str(par, "AXRole")
                if is_interactive(par, prole) and ax.perform_action(par, "AXPress") == _K_AX_ERROR_SUCCESS:
                    if not ctx.was_active:
                        ax.restore_front_app(ctx.prev_app, pid)
                    return {
                        "ok": True,
                        "via": "AXPress_parent",
                        "role": prole,
                        "label": m["label"],
                        "ax_manual_err": ax_manual_err,
                        "walk": stats,
                    }

        if not ctx.was_active:
            ax.restore_front_app(ctx.prev_app, pid)
        return {
            "ok": False,
            "error": "PRESS_FAILED",
            "matched": len(matches),
            "ax_manual_err": ax_manual_err,
            "walk": stats,
        }


def popup_interact(
    app_name: str,
    pattern_str: str,
    select_target: str,
    want_title: str,
    timeout_sec: float = 12.0,
) -> dict[str, Any]:
    ax = _get_ax()
    if ax is None:
        return {"ok": False, "error": "UNAVAILABLE"}
    popup_pat = re.compile(pattern_str, re.IGNORECASE)
    deadline = time.monotonic() + timeout_sec
    with _AutoReleasePool(ax.objc), ax.new_bag() as bag:
        app_ptr = ax.find_running_app(app_name)
        if not app_ptr:
            return {"ok": False, "error": "NOT_RUNNING"}
        pid = ax.get_app_pid(app_ptr)
        root = ax.create_app_element(pid, bag)
        if not root:
            return {"ok": False, "error": "NOT_RUNNING"}

        manual_tried = False
        ax_manual_err = 0

        def try_enable_manual() -> bool:
            nonlocal manual_tried, ax_manual_err
            if manual_tried:
                return False
            manual_tried = True
            _ok, ax_manual_err = ax.enable_manual_accessibility(root)
            return True

        ctx = ax.ensure_target_window(
            root, app_ptr, want_title, bag, allow_menu_switch=True, make_key=False
        )
        if not ctx.info and try_enable_manual():
            ctx = ax.ensure_target_window(
                root, app_ptr, want_title, bag, allow_menu_switch=True, make_key=False
            )
        if not ctx.info:
            return {"ok": False, "error": "NO_WINDOWS", "ax_manual_err": ax_manual_err}
        target_win = ctx.info.win
        win_title = ctx.info.title or want_title

        def scan() -> dict[str, Any]:
            items: list[dict[str, Any]] = []
            menus: list[int] = []

            def visit(el: int, role: str, _depth: int, ancestors: list[tuple[int, str]]) -> bool:
                if role == "AXMenu":
                    retained = bag.retain(el)
                    if retained:
                        menus.append(retained)
                    return True
                if role in _POPUP_ROLES:
                    lbl = _norm_ws(
                        ax.get_str(el, "AXTitle")
                        or ax.get_str(el, "AXDescription")
                        or ax.get_str(el, "AXValue")
                    )
                    if lbl:
                        in_menu = role == "AXMenuItem"
                        if not in_menu:
                            for _anc_el, anc_role in reversed(ancestors):
                                if anc_role == "AXMenu":
                                    in_menu = True
                                    break
                        retained = bag.retain(el)
                        if retained:
                            items.append({"el": retained, "role": role, "label": lbl, "in_menu": in_menu})
                return True

            stats = ax.walk_ax(target_win, visit, max_depth=80, max_nodes=25000, deadline=deadline)
            return {"items": items, "menus": menus, "walk": stats}

        def dismiss(fresh_menus: list[int]) -> None:
            for m in fresh_menus:
                if ax.perform_action(m, "AXCancel") == _K_AX_ERROR_SUCCESS:
                    return
            if ctx.info.win_count > 1 and not ctx.info.is_main:
                ax.ensure_target_window(
                    root, app_ptr, win_title, bag, allow_menu_switch=True, make_key=True
                )
                time.sleep(0.08)
            else:
                ax.set_bool_attr(target_win, "AXFocused", True)
            ax.send_key_to_pid(pid, 53, 0)

        before = scan()
        popups = [x for x in before["items"] if popup_pat.search(x["label"])]
        if not popups and not _is_walk_timeout(before["walk"]) and try_enable_manual():
            before = scan()
            popups = [x for x in before["items"] if popup_pat.search(x["label"])]

        if not popups:
            if not ctx.was_active:
                ax.restore_front_app(ctx.prev_app, pid)
            err_code = "TIMEOUT" if _is_walk_timeout(before["walk"]) else "POPUP_NOT_FOUND"
            return {"ok": False, "error": err_code, "ax_manual_err": ax_manual_err, "walk": before["walk"]}

        if ax.perform_action(popups[0]["el"], "AXPress") != _K_AX_ERROR_SUCCESS:
            if not ctx.was_active:
                ax.restore_front_app(ctx.prev_app, pid)
            return {"ok": False, "error": "POPUP_PRESS_FAILED", "ax_manual_err": ax_manual_err}
        time.sleep(0.35)

        after = scan()
        before_menu_set = _ElementBucketSet(ax)
        for m in before["menus"]:
            before_menu_set.add(m)
        before_el_set = _ElementBucketSet(ax)
        for x in before["items"]:
            before_el_set.add(x["el"])

        fresh_menus = [m for m in after["menus"] if m not in before_menu_set]
        fresh_all: list[dict[str, Any]] = []
        fresh_menu_items: list[dict[str, Any]] = []
        for it in after["items"]:
            if it["el"] not in before_el_set and 2 <= len(it["label"]) <= 120:
                fresh_all.append(it)
                if it["role"] == "AXMenuItem" or it["in_menu"]:
                    fresh_menu_items.append(it)
        fresh = fresh_menu_items if fresh_menu_items else fresh_all

        if not select_target:
            dismiss(fresh_menus)
            if not ctx.was_active:
                ax.restore_front_app(ctx.prev_app, pid)
            seen: set[str] = set()
            names: list[str] = []
            for f in fresh:
                if f["label"] not in seen:
                    seen.add(f["label"])
                    names.append(f["label"])
            return {"ok": True, "items": names, "ax_manual_err": ax_manual_err, "walk": after["walk"]}

        want_low = _norm_ws(select_target).lower()
        want_norm = _norm_popup_label(select_target)
        matches = [it for it in fresh if _norm_ws(it["label"]).lower() == want_low]
        if not matches:
            matches = [it for it in fresh if _norm_popup_label(it["label"]) == want_norm]
        if len(matches) > 1:
            dismiss(fresh_menus)
            if not ctx.was_active:
                ax.restore_front_app(ctx.prev_app, pid)
            return {
                "ok": False,
                "error": "AMBIGUOUS_OPTION",
                "matches": [m["label"] for m in matches],
                "ax_manual_err": ax_manual_err,
                "walk": after["walk"],
            }
        if not matches:
            dismiss(fresh_menus)
            if not ctx.was_active:
                ax.restore_front_app(ctx.prev_app, pid)
            return {"ok": False, "error": "OPTION_NOT_FOUND", "ax_manual_err": ax_manual_err, "walk": after["walk"]}

        chosen = matches[0]
        if ax.perform_action(chosen["el"], "AXPress") != _K_AX_ERROR_SUCCESS:
            dismiss(fresh_menus)
            if not ctx.was_active:
                ax.restore_front_app(ctx.prev_app, pid)
            return {"ok": False, "error": "OPTION_PRESS_FAILED", "ax_manual_err": ax_manual_err, "walk": after["walk"]}
        if not ctx.was_active:
            ax.restore_front_app(ctx.prev_app, pid)
        return {"ok": True, "selected": chosen["label"], "ax_manual_err": ax_manual_err, "walk": after["walk"]}
