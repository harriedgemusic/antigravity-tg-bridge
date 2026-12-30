from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from config import Config, sanitize_subprocess_env
from formatting import is_image_path
import mac_ax

log = logging.getLogger(__name__)

# Shared JXA (JavaScript for Automation) helpers for background & minimized IDE interaction.
# Uses documented macOS Accessibility (ApplicationServices), AppKit (NSWorkspace),
# and CoreGraphics (CGWindowListCopyWindowInfo / CGEventPostToPid) APIs.
_JXA_COMMON = r'''
ObjC.import("ApplicationServices");
ObjC.import("Cocoa");
ObjC.import("CoreGraphics");

var _EXCLUDED_APP_TOKENS = [".helper", ".xpc.", ".shipit", "safariprovider", "themewidget"];

function getAttrObj(el, name) {
    if (!el) return null;
    try {
        var ref = Ref();
        if ($.AXUIElementCopyAttributeValue(el, $(name), ref) === 0 && ref[0]) {
            return ObjC.castRefToObject(ref[0]);
        }
    } catch (e) {}
    return null;
}

function getStr(el, name) {
    var o = getAttrObj(el, name);
    try {
        if (o && o.js !== undefined && typeof o.js === "string") return o.js;
    } catch (e) {}
    return "";
}

function getBool(el, name) {
    var o = getAttrObj(el, name);
    try {
        if (o && o.js !== undefined) return Boolean(o.js);
    } catch (e) {}
    return null;
}

function getArr(el, name) {
    return getAttrObj(el, name);
}

function getEl(el, name) {
    return getAttrObj(el, name);
}

function hasAction(el, actionName) {
    if (!el || !actionName) return false;
    try {
        var ref = Ref();
        if ($.AXUIElementCopyActionNames(el, ref) === 0 && ref[0]) {
            var arr = ObjC.castRefToObject(ref[0]);
            for (var i = 0; i < arr.count; i++) {
                var name = ObjC.unwrap(arr.objectAtIndex(i));
                if (name === actionName) return true;
            }
        }
    } catch (e) {}
    return false;
}

function enableManualAccessibility(root) {
    if (!root) return {ok: false, err: -1};
    try {
        if (getBool(root, "AXManualAccessibility") === true) {
            return {ok: true, err: 0};
        }
        var err = Number($.AXUIElementSetAttributeValue(root, $("AXManualAccessibility"), $(true)));
        if (err === 0) {
            delay(0.15);
            return {ok: true, err: 0};
        }
        return {ok: false, err: err};
    } catch (e) {
        return {ok: false, err: -1};
    }
}

function unwrapNSString(val) {
    try {
        if (!val) return "";
        var unwrapped = ObjC.unwrap(val);
        if (typeof unwrapped === "string") return unwrapped;
        return unwrapped !== undefined && unwrapped !== null ? String(unwrapped) : "";
    } catch (e) {
        return "";
    }
}

function isExcludedBundleId(bidLow) {
    if (!bidLow) return false;
    for (var i = 0; i < _EXCLUDED_APP_TOKENS.length; i++) {
        if (bidLow.indexOf(_EXCLUDED_APP_TOKENS[i]) !== -1) return true;
    }
    return false;
}

function isValidAppBundle(app) {
    try {
        var url = app.bundleURL;
        if (!url || url.isNil()) return false;
        var bPath = unwrapNSString(url.path);
        if (!bPath || bPath.slice(-4) !== ".app") return false;
        var fm = $.NSFileManager.defaultManager;
        var isDir = Ref();
        if (!fm.fileExistsAtPathIsDirectory($(bPath), isDir) || !isDir[0]) return false;
        var execUrl = app.executableURL;
        if (execUrl && !execUrl.isNil()) {
            var ePath = unwrapNSString(execUrl.path);
            if (!ePath || !fm.isExecutableFileAtPath($(ePath))) return false;
            var bReal = unwrapNSString($(bPath).stringByResolvingSymlinksInPath);
            var eReal = unwrapNSString($(ePath).stringByResolvingSymlinksInPath);
            var prefix = bReal.slice(-1) === "/" ? bReal : (bReal + "/");
            if (eReal.indexOf(prefix) !== 0) return false;
        }
        return true;
    } catch (e) {
        return false;
    }
}

function findRunningApp(appName) {
    var apps = $.NSWorkspace.sharedWorkspace.runningApplications;
    var want = String(appName || "").trim();
    var low = want.toLowerCase();
    var isDefaultApp = (!want || low === "antigravity ide");
    var exactBidMatch = null;
    var exactNameMatch = null;
    var ciNameMatch = null;
    for (var i = 0; i < apps.count; i++) {
        var app = apps.objectAtIndex(i);
        try {
            if (app.terminated || app.isTerminated) continue;
        } catch (e) {}
        var nm = unwrapNSString(app.localizedName);
        var bid = unwrapNSString(app.bundleIdentifier);
        var bidLow = bid.toLowerCase();
        if (isExcludedBundleId(bidLow)) continue;
        if (!isValidAppBundle(app)) continue;
        if (isDefaultApp && bidLow === "com.google.antigravity-ide" && !exactBidMatch) {
            exactBidMatch = app;
        }
        if (want && nm === want && !exactNameMatch) {
            exactNameMatch = app;
        } else if (low && nm.toLowerCase() === low && !ciNameMatch) {
            ciNameMatch = app;
        }
    }
    if (isDefaultApp) return exactBidMatch || exactNameMatch || ciNameMatch;
    return exactNameMatch || ciNameMatch;
}

function getFrontApp() {
    try { return $.NSWorkspace.sharedWorkspace.frontmostApplication; } catch (e) { return null; }
}

function getAppPid(app) {
    try { return app ? Number(app.processIdentifier) : 0; } catch (e) { return 0; }
}

function isAppActive(app) {
    try { return app ? Boolean(app.isActive) : false; } catch (e) { return false; }
}

function restoreFrontApp(prevApp, targetPid) {
    if (!prevApp) return;
    var prevPid = getAppPid(prevApp);
    if (!prevPid || prevPid === targetPid) return;
    try {
        var cur = getFrontApp();
        if (getAppPid(cur) === targetPid) {
            prevApp.activateWithOptions(2); // NSApplicationActivateIgnoringOtherApps
        }
    } catch (e) {}
}

function isSameElement(a, b) {
    if (!a || !b) return false;
    try { return Boolean($.CFEqual(a, b)); } catch (e) { return false; }
}

function containsElement(list, el) {
    if (!el || !list) return false;
    for (var i = 0; i < list.length; i++) {
        if (isSameElement(list[i], el)) return true;
    }
    return false;
}

var _SAFE_LEAF_ROLES = {"AXStaticText": true, "AXImage": true, "AXListMarker": true};

function walkAX(root, opts, visitor) {
    var maxDepth = (opts && opts.maxDepth) ? opts.maxDepth : 80;
    var maxNodes = (opts && opts.maxNodes) ? opts.maxNodes : 25000;
    var visited = 0;
    var truncated = false;
    var reason = "";
    var ancestors = [];
    var ancestorBuckets = Object.create(null);

    function hasAncestor(el) {
        var h = "";
        try { h = String($.CFHash(el)); } catch (e) { return containsElement(ancestors, el); }
        var bucket = ancestorBuckets[h];
        return bucket ? containsElement(bucket, el) : false;
    }

    function pushAncestor(el) {
        ancestors.push(el);
        var h = "";
        try { h = String($.CFHash(el)); } catch (e) { return ""; }
        if (!ancestorBuckets[h]) ancestorBuckets[h] = [];
        ancestorBuckets[h].push(el);
        return h;
    }

    function popAncestor(h) {
        ancestors.pop();
        if (!h) return;
        var bucket = ancestorBuckets[h];
        if (bucket) {
            bucket.pop();
            if (bucket.length === 0) delete ancestorBuckets[h];
        }
    }

    function step(el, depth) {
        if (!el) return true;
        if (depth > maxDepth) {
            truncated = true;
            if (!reason) reason = "max_depth";
            return true;
        }
        if (visited >= maxNodes) {
            truncated = true;
            reason = "max_nodes";
            return false;
        }
        if (ancestors.length > 0 && hasAncestor(el)) {
            truncated = true;
            if (!reason) reason = "cycle";
            return true;
        }
        visited++;
        var role = getStr(el, "AXRole");
        var keepGoing = visitor(el, depth, ancestors, role);
        if (keepGoing === false) return false;
        if (_SAFE_LEAF_ROLES[role]) return true;
        var ch = getArr(el, "AXChildren");
        if (ch) {
            var bucketKey = pushAncestor(el);
            try {
                for (var i = 0; i < ch.count; i++) {
                    if (step(ch.objectAtIndex(i), depth + 1) === false) {
                        return false;
                    }
                }
            } finally {
                popAncestor(bucketKey);
            }
        }
        return true;
    }

    step(root, 0);
    return {visited: visited, truncated: truncated, reason: reason};
}

function findWindowMenuItems(root) {
    var results = [];
    var mb = getEl(root, "AXMenuBar");
    if (!mb) return results;
    var mbItems = getArr(mb, "AXChildren");
    if (!mbItems) return results;
    for (var m = 0; m < mbItems.count; m++) {
        var topItem = mbItems.objectAtIndex(m);
        var subs = getArr(topItem, "AXChildren");
        if (!subs || subs.count === 0) continue;
        var menuItems = getArr(subs.objectAtIndex(0), "AXChildren");
        if (!menuItems) continue;
        for (var k = 0; k < menuItems.count; k++) {
            var it = menuItems.objectAtIndex(k);
            var ident = getStr(it, "AXIdentifier");
            if (ident === "makeKeyAndOrderFront:") {
                var t = getStr(it, "AXTitle").trim();
                if (t) {
                    results.push({
                        el: it,
                        title: t,
                        mark: getStr(it, "AXMenuItemMarkChar")
                    });
                }
            }
        }
    }
    return results;
}

function listCGWindows(pid) {
    var out = [];
    try {
        var ref = $.CGWindowListCopyWindowInfo($.kCGWindowListOptionAll, $.kCGNullWindowID);
        if (!ref) return out;
        var arr = ObjC.castRefToObject(ref);
        for (var i = 0; i < arr.count; i++) {
            var d = ObjC.deepUnwrap(arr.objectAtIndex(i));
            if (Number(d.kCGWindowOwnerPID) !== pid) continue;
            if (Number(d.kCGWindowLayer) !== 0) continue;
            var nm = String(d.kCGWindowName || "").trim();
            if (!nm) continue;
            var b = d.kCGWindowBounds || {};
            var w = Number(b.Width || 0);
            var h = Number(b.Height || 0);
            if (w < 100 || h < 45) continue;
            out.push({
                id: Number(d.kCGWindowNumber || 0),
                title: nm,
                onScreen: Boolean(d.kCGWindowIsOnscreen)
            });
        }
    } catch (e) {}
    return out;
}

function isStandardWindow(win) {
    if (!win) return false;
    var sr = getStr(win, "AXSubrole");
    return !sr || sr === "AXStandardWindow";
}

function findAXWindowDirect(root, wantTitle) {
    var wins = getArr(root, "AXWindows");
    var stdCount = 0;
    var firstStd = null;
    var mainStd = null;
    var matchedStd = null;
    var matchedIsMain = false;
    if (wins && wins.count > 0) {
        for (var w = 0; w < wins.count; w++) {
            var cand = wins.objectAtIndex(w);
            if (!isStandardWindow(cand)) continue;
            stdCount++;
            var ct = getStr(cand, "AXTitle").trim();
            var isMain = getBool(cand, "AXMain") === true;
            if (!firstStd) firstStd = cand;
            if (!mainStd && isMain) mainStd = cand;
            if (!matchedStd && wantTitle && ct === wantTitle) {
                matchedStd = cand;
                matchedIsMain = isMain;
            }
        }
        if (matchedStd) {
            return {
                win: matchedStd,
                title: wantTitle,
                minimized: getBool(matchedStd, "AXMinimized") === true,
                isMain: matchedIsMain,
                winCount: stdCount,
                source: "AXWindows"
            };
        }
        if (!wantTitle && (mainStd || firstStd)) {
            var chosen = mainStd || firstStd;
            return {
                win: chosen,
                title: getStr(chosen, "AXTitle").trim(),
                minimized: getBool(chosen, "AXMinimized") === true,
                isMain: getBool(chosen, "AXMain") === true,
                winCount: stdCount,
                source: "AXWindows"
            };
        }
    }

    // Works even when AXWindows is empty (other Space, Stage Manager, hidden, minimized)
    var extras = ["AXMainWindow", "AXFocusedWindow"];
    for (var e = 0; e < extras.length; e++) {
        var ew = getEl(root, extras[e]);
        if (!ew || !isStandardWindow(ew)) continue;
        var et = getStr(ew, "AXTitle").trim();
        if (!wantTitle || et === wantTitle) {
            return {
                win: ew,
                title: et,
                minimized: getBool(ew, "AXMinimized") === true,
                isMain: extras[e] === "AXMainWindow" || getBool(ew, "AXMain") === true,
                winCount: stdCount,
                source: extras[e]
            };
        }
    }
    return null;
}

function unminimizeAndRaise(win) {
    if (!win) return;
    if (getBool(win, "AXMinimized") === true) {
        try { $.AXUIElementSetAttributeValue(win, $("AXMinimized"), $(false)); } catch (e) {}
        delay(0.3);
    }
    try { $.AXUIElementSetAttributeValue(win, $("AXMain"), $(true)); } catch (e) {}
    try { $.AXUIElementPerformAction(win, $("AXRaise")); } catch (e) {}
}

function ensureTargetWindow(root, app, pid, wantTitle, allowMenuSwitch, makeKey) {
    var prevApp = getFrontApp();
    var wasActive = isAppActive(app);
    var res = findAXWindowDirect(root, wantTitle);
    var didMenuSwitch = false;

    if (res && makeKey) {
        if (res.minimized) {
            unminimizeAndRaise(res.win);
            res.minimized = getBool(res.win, "AXMinimized") === true;
            res.isMain = getBool(res.win, "AXMain") === true;
        } else if (res.winCount > 1 && !res.isMain) {
            try { $.AXUIElementSetAttributeValue(res.win, $("AXMain"), $(true)); } catch (e) {}
            try { $.AXUIElementPerformAction(res.win, $("AXRaise")); } catch (e) {}
            delay(0.15);
            res.isMain = getBool(res.win, "AXMain") === true;
        }
    }

    if (!res && allowMenuSwitch && wantTitle) {
        var menuItems = findWindowMenuItems(root);
        var match = null;
        for (var i = 0; i < menuItems.length; i++) {
            if (menuItems[i].title === wantTitle) {
                match = menuItems[i];
                break;
            }
        }
        if (match) {
            $.AXUIElementPerformAction(match.el, $("AXPress"));
            didMenuSwitch = true;
            for (var attempt = 0; attempt < 8; attempt++) {
                delay(0.15);
                res = findAXWindowDirect(root, wantTitle);
                if (res) break;
            }
            if (res && makeKey) {
                unminimizeAndRaise(res.win);
            }
        }
    }

    // Fallback: if makeKey was requested and AXMain still isn't true on a multi-window setup, try Window menu
    if (res && makeKey && !res.isMain && wantTitle && allowMenuSwitch && !didMenuSwitch) {
        var items2 = findWindowMenuItems(root);
        for (var j = 0; j < items2.length; j++) {
            if (items2[j].title === wantTitle) {
                $.AXUIElementPerformAction(items2[j].el, $("AXPress"));
                delay(0.2);
                var refreshed = findAXWindowDirect(root, wantTitle);
                if (refreshed) res = refreshed;
                break;
            }
        }
    }

    return {
        info: res,
        prevApp: prevApp,
        wasActive: wasActive
    };
}

function sendKeyToPid(pid, keyCode, flags) {
    if (!pid) return false;
    var down = $.CGEventCreateKeyboardEvent(null, keyCode, true);
    var up = $.CGEventCreateKeyboardEvent(null, keyCode, false);
    if (!down || !up) return false;
    var mask = flags || 0;
    $.CGEventSetFlags(down, mask);
    $.CGEventSetFlags(up, mask);
    $.CGEventPostToPid(pid, down);
    delay(0.03);
    $.CGEventPostToPid(pid, up);
    return true;
}

function pressEditPasteMenu(root) {
    var mb = getEl(root, "AXMenuBar");
    if (!mb) return false;
    var mbItems = getArr(mb, "AXChildren");
    if (!mbItems) return false;
    for (var m = 0; m < mbItems.count; m++) {
        var subs = getArr(mbItems.objectAtIndex(m), "AXChildren");
        if (!subs || subs.count === 0) continue;
        var items = getArr(subs.objectAtIndex(0), "AXChildren");
        if (!items) continue;
        for (var k = 0; k < items.count; k++) {
            var it = items.objectAtIndex(k);
            var ident = getStr(it, "AXIdentifier");
            var title = getStr(it, "AXTitle");
            if (ident === "paste:" || /^(Paste|Вставить)$/i.test(title)) {
                return $.AXUIElementPerformAction(it, $("AXPress")) === 0;
            }
        }
    }
    return false;
}

function findPairedSendButton(ta) {
    if (!ta) return null;
    var ancestor = ta;
    for (var up = 0; up < 8; up++) {
        ancestor = getEl(ancestor, "AXParent");
        if (!ancestor) break;
        var foundBtn = null;
        var taCount = 0;
        walkAX(ancestor, {maxDepth: 10, maxNodes: 400}, function(node) {
            var r = getStr(node, "AXRole");
            if (r === "AXTextArea") {
                taCount++;
            } else if (r === "AXButton" && !foundBtn) {
                var lbl = (getStr(node, "AXTitle") || getStr(node, "AXDescription")).replace(/\s+/g, " ").trim();
                if (/^(send message|submit|send)$/i.test(lbl)) {
                    foundBtn = node;
                }
            }
            return true;
        });
        if (foundBtn && taCount <= 1) {
            return foundBtn;
        }
        if (taCount > 1) break;
    }
    return null;
}

function findPromptAndSend(win) {
    var candidates = [];
    var fallbackTas = [];
    var stats = walkAX(win, {maxDepth: 80, maxNodes: 25000}, function(el, depth, _anc, role) {
        if (role === "AXTextArea") {
            var desc = getStr(el, "AXDescription").trim();
            var title = getStr(el, "AXTitle").trim();
            var ph = getStr(el, "AXPlaceholderValue").trim();
            var label = desc || title || ph;
            var score = 0;
            if (/^message input$/i.test(desc)) score = 100;
            else if (/message input/i.test(label)) score = 80;
            else if (/(message|ask|prompt|введите|сообщение|chat|follow.?up|reply|запрос|чат)/i.test(label)) score = 50;
            if (score > 0) {
                candidates.push({el: el, label: label, score: score, depth: depth, sendBtn: null});
            } else {
                fallbackTas.push({el: el, label: label, depth: depth});
            }
        }
        return true;
    });
    if (candidates.length === 0) {
        for (var i = 0; i < fallbackTas.length; i++) {
            var ft = fallbackTas[i];
            var pairedBtn = findPairedSendButton(ft.el);
            if (pairedBtn) {
                candidates.push({el: ft.el, label: ft.label, score: 25, depth: ft.depth, sendBtn: pairedBtn});
            }
        }
    }
    if (candidates.length === 0) return {ta: null, sendBtn: null, walk: stats};
    candidates.sort(function(a, b) {
        if (b.score !== a.score) return b.score - a.score;
        return a.depth - b.depth;
    });
    var chosen = candidates[0];
    var sendBtn = chosen.sendBtn || findPairedSendButton(chosen.el);
    return {ta: chosen.el, sendBtn: sendBtn, walk: stats};
}

function readActiveConversation(win) {
    var curConv = "";
    var stats = walkAX(win, {maxDepth: 80, maxNodes: 25000}, function(el) {
        var role = getStr(el, "AXRole");
        if (role === "AXButton" || role === "AXPopUpButton") {
            var blbl = (getStr(el, "AXTitle") || getStr(el, "AXDescription") || getStr(el, "AXValue")).replace(/\s+/g, " ").trim();
            if (/^Conversation:\s*/i.test(blbl)) {
                curConv = blbl.replace(/^Conversation:\s*/i, "").trim();
                return false;
            }
        }
        return true;
    });
    return {conversation: curConv, walk: stats};
}
'''


SYSTEM_DIALOG_TITLES = {
    "open folder",
    "open file",
    "open workspace",
    "open",
    "save",
    "save as",
    "select folder",
    "choose folder",
    "choose file",
    "find",
    "replace",
    "colors",
    "color",
    "fonts",
    "font",
    "открыть папку",
    "открыть файл",
    "открыть",
    "сохранить",
    "сохранить как",
    "выбрать папку",
    "выбрать файл",
    "поиск",
    "замена",
    "цвета",
    "шрифты",
}

_KNOWN_FILE_EXTENSIONS = frozenset(
    {
        ".py", ".pyi", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx",
        ".json", ".jsonc", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".env",
        ".md", ".mdx", ".rst", ".txt", ".log", ".csv", ".tsv", ".xml", ".html", ".htm",
        ".css", ".scss", ".sass", ".less", ".vue", ".svelte", ".astro", ".graphql", ".gql",
        ".sql", ".sh", ".bash", ".zsh", ".fish", ".ps1", ".bat", ".cmd", ".rs", ".go",
        ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hxx", ".m", ".mm", ".swift", ".kt",
        ".kts", ".java", ".gradle", ".properties", ".cs", ".fs", ".rb", ".php", ".lua",
        ".pl", ".r", ".dart", ".ex", ".exs", ".erl", ".zig", ".nim", ".proto", ".cmake",
        ".lock", ".ipynb", ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp",
        ".ico", ".bmp", ".tiff", ".mp3", ".wav", ".mp4", ".mov", ".zip", ".tar", ".gz",
        ".wasm", ".map", ".bak", ".tmp", ".diff", ".patch", ".plist", ".xcconfig",
        ".xcodeproj", ".xcworkspace", ".pbxproj", ".storyboard", ".xib", ".entitlements",
    }
)
_KNOWN_DOTLESS_FILES = frozenset(
    {
        "makefile", "dockerfile", "containerfile", "jenkinsfile", "podfile", "procfile",
        "gemfile", "rakefile", "vagrantfile", "license", "notice", "readme", "changelog",
        "authors", "contributing", "cmakelists", "pipfile", "brewfile", "justfile",
    }
)


def _is_system_dialog_title(title: str) -> bool:
    return title.strip().lower() in SYSTEM_DIALOG_TITLES


@dataclass
class IDEWindow:
    index: int  # 1-based window index
    title: str
    project_name: str | None = None
    project_path: str | None = None
    is_front: bool = False
    is_minimized: bool = False

    @property
    def display_label(self) -> str:
        prefix = f"#{self.index} 🗕 " if self.is_minimized else f"#{self.index} "
        if self.project_name:
            if self.title == self.project_name:
                return f"{prefix}📁 {self.project_name}"
            return f"{prefix}📁 {self.project_name} ({self.title})"
        return f"{prefix}🪟 {self.title or 'Без названия'}"


def _safe_resolve_path(path: Path | str) -> Path | None:
    try:
        return Path(path).resolve()
    except (ValueError, OSError, RuntimeError):
        return None


def _file_uri_to_path(uri: str | None) -> str | None:
    if not uri:
        return None
    if uri.startswith("file://"):
        parsed = urlparse(uri)
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            log.debug("Ignoring non-local file URI host: %s", uri)
            return None
        path = unquote(parsed.path)
        return path or None
    return uri


def _split_title_parts(title: str, default_app_name: str) -> list[str]:
    t = title.strip()
    if not t or t == default_app_name or t == "Welcome" or t == "Antigravity":
        return []
    for sep in (" — ", " - "):
        if sep in t:
            return [p.strip() for p in t.split(sep) if p.strip() and p.strip() != default_app_name]
    return [t]


def _looks_like_filename(part: str) -> bool:
    name = Path(part).name
    low = name.lower()
    if low in _KNOWN_DOTLESS_FILES:
        return True
    suffix = Path(name).suffix.lower()
    if suffix and suffix in _KNOWN_FILE_EXTENSIONS:
        return True
    return False


_SAFE_CONVERSATION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_PROJECT_MAP_TTL_SEC = 5.0


def _resolve_project_from_title(
    title: str, default_app_name: str, project_map: dict[str, str]
) -> tuple[str | None, str | None]:
    """Extract (project_name, project_path) from IDE window title.

    Handles both 'filename — folderName' (VS Code classic) and 'folderName — filename'
    (Antigravity IDE macOS title format) without mistaking dot-folders (e.g. 'next.js',
    'my.app', 'v2.0') for filenames.
    """
    parts = _split_title_parts(title, default_app_name)
    if not parts:
        return None, None
    # 1. Exact match in known project_map (folders from storage.json & PROJECTS_ROOTS)
    matched_paths: list[tuple[str, str]] = []
    seen_paths: set[str] = set()
    for part in parts:
        p = project_map.get(part.lower())
        if p:
            norm = str(_safe_resolve_path(p) or p)
            if norm not in seen_paths:
                seen_paths.add(norm)
                matched_paths.append((Path(p).name, p))
    if len(matched_paths) == 1:
        return matched_paths[0]
    if len(matched_paths) > 1:
        return None, None
    # 2. Prefer part that does not look like a known file when multiple parts exist
    if len(parts) >= 2:
        non_files = [p for p in parts if not _looks_like_filename(p)]
        if non_files:
            return non_files[0], None
        # Both parts look like known filenames (e.g. 'next.js — page.tsx'):
        # Antigravity IDE macOS titles place folder name first.
        return parts[0], None
    return parts[0], None


class IDEController:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.gui_lock = asyncio.Lock()
        self.last_list_ok: bool = False
        self._project_map_cache: tuple[tuple[int, int] | None, float, dict[str, str]] | None = None
        self._ws_conv_cache: dict[
            str, tuple[tuple[int, int, int, int, int, int], str | None, int, str]
        ] = {}

    def _run_osascript(
        self,
        script: str,
        args: list[str] | None = None,
        lang: str = "AppleScript",
        timeout: int = 12,
        *,
        strip: bool = True,
        input_text: str | None = None,
    ) -> tuple[int, str, str]:
        cmd = ["osascript"]
        if lang.lower() == "javascript":
            cmd += ["-l", "JavaScript"]
        cmd += ["-e", script]
        if args:
            cmd.append("--")
            cmd.extend(args)
        try:
            proc = subprocess.run(
                cmd,
                input=input_text,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=sanitize_subprocess_env(),
            )
            out = proc.stdout.strip() if strip else proc.stdout
            return proc.returncode, out, proc.stderr.strip()
        except subprocess.TimeoutExpired:
            return 124, "", "osascript timed out"
        except Exception as exc:
            return 1, "", str(exc)

    def _load_storage(self) -> dict[str, Any]:
        if not self.cfg.storage_json.exists():
            return {}
        try:
            return json.loads(self.cfg.storage_json.read_text(encoding="utf-8"))
        except Exception as exc:
            log.warning("Failed to read storage.json: %s", exc)
            return {}

    def _allowed_fs_roots(self) -> list[Path]:
        roots: list[Path] = []
        seen: set[str] = set()
        for cand in self.cfg.projects_roots:
            resolved = _safe_resolve_path(cand)
            if resolved is None:
                continue
            key = str(resolved)
            if key not in seen:
                seen.add(key)
                roots.append(resolved)
        return roots

    def _is_path_allowed(self, target: Path) -> bool:
        if getattr(self.cfg, "allow_unrestricted_fs", False):
            return True
        resolved = _safe_resolve_path(target)
        if resolved is None:
            return False
        for root in self._allowed_fs_roots():
            try:
                if resolved.is_relative_to(root):
                    return True
            except ValueError:
                continue
        return False

    def _is_ide_cli_executable(self) -> bool:
        try:
            return self.cfg.ide_cli.is_file() and os.access(self.cfg.ide_cli, os.X_OK)
        except OSError:
            return False

    def _storage_sig(self) -> tuple[int, int] | None:
        try:
            st = self.cfg.storage_json.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _known_project_map(self) -> dict[str, str]:
        """Map lowercase folder basename -> full path, preferring active windows and omitting collisions."""
        sig = self._storage_sig()
        now = time.monotonic()
        cached = self._project_map_cache
        if cached is not None and cached[0] == sig and (now - cached[1]) < _PROJECT_MAP_TTL_SEC:
            return dict(cached[2])

        mapping: dict[str, str] = {}
        storage = self._load_storage()

        def apply_tier(paths: list[str]) -> None:
            tier_map: dict[str, str] = {}
            tier_collisions: set[str] = set()
            for raw_p in paths:
                resolved = _safe_resolve_path(raw_p)
                if resolved is None or not resolved.is_dir():
                    continue
                key = resolved.name.lower()
                if not key or key in mapping or key in tier_collisions:
                    continue
                val = str(resolved)
                prev = tier_map.get(key)
                if prev is not None and prev != val:
                    log.debug("Basename collision for project %r: %s vs %s", key, prev, val)
                    tier_map.pop(key, None)
                    tier_collisions.add(key)
                    continue
                tier_map[key] = val
            mapping.update(tier_map)

        # Tier 1: active/open workspaces (windowsState.openedWindows, backupWorkspaces.folders)
        tier1: list[str] = []
        for win in storage.get("windowsState", {}).get("openedWindows", []):
            p = _file_uri_to_path(win.get("folder"))
            if p:
                tier1.append(p)
        for item in storage.get("backupWorkspaces", {}).get("folders", []):
            p = _file_uri_to_path(item.get("folderUri"))
            if p:
                tier1.append(p)
        apply_tier(tier1)

        # Tier 2: profileAssociations.workspaces
        tier2: list[str] = []
        for uri in storage.get("profileAssociations", {}).get("workspaces", {}).keys():
            p = _file_uri_to_path(uri)
            if p:
                tier2.append(p)
        apply_tier(tier2)

        # Tier 3: configured PROJECTS_ROOTS
        tier3: list[str] = []
        for root in self.cfg.projects_roots:
            if not root.is_dir():
                continue
            try:
                for child in root.iterdir():
                    if child.is_dir() and not child.name.startswith("."):
                        tier3.append(str(child))
            except OSError:
                pass
        apply_tier(tier3)
        self._project_map_cache = (sig, now, mapping)
        return dict(mapping)

    def _submit_flags_mask(self, submit_key: str | None) -> int:
        skey = (submit_key or self.cfg.submit_key or "ctrl+enter").strip().lower()
        if skey in ("ctrl+enter", "control+enter", "ctrl+return"):
            return 1 << 18  # kCGEventFlagMaskControl
        if skey in ("cmd+enter", "command+enter", "cmd+return"):
            return 1 << 20  # kCGEventFlagMaskCommand
        if skey in ("enter", "return"):
            return 0
        log.warning("Unrecognized submit_key=%r; defaulting to plain Return (flags=0)", skey)
        return 0

    def _log_walk_truncation(self, context: str, walk_info: Any) -> None:
        if isinstance(walk_info, dict) and walk_info.get("truncated"):
            log.debug(
                "AX walk truncated in %s (visited=%s, reason=%s)",
                context,
                walk_info.get("visited"),
                walk_info.get("reason"),
            )

    def list_windows_checked_sync(self) -> tuple[list[IDEWindow], bool]:
        """List ALL Antigravity IDE windows and return (windows, ok) for this call."""
        jxa = _JXA_COMMON + r'''
function run(argv) {
    var appName = argv[0];
    var app = findRunningApp(appName);
    if (!app) return JSON.stringify([]);
    var pid = getAppPid(app);
    var active = isAppActive(app);
    var root = $.AXUIElementCreateApplication(pid);

    var byTitle = Object.create(null);
    var order = [];
    function add(title, minimized, isFront) {
        var t = String(title || "").trim();
        if (!t) return;
        if (!byTitle[t]) {
            byTitle[t] = {title: t, minimized: Boolean(minimized), is_front: Boolean(isFront)};
            order.push(t);
        } else {
            if (minimized) byTitle[t].minimized = true;
            if (isFront) byTitle[t].is_front = true;
        }
    }

    // 1. AXWindows (current Space windows, includes minimized when on current Space)
    var wins = getArr(root, "AXWindows");
    if (wins) {
        for (var i = 0; i < wins.count; i++) {
            var w = wins.objectAtIndex(i);
            if (!isStandardWindow(w)) continue;
            var wt = getStr(w, "AXTitle");
            var min = getBool(w, "AXMinimized") === true;
            var main = getBool(w, "AXMain") === true;
            add(wt, min, active && main);
        }
    }

    // 2. AXMainWindow / AXFocusedWindow (available even when AXWindows is empty!)
    var mainWin = getEl(root, "AXMainWindow");
    if (mainWin && isStandardWindow(mainWin)) {
        add(getStr(mainWin, "AXTitle"), getBool(mainWin, "AXMinimized") === true, active);
    }
    var focWin = getEl(root, "AXFocusedWindow");
    if (focWin && isStandardWindow(focWin)) {
        add(getStr(focWin, "AXTitle"), getBool(focWin, "AXMinimized") === true, active);
    }

    // 3. Menu bar Window menu items (lists ALL windows across ALL Spaces and Dock-minimized!)
    var menuItems = findWindowMenuItems(root);
    for (var m = 0; m < menuItems.length; m++) {
        var mi = menuItems[m];
        var isMin = mi.mark === "♦" || mi.mark === "◆" || mi.mark === "◊";
        var isCheck = mi.mark === "✓" || mi.mark === "•";
        add(mi.title, isMin, active && isCheck);
    }

    // 4. CGWindowList (fallback for any window not in AX/Window menu)
    var cgWins = listCGWindows(pid);
    for (var c = 0; c < cgWins.length; c++) {
        add(cgWins[c].title, false, false);
    }

    var out = [];
    for (var k = 0; k < order.length; k++) {
        out.push(byTitle[order[k]]);
    }
    return JSON.stringify(out);
}
'''
        raw_items: list[dict[str, Any]] = []
        list_ok = False
        if mac_ax.is_available():
            try:
                res = mac_ax.list_windows(self.cfg.app_name, timeout_sec=6.0)
                if res.get("ok") and isinstance(res.get("windows"), list):
                    raw_items = res["windows"]
                    list_ok = True
                elif res.get("error") == "TIMEOUT":
                    log.warning("list_windows native AX timed out; falling back to System Events")
                else:
                    log.warning("list_windows native AX failed (%s); falling back to JXA", res.get("error"))
                    res = None
            except Exception as exc:
                log.warning("list_windows native AX exception: %s; falling back to JXA", exc)
                res = None
        else:
            res = None

        if not list_ok and res is None:
            rc, out, err = self._run_osascript(jxa, [self.cfg.app_name], lang="JavaScript", timeout=10)
            if rc == 0 and out:
                try:
                    parsed = json.loads(out)
                    if isinstance(parsed, list):
                        raw_items = parsed
                        list_ok = True
                    else:
                        log.warning("list_windows JXA returned non-list JSON: %s", type(parsed).__name__)
                except Exception as exc:
                    log.warning("list_windows JXA JSON parse failed: %s", exc)
            else:
                log.warning("list_windows JXA failed (rc=%s): %s", rc, err)

        # Fallback to System Events if JXA failed OR returned invalid JSON
        if not list_ok:
            script = r'''
on escapeJsonStr(s)
    set t to s as text
    set oldTID to AppleScript's text item delimiters
    try
        set AppleScript's text item delimiters to "\\"
        set parts to text items of t
        set AppleScript's text item delimiters to "\\\\"
        set t to parts as text
        set AppleScript's text item delimiters to "\""
        set parts to text items of t
        set AppleScript's text item delimiters to "\\\""
        set t to parts as text
        set AppleScript's text item delimiters to (ASCII character 13)
        set parts to text items of t
        set AppleScript's text item delimiters to "\\r"
        set t to parts as text
        set AppleScript's text item delimiters to (ASCII character 10)
        set parts to text items of t
        set AppleScript's text item delimiters to "\\n"
        set t to parts as text
        set AppleScript's text item delimiters to (ASCII character 9)
        set parts to text items of t
        set AppleScript's text item delimiters to "\\t"
        set t to parts as text
        set AppleScript's text item delimiters to (ASCII character 30)
        set parts to text items of t
        set AppleScript's text item delimiters to "\\u001e"
        set t to parts as text
        set AppleScript's text item delimiters to oldTID
    on error errMsg
        set AppleScript's text item delimiters to oldTID
        error errMsg
    end try
    return "\"" & t & "\""
end escapeJsonStr

on run argv
    set appName to item 1 of argv
    tell application "System Events"
        if not (exists process appName) then
            return "[]"
        end if
        tell process appName
            set winNames to name of every window
            set out to "["
            set idx to 0
            repeat with wName in winNames
                set idx to idx + 1
                if idx > 1 then set out to out & ","
                set out to out & my escapeJsonStr(wName)
            end repeat
            return out & "]"
        end tell
    end tell
end run
'''
            rc2, out2, err2 = self._run_osascript(script, [self.cfg.app_name], strip=False)
            if rc2 == 0:
                cleaned = out2[:-1] if out2.endswith("\n") else out2
                list_ok = True
                if cleaned == "":
                    pass
                else:
                    parsed_titles: list[str] | None = None
                    if cleaned.startswith("[") and cleaned.endswith("]"):
                        try:
                            obj = json.loads(cleaned, strict=False)
                            if isinstance(obj, list) and all(isinstance(x, str) for x in obj):
                                parsed_titles = obj
                        except Exception:
                            parsed_titles = None
                    titles_iter = parsed_titles if parsed_titles is not None else cleaned.split("\x1e")
                    for raw_title in titles_iter:
                        title = raw_title.strip()
                        if title:
                            raw_items.append({"title": title, "minimized": False, "is_front": False})
            else:
                log.warning("list_windows fallback failed (rc=%s): %s", rc2, err2)

        self.last_list_ok = list_ok
        project_map = self._known_project_map()
        windows: list[IDEWindow] = []
        for item in raw_items:
            title = str(item.get("title") or "").strip()
            if not title or _is_system_dialog_title(title):
                continue
            proj_name, proj_path = _resolve_project_from_title(
                title, self.cfg.app_name, project_map
            )
            windows.append(
                IDEWindow(
                    index=len(windows) + 1,
                    title=title,
                    project_name=proj_name,
                    project_path=proj_path,
                    is_front=bool(item.get("is_front")),
                    is_minimized=bool(item.get("minimized")),
                )
            )
        return windows, list_ok

    def list_windows_sync(self) -> list[IDEWindow]:
        windows, _ = self.list_windows_checked_sync()
        return windows

    async def list_windows_checked(self) -> tuple[list[IDEWindow], bool]:
        async with self.gui_lock:
            return await asyncio.to_thread(self.list_windows_checked_sync)

    async def list_windows(self) -> list[IDEWindow]:
        windows, _ = await self.list_windows_checked()
        return windows

    def resolve_target_window(
        self,
        windows: list[IDEWindow],
        target_title: str | None,
        target_index: int | None,
    ) -> IDEWindow | None:
        if not windows:
            return None
        want_title = (target_title or "").strip()
        if want_title:
            # 1. Exact match on both index and title
            if target_index:
                for w in windows:
                    if w.index == target_index and w.title == want_title:
                        return w
            # 2. Exact title match
            for w in windows:
                if w.title == want_title:
                    return w
            # 3. Case-insensitive exact title match
            want_cf = want_title.casefold()
            for w in windows:
                if w.title.casefold() == want_cf:
                    return w
            # 4. Normalized project match (allows tab switches inside the SAME project)
            proj_map: dict[str, str] = {}
            proj_collisions: set[str] = set()
            for w in windows:
                if w.project_name and w.project_path:
                    k = w.project_name.lower()
                    if k in proj_collisions:
                        continue
                    prev = proj_map.get(k)
                    if prev is not None and prev != w.project_path:
                        proj_map.pop(k, None)
                        proj_collisions.add(k)
                    else:
                        proj_map[k] = w.project_path
            target_proj_name, target_proj_path = _resolve_project_from_title(
                want_title, self.cfg.app_name, proj_map
            )
            known_names = {
                w.project_name.lower()
                for w in windows
                if w.project_name and w.project_name.lower() not in proj_collisions
            }
            if target_proj_name and target_proj_name.lower() in proj_collisions:
                return None
            if not target_proj_name:
                # Handle dot-folder names present on open windows even when project_path is unknown
                matched_names: list[str] = []
                seen_names: set[str] = set()
                for part in _split_title_parts(want_title, self.cfg.app_name):
                    plow = part.lower()
                    if plow in proj_collisions:
                        return None
                    if plow in known_names and plow not in seen_names:
                        seen_names.add(plow)
                        matched_names.append(part)
                if len(matched_names) == 1:
                    target_proj_name = matched_names[0]
                elif len(matched_names) > 1:
                    return None
            elif target_proj_name.lower() not in known_names:
                matched_names = []
                seen_names = set()
                for part in _split_title_parts(want_title, self.cfg.app_name):
                    plow = part.lower()
                    if plow in proj_collisions:
                        return None
                    if plow in known_names and plow not in seen_names:
                        seen_names.add(plow)
                        matched_names.append(part)
                if len(matched_names) == 1:
                    target_proj_name = matched_names[0]
                elif len(matched_names) > 1:
                    return None

            candidates: list[IDEWindow] = []
            if target_proj_path:
                norm_target = str(_safe_resolve_path(target_proj_path) or target_proj_path)
                for w in windows:
                    if w.project_path:
                        norm_w = str(_safe_resolve_path(w.project_path) or w.project_path)
                        if norm_w == norm_target:
                            candidates.append(w)
            elif target_proj_name:
                t_low = target_proj_name.lower()
                for w in windows:
                    if w.project_name and w.project_name.lower() == t_low:
                        candidates.append(w)

            if candidates:
                if target_index:
                    for w in candidates:
                        if w.index == target_index:
                            return w
                if len(candidates) == 1:
                    return candidates[0]
                if target_proj_path:
                    distinct_paths = {
                        str(_safe_resolve_path(w.project_path) or w.project_path)
                        for w in candidates
                        if w.project_path
                    }
                    if len(distinct_paths) == 1:
                        return candidates[0]
                return None

            # Explicit target_title matched no window: never fall back blindly.
            return None

        if target_index:
            for w in windows:
                if w.index == target_index:
                    return w
        return windows[0]

    def _focus_window_sync(
        self, index: int | None = None, title: str | None = None, restore_focus: bool = True
    ) -> tuple[bool, str]:
        """Select a target IDE window even if it is backgrounded, minimized, or on another Space."""
        windows = self.list_windows_sync()
        if not windows:
            return False, f"Приложение {self.cfg.app_name} не запущено или нет открытых окон."
        target = self.resolve_target_window(windows, title, index)
        if not target:
            return False, "Не найдено подходящее окно Antigravity IDE."

        jxa = _JXA_COMMON + r'''
function run(argv) {
    var appName = argv[0];
    var wantTitle = argv[1] || "";
    var restore = argv[2] === "1";

    var app = findRunningApp(appName);
    if (!app) return JSON.stringify({ok: false, error: "not_running"});
    var pid = getAppPid(app);
    var root = $.AXUIElementCreateApplication(pid);

    var ctx = ensureTargetWindow(root, app, pid, wantTitle, true, true);
    if (!ctx.info) {
        return JSON.stringify({ok: false, error: "no_window"});
    }
    var winTitle = ctx.info.title || wantTitle;
    if (restore && !ctx.wasActive) {
        restoreFrontApp(ctx.prevApp, pid);
    } else if (!restore) {
        try { $.AXUIElementSetAttributeValue(ctx.info.win, $("AXMain"), $(true)); } catch (e) {}
        try { $.AXUIElementPerformAction(ctx.info.win, $("AXRaise")); } catch (e) {}
        try { app.activateWithOptions(2); } catch (e) {}
    }
    return JSON.stringify({ok: true, title: winTitle});
}
'''
        res: dict[str, Any] | None = None
        if mac_ax.is_available():
            try:
                native_res = mac_ax.focus_window(self.cfg.app_name, target.title, restore_focus)
                if native_res.get("error") != "UNAVAILABLE":
                    res = native_res
            except Exception as exc:
                log.warning("focus_window native AX exception: %s", exc)
                return False, f"Ошибка переключения окна: {exc}"

        if res is None:
            rc, out, err = self._run_osascript(
                jxa,
                [self.cfg.app_name, target.title, "1" if restore_focus else "0"],
                lang="JavaScript",
                timeout=12,
            )
            if rc != 0 or not out:
                return False, f"Ошибка переключения окна: {err or out}"
            try:
                res = json.loads(out)
            except Exception:
                return False, f"Ошибка переключения окна: {out[:160]}"
        if not res.get("ok"):
            code = res.get("error")
            if code == "not_running":
                return False, f"{self.cfg.app_name} не запущен."
            if code == "no_window":
                return False, "Выбранное окно больше не существует или недоступно."
            return False, f"Ошибка переключения окна: {code}"
        return True, str(res.get("title") or target.title)

    async def focus_window(
        self, index: int | None = None, title: str | None = None, restore_focus: bool = True
    ) -> tuple[bool, str]:
        async with self.gui_lock:
            return await asyncio.to_thread(self._focus_window_sync, index, title, restore_focus)

    def _new_window_sync(self) -> tuple[bool, str]:
        if not self._is_ide_cli_executable():
            return False, f"Не найден исполняемый CLI Antigravity IDE: {self.cfg.ide_cli}"
        try:
            subprocess.Popen(
                [str(self.cfg.ide_cli), "-n"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                env=sanitize_subprocess_env(),
            )
            return True, "Открываю новое окно Antigravity IDE…"
        except Exception as exc:
            return False, f"Ошибка запуска нового окна: {exc}"

    async def new_window(self) -> tuple[bool, str]:
        ok, msg = await asyncio.to_thread(self._new_window_sync)
        if ok:
            await asyncio.sleep(1.5)
        return ok, msg

    def _open_folder_sync(self, folder: str, new_window: bool = True) -> tuple[bool, str]:
        p = _safe_resolve_path(os.path.expanduser(folder))
        if p is None:
            return False, f"Некорректный путь: {folder}"
        if not p.exists():
            return False, f"Папка не найдена: {p}"
        if not p.is_dir():
            return False, f"Это не папка: {p}"
        if not self._is_path_allowed(p):
            return False, f"Доступ запрещён: папка {p} вне разрешённых директорий."
        if not self._is_ide_cli_executable():
            return False, f"Не найден исполняемый CLI Antigravity IDE: {self.cfg.ide_cli}"

        flag = "-n" if new_window else "-r"
        try:
            subprocess.Popen(
                [str(self.cfg.ide_cli), flag, str(p)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                env=sanitize_subprocess_env(),
            )
            mode = "в новом окне" if new_window else "в текущем окне"
            return True, f"Открываю {p.name} ({p}) {mode}…"
        except Exception as exc:
            return False, f"Ошибка открытия папки: {exc}"

    async def open_folder(self, folder: str, new_window: bool = True) -> tuple[bool, str]:
        ok, msg = await asyncio.to_thread(self._open_folder_sync, folder, new_window)
        if ok:
            await asyncio.sleep(1.8)
        return ok, msg

    def list_recent_projects(self, limit: int = 20) -> list[Path]:
        seen: set[str] = set()
        results: list[Path] = []

        def add(path_str: str | None) -> None:
            if not path_str:
                return
            resolved = _safe_resolve_path(path_str)
            if resolved is None or not resolved.is_dir():
                return
            key = str(resolved)
            if key not in seen:
                seen.add(key)
                results.append(resolved)

        storage = self._load_storage()
        for win in storage.get("windowsState", {}).get("openedWindows", []):
            add(_file_uri_to_path(win.get("folder")))
        for item in storage.get("backupWorkspaces", {}).get("folders", []):
            add(_file_uri_to_path(item.get("folderUri")))
        for uri in storage.get("profileAssociations", {}).get("workspaces", {}).keys():
            add(_file_uri_to_path(uri))
        for root in self.cfg.projects_roots:
            if not root.is_dir():
                continue
            try:
                children = sorted(
                    (c for c in root.iterdir() if c.is_dir() and not c.name.startswith(".")),
                    key=lambda x: x.stat().st_mtime,
                    reverse=True,
                )
                for c in children:
                    add(str(c))
            except OSError:
                pass
        return results[:limit]

    async def list_recent_projects_async(self, limit: int = 20) -> list[Path]:
        return await asyncio.to_thread(self.list_recent_projects, limit)

    def _fallback_browser_dir(self) -> Path:
        unrestricted = bool(getattr(self.cfg, "allow_unrestricted_fs", False))
        default_dir = _safe_resolve_path(self.cfg.browser_default_dir)
        if default_dir is not None and default_dir.is_dir() and (unrestricted or self._is_path_allowed(default_dir)):
            return default_dir
        for root in self._allowed_fs_roots():
            if root.is_dir():
                return root
        if unrestricted:
            return _safe_resolve_path(Path.home()) or Path.home()
        return default_dir or self.cfg.browser_default_dir

    def browse_dir(self, directory: Path, limit: int = 24) -> tuple[Path, list[Path]]:
        unrestricted = bool(getattr(self.cfg, "allow_unrestricted_fs", False))
        d = _safe_resolve_path(directory)
        if d is None or not d.exists() or not d.is_dir() or not self._is_path_allowed(d):
            d = self._fallback_browser_dir()
        if not d.exists() or not d.is_dir():
            return d, []
        dirs: list[Path] = []
        try:
            for c in sorted(d.iterdir(), key=lambda x: x.name.lower()):
                if not c.is_dir():
                    continue
                if not unrestricted and c.name.startswith("."):
                    continue
                if not unrestricted and not self._is_path_allowed(c):
                    continue
                dirs.append(c)
        except OSError:
            dirs = []
        return d, dirs[:limit]

    async def browse_dir_async(self, directory: Path, limit: int = 24) -> tuple[Path, list[Path]]:
        return await asyncio.to_thread(self.browse_dir, directory, limit)

    def _get_clipboard_snapshot(self) -> tuple[str | None, int | None]:
        """Return (plain_text_or_None, change_count) from NSPasteboard.

        Prefers in-process NSPasteboard (zero subprocess spawns) and skips restoring
        concealed/transient/auto-generated or non-text/rich pasteboards.
        """
        if mac_ax.is_available():
            try:
                snap = mac_ax.clipboard_get_snapshot()
                if snap.get("ok"):
                    cc = snap.get("change_count")
                    cc_int = int(cc) if isinstance(cc, (int, float)) else None
                    if snap.get("restorable") and isinstance(snap.get("text"), str):
                        return snap["text"], cc_int
                    return None, cc_int
            except Exception as exc:
                log.debug("in-process clipboard_get_snapshot failed: %s", exc)

        jxa = r'''
ObjC.import("AppKit");
var pb = $.NSPasteboard.generalPasteboard;
var cc = Number(pb.changeCount);
var types = pb.types;
if (!types || types.count === 0) {
    return JSON.stringify({restorable: false, text: null, changeCount: cc});
}
var blockedTypes = Object.create(null);
blockedTypes["org.nspasteboard.concealedtype"] = true;
blockedTypes["org.nspasteboard.transienttype"] = true;
blockedTypes["org.nspasteboard.autogeneratedtype"] = true;
blockedTypes["de.petermaurer.transientpasteboardtype"] = true;
var hasText = false;
var hasRichOrBinary = false;
for (var i = 0; i < types.count; i++) {
    var t = ObjC.unwrap(types.objectAtIndex(i));
    t = t ? String(t) : "";
    if (blockedTypes[t.toLowerCase()]) {
        hasRichOrBinary = true;
        break;
    }
    if (t === "public.utf8-plain-text" || t === "NSStringPboardType") {
        hasText = true;
    }
    if (/(rtf|html|pdf|png|tiff|jpeg|jpg|gif|webp|image|file-url|filenames|webarchive|web-custom-data)/i.test(t)) {
        hasRichOrBinary = true;
    }
}
if (!hasText || hasRichOrBinary) {
    return JSON.stringify({restorable: false, text: null, changeCount: cc});
}
var s = pb.stringForType($.NSPasteboardTypeString);
if (!s || s.isNil()) {
    return JSON.stringify({restorable: false, text: null, changeCount: cc});
}
var text = ObjC.unwrap(s);
if (typeof text !== "string") {
    return JSON.stringify({restorable: false, text: null, changeCount: cc});
}
return JSON.stringify({restorable: true, text: text, changeCount: cc});
'''
        rc, out, err = self._run_osascript(jxa, lang="JavaScript", timeout=3, strip=False)
        if rc != 0 or not out:
            log.debug("get_clipboard_snapshot failed (rc=%s): %s", rc, err)
            return None, None
        try:
            data = json.loads(out)
        except Exception as exc:
            log.debug("get_clipboard_snapshot JSON parse failed: %s", exc)
            return None, None
        cc = data.get("changeCount")
        cc_int = int(cc) if isinstance(cc, (int, float)) else None
        if data.get("restorable") and isinstance(data.get("text"), str):
            return data["text"], cc_int
        return None, cc_int

    def _get_clipboard_text(self) -> str | None:
        text, _ = self._get_clipboard_snapshot()
        return text

    def _get_clipboard_change_count(self) -> int | None:
        if mac_ax.is_available():
            try:
                cc = mac_ax.clipboard_get_change_count()
                if cc is not None:
                    return int(cc)
            except Exception as exc:
                log.debug("in-process clipboard_get_change_count failed: %s", exc)

        jxa = r'''
ObjC.import("AppKit");
return JSON.stringify({changeCount: Number($.NSPasteboard.generalPasteboard.changeCount)});
'''
        rc, out, _ = self._run_osascript(jxa, lang="JavaScript", timeout=3)
        if rc != 0 or not out:
            return None
        try:
            val = json.loads(out).get("changeCount")
            return int(val) if isinstance(val, (int, float)) else None
        except Exception:
            return None

    def _restore_clipboard_if_unchanged(self, prev_clip: str, expected_change_count: int | None) -> bool:
        if expected_change_count is None:
            log.debug("Skipping clipboard restore: missing expected changeCount")
            return False
        if mac_ax.is_available():
            try:
                return bool(mac_ax.clipboard_restore_if_unchanged(prev_clip, expected_change_count))
            except Exception as exc:
                log.debug("in-process clipboard_restore_if_unchanged failed: %s", exc)
        # Pass prev_clip over stdin so secrets never appear in osascript argv / process table.
        jxa = r'''
ObjC.import("AppKit");
ObjC.import("Foundation");
function run(argv) {
    var expected = Number(argv[0]);
    var pb = $.NSPasteboard.generalPasteboard;
    var cur = Number(pb.changeCount);
    if (cur !== expected) return JSON.stringify({status: "changed", current: cur});
    var data = $.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile;
    var nsText = $.NSString.alloc.initWithDataEncoding(data, $.NSUTF8StringEncoding);
    if (!nsText || nsText.isNil()) return JSON.stringify({status: "fail"});
    pb.clearContents;
    var ok = pb.setStringForType(nsText, $.NSPasteboardTypeString);
    return JSON.stringify({status: ok ? "ok" : "fail"});
}
'''
        rc, out, err = self._run_osascript(
            jxa,
            [str(expected_change_count)],
            lang="JavaScript",
            timeout=4,
            input_text=prev_clip,
        )
        if rc != 0 or not out:
            log.debug("restore_clipboard_if_unchanged failed (rc=%s): %s", rc, err)
            return False
        try:
            res = json.loads(out)
        except Exception:
            return False
        if res.get("status") == "changed":
            log.debug(
                "Skipping clipboard restore: changeCount changed (%s -> %s)",
                expected_change_count,
                res.get("current"),
            )
            return False
        return res.get("status") == "ok"

    def _set_clipboard_text_with_cc(self, text: str) -> tuple[bool, int | None]:
        if mac_ax.is_available():
            try:
                cc = mac_ax.clipboard_set_text(text)
                if cc is not None:
                    return True, int(cc)
            except Exception as exc:
                log.debug("in-process clipboard_set_text failed: %s", exc)
        try:
            proc = subprocess.run(
                ["pbcopy"],
                input=text.encode("utf-8"),
                timeout=4,
                env=sanitize_subprocess_env(),
            )
            if proc.returncode != 0:
                return False, None
            return True, self._get_clipboard_change_count()
        except Exception as exc:
            log.warning("pbcopy failed: %s", exc)
            return False, None

    def _set_clipboard_text(self, text: str) -> bool:
        ok, _ = self._set_clipboard_text_with_cc(text)
        return ok

    def _set_clipboard_file_with_cc(self, file_path: Path) -> tuple[bool, int | None]:
        """Put a file (and image representation for images) on macOS NSPasteboard via JXA."""
        if not file_path.exists() or not file_path.is_file():
            log.warning("set_clipboard_file: file does not exist: %s", file_path)
            return False, None
        as_image = "1" if is_image_path(file_path) else "0"
        jxa = r'''
ObjC.import("AppKit");
ObjC.import("Foundation");

function run(argv) {
    var filePath = argv[0];
    var asImage = argv[1] === "1";
    var pb = $.NSPasteboard.generalPasteboard;
    pb.clearContents;

    var url = $.NSURL.fileURLWithPath(filePath);
    var ok = false;

    if (asImage) {
        var img = $.NSImage.alloc.initWithContentsOfFile(filePath);
        if (img && !img.isNil()) {
            var arr = $.NSMutableArray.alloc.init;
            arr.addObject(img);
            arr.addObject(url);
            ok = pb.writeObjects(arr);
        }
    }
    if (!ok) {
        var single = $.NSArray.arrayWithObject(url);
        ok = pb.writeObjects(single);
    }
    return JSON.stringify({ok: Boolean(ok), changeCount: Number(pb.changeCount)});
}
'''
        rc, out, err = self._run_osascript(jxa, [str(file_path), as_image], lang="JavaScript", timeout=10)
        if rc != 0 or not out:
            log.warning("set_clipboard_file failed (rc=%s, out=%s, err=%s)", rc, out, err)
            return False, None
        try:
            data = json.loads(out)
        except Exception:
            if out == "OK":
                return True, self._get_clipboard_change_count()
            log.warning("set_clipboard_file bad output: %s", out[:120])
            return False, None
        if not data.get("ok"):
            log.warning("set_clipboard_file failed (rc=%s, out=%s, err=%s)", rc, out, err)
            return False, None
        cc = data.get("changeCount")
        return True, (int(cc) if isinstance(cc, (int, float)) else None)

    def _set_clipboard_file_sync(self, file_path: Path) -> bool:
        ok, _ = self._set_clipboard_file_with_cc(file_path)
        return ok

    def _run_paste_submit_jxa(
        self,
        target_title: str,
        focus_shortcut: str | None,
        do_paste: bool,
        submit: bool,
        submit_key: str | None,
        verify_text_change: bool,
        expected_cc: int | None = None,
    ) -> tuple[bool, str]:
        """Background-safe paste/submit directly into the target IDE window via AX + CGEventPostToPid.

        Never sends blind Cmd+V or Return/Ctrl+Return when the prompt textarea is missing or unfocused.
        """
        shortcut = (focus_shortcut or "").strip().lower()
        submit_flags = self._submit_flags_mask(submit_key)

        jxa = _JXA_COMMON + r'''
function run(argv) {
    var appName = argv[0];
    var wantTitle = argv[1] || "";
    var shortcut = argv[2] || "";
    var doPaste = argv[3] === "1";
    var doSubmit = argv[4] === "1";
    var submitFlags = Number(argv[5] || "0");
    var verifyChange = argv[6] === "1";
    var expectedCcRaw = argv[7] || "";
    var hasExpectedCc = expectedCcRaw !== "";
    var expectedCc = hasExpectedCc ? Number(expectedCcRaw) : NaN;

    var app = findRunningApp(appName);
    if (!app) return JSON.stringify({ok: false, error: "NOT_RUNNING"});
    var pid = getAppPid(app);
    var root = $.AXUIElementCreateApplication(pid);
    var axManual = enableManualAccessibility(root);

    var ctx = ensureTargetWindow(root, app, pid, wantTitle, true, false);
    if (!ctx.info) {
        return JSON.stringify({ok: false, error: "WINDOW_NOT_FOUND", ax_manual_err: axManual.err});
    }
    var win = ctx.info.win;
    var winTitle = ctx.info.title || wantTitle;

    var ensureKey = function() {
        var ctx2 = ensureTargetWindow(root, app, pid, winTitle, true, true);
        if (!ctx2.info) return false;
        win = ctx2.info.win;
        ctx.info = ctx2.info;
        delay(0.12);
        if (ctx2.info.winCount > 1) {
            ctx2.info.isMain = getBool(win, "AXMain") === true;
            if (!ctx2.info.isMain) return false;
        }
        return true;
    };

    var isTargetMain = function() {
        if (!ctx.info) return false;
        if (ctx.info.winCount <= 1) return true;
        var mainNow = getBool(win, "AXMain") === true;
        ctx.info.isMain = mainNow;
        return mainNow;
    };

    var isClipboardUnchanged = function() {
        if (!hasExpectedCc) return true;
        var curCc = Number($.NSPasteboard.generalPasteboard.changeCount);
        return curCc === expectedCc;
    };

    var finish = function(payload) {
        payload.ax_manual_err = axManual.err;
        if (!ctx.wasActive) {
            delay(0.08);
            restoreFrontApp(ctx.prevApp, pid);
        }
        return JSON.stringify(payload);
    };

    if (ctx.info.winCount > 1 && !ctx.info.isMain) {
        if (!ensureKey()) {
            return finish({ok: false, error: "WINDOW_NOT_FOUND"});
        }
    }

    var pair = findPromptAndSend(win);
    if (!pair.ta && (shortcut === "cmd+l" || shortcut === "cmd+shift+l")) {
        if (!ensureKey()) {
            return finish({ok: false, error: "WINDOW_NOT_FOUND", walk: pair.walk});
        }
        var lFlags = (shortcut === "cmd+shift+l")
            ? ($.kCGEventFlagMaskCommand | $.kCGEventFlagMaskShift)
            : $.kCGEventFlagMaskCommand;
        sendKeyToPid(pid, 37, lFlags);
        delay(0.35);
        pair = findPromptAndSend(win);
    }

    if (!pair.ta) {
        return finish({ok: false, error: "PROMPT_NOT_FOUND", walk: pair.walk});
    }

    var focusTextarea = function() {
        if (!pair.ta) return false;
        try { $.AXUIElementSetAttributeValue(pair.ta, $("AXFocused"), $(true)); } catch (e) {}
        delay(0.12);
        var cur = getEl(root, "AXFocusedUIElement");
        if (isSameElement(cur, pair.ta)) {
            return true;
        }
        try { $.AXUIElementPerformAction(pair.ta, $("AXPress")); } catch (e) {}
        delay(0.1);
        try { $.AXUIElementSetAttributeValue(pair.ta, $("AXFocused"), $(true)); } catch (e) {}
        delay(0.1);
        cur = getEl(root, "AXFocusedUIElement");
        return isSameElement(cur, pair.ta);
    };

    var isTaFocusedNow = function() {
        if (!pair.ta) return false;
        return isSameElement(getEl(root, "AXFocusedUIElement"), pair.ta);
    };

    if (doPaste) {
        var beforeVal = getStr(pair.ta, "AXValue");
        var wasSendReady = Boolean(pair.sendBtn && getBool(pair.sendBtn, "AXEnabled") === true);
        var focused = focusTextarea();

        if (!focused) {
            if (!ensureKey()) {
                return finish({ok: false, error: "WINDOW_NOT_FOUND", walk: pair.walk});
            }
            pair = findPromptAndSend(win);
            if (!pair.ta) {
                return finish({ok: false, error: "PROMPT_NOT_FOUND", walk: pair.walk});
            }
            focused = focusTextarea();
        }
        if (!focused || !isTaFocusedNow()) {
            return finish({ok: false, error: "PROMPT_FOCUS_FAILED", walk: pair.walk});
        }
        if (!isTargetMain()) {
            return finish({ok: false, error: "WINDOW_NOT_FOUND", walk: pair.walk});
        }
        if (!isClipboardUnchanged()) {
            return finish({ok: false, error: "CLIPBOARD_CHANGED", walk: pair.walk});
        }

        // Attempt 1: Cmd+V directly to target PID (works in background without raising app)
        if (!sendKeyToPid(pid, 9, $.kCGEventFlagMaskCommand)) {
            return finish({ok: false, error: "KEY_EVENT_FAILED", walk: pair.walk});
        }
        delay(0.35);

        if (verifyChange) {
            var afterVal = getStr(pair.ta, "AXValue");
            var sendReadyNow = Boolean(pair.sendBtn && getBool(pair.sendBtn, "AXEnabled") === true);
            var changed = (afterVal !== beforeVal) || (!wasSendReady && sendReadyNow);
            if (!changed) {
                // Attempt 2: make window key inside IDE and trigger Edit -> Paste menu item
                if (!ensureKey()) {
                    return finish({ok: false, error: "WINDOW_NOT_FOUND", walk: pair.walk});
                }
                pair = findPromptAndSend(win);
                if (!pair.ta) {
                    return finish({ok: false, error: "PROMPT_NOT_FOUND", walk: pair.walk});
                }
                if (!focusTextarea() || !isTaFocusedNow()) {
                    return finish({ok: false, error: "PROMPT_FOCUS_FAILED", walk: pair.walk});
                }
                if (!isTargetMain()) {
                    return finish({ok: false, error: "WINDOW_NOT_FOUND", walk: pair.walk});
                }
                if (!isClipboardUnchanged()) {
                    return finish({ok: false, error: "CLIPBOARD_CHANGED", walk: pair.walk});
                }
                var beforeVal2 = getStr(pair.ta, "AXValue");
                var wasSendReady2 = Boolean(pair.sendBtn && getBool(pair.sendBtn, "AXEnabled") === true);
                var pastedViaMenu = pressEditPasteMenu(root);
                if (!pastedViaMenu) {
                    if (!isTaFocusedNow()) {
                        return finish({ok: false, error: "PROMPT_FOCUS_FAILED", walk: pair.walk});
                    }
                    if (!isTargetMain()) {
                        return finish({ok: false, error: "WINDOW_NOT_FOUND", walk: pair.walk});
                    }
                    if (!isClipboardUnchanged()) {
                        return finish({ok: false, error: "CLIPBOARD_CHANGED", walk: pair.walk});
                    }
                    if (!sendKeyToPid(pid, 9, $.kCGEventFlagMaskCommand)) {
                        return finish({ok: false, error: "KEY_EVENT_FAILED", walk: pair.walk});
                    }
                }
                delay(0.35);
                var afterVal2 = getStr(pair.ta, "AXValue");
                var sendReadyNow2 = Boolean(pair.sendBtn && getBool(pair.sendBtn, "AXEnabled") === true);
                if (afterVal2 === beforeVal2 && !(!wasSendReady2 && sendReadyNow2)) {
                    return finish({ok: false, error: "PASTE_NOT_VERIFIED", walk: pair.walk});
                }
            }
        }
    }

    var submittedBy = "none";
    if (doSubmit) {
        // Prefer pressing the paired "Send message" button directly via AXPress (background-safe)
        var btnReady = false;
        for (var t = 0; t < 4; t++) {
            if (t > 0 || !pair.sendBtn) {
                pair = findPromptAndSend(win);
            }
            if (pair.sendBtn && getBool(pair.sendBtn, "AXEnabled") === true) {
                if ($.AXUIElementPerformAction(pair.sendBtn, $("AXPress")) === 0) {
                    submittedBy = "ax_send";
                    btnReady = true;
                    break;
                }
            }
            delay(0.12);
        }
        if (!btnReady) {
            if (ctx.info.winCount > 1 && !ctx.info.isMain) {
                if (!ensureKey()) {
                    return finish({ok: false, error: "WINDOW_NOT_FOUND", walk: pair.walk});
                }
                pair = findPromptAndSend(win);
            }
            if (!pair.ta || !focusTextarea() || !isTaFocusedNow()) {
                return finish({ok: false, error: "SUBMIT_FOCUS_FAILED", walk: pair.walk});
            }
            if (!isTargetMain()) {
                return finish({ok: false, error: "WINDOW_NOT_FOUND", walk: pair.walk});
            }
            if (!sendKeyToPid(pid, 36, submitFlags)) {
                return finish({ok: false, error: "KEY_EVENT_FAILED", walk: pair.walk});
            }
            submittedBy = "pid_key";
        }
    }

    return finish({ok: true, title: winTitle, submitted: submittedBy, walk: pair.walk});
}
'''
        res: dict[str, Any] | None = None
        if mac_ax.is_available():
            try:
                native_res = mac_ax.paste_submit(
                    self.cfg.app_name,
                    target_title,
                    shortcut,
                    do_paste,
                    submit,
                    submit_flags,
                    verify_text_change,
                    timeout_sec=14.0,
                    expected_cc=expected_cc,
                )
                if native_res.get("error") != "UNAVAILABLE":
                    res = native_res
            except Exception as exc:
                log.warning("paste_submit native AX exception (title=%r): %s", target_title, exc)
                return False, str(exc)

        if res is None:
            rc, out, err = self._run_osascript(
                jxa,
                [
                    self.cfg.app_name,
                    target_title,
                    shortcut,
                    "1" if do_paste else "0",
                    "1" if submit else "0",
                    str(submit_flags),
                    "1" if verify_text_change else "0",
                    "" if expected_cc is None else str(expected_cc),
                ],
                lang="JavaScript",
                timeout=18,
            )
            if rc != 0 or not out:
                msg = err or out or "osascript error"
                log.warning("paste_submit JXA failed (rc=%s, title=%r): %s", rc, target_title, msg)
                return False, msg
            try:
                res = json.loads(out)
            except Exception:
                log.warning("paste_submit JXA bad JSON (title=%r): %s", target_title, out[:180])
                return False, out[:180]
        if res.get("ax_manual_err"):
            log.debug("AXManualAccessibility returned err=%s", res.get("ax_manual_err"))
        self._log_walk_truncation("paste_submit", res.get("walk"))
        if not res.get("ok"):
            code = res.get("error")
            log.warning("paste_submit failed (code=%s, title=%r, walk=%s)", code, target_title, res.get("walk"))
            error_map = {
                "NOT_RUNNING": f"{self.cfg.app_name} не запущен.",
                "WINDOW_NOT_FOUND": "Выбранное окно больше не существует или недоступно.",
                "PROMPT_NOT_FOUND": "Поле ввода чата не найдено в выбранном окне.",
                "PROMPT_FOCUS_FAILED": "Не удалось сфокусировать поле ввода чата.",
                "PASTE_NOT_VERIFIED": "Не удалось подтвердить вставку текста в поле ввода.",
                "SUBMIT_FOCUS_FAILED": "Не удалось сфокусировать поле ввода для отправки.",
                "KEY_EVENT_FAILED": "Не удалось создать событие клавиатуры macOS.",
                "CLIPBOARD_CHANGED": "Буфер обмена изменился до вставки — вставка отменена.",
                "TIMEOUT": "Таймаут Accessibility при обращении к окну IDE.",
            }
            return False, error_map.get(code, str(code or "Ошибка вставки"))
        return True, str(res.get("title") or target_title)

    def _resolve_target_for_action(
        self, target_title: str | None, target_index: int | None
    ) -> tuple[IDEWindow | None, str | None]:
        windows = self.list_windows_sync()
        if not windows:
            return None, f"Приложение {self.cfg.app_name} не запущено или нет открытых окон."
        target = self.resolve_target_window(windows, target_title, target_index)
        if not target:
            return None, "Не найдено подходящее окно Antigravity IDE."
        return target, None

    def _paste_text_sync(
        self,
        text: str,
        target_title: str | None,
        target_index: int | None,
        submit: bool,
        focus_shortcut: str | None,
        submit_key: str | None = None,
    ) -> tuple[bool, str]:
        target, err = self._resolve_target_for_action(target_title, target_index)
        if err or not target:
            return False, err or "Окно не найдено."

        prev_clip = self._get_clipboard_text() if self.cfg.restore_clipboard else None
        did_modify_clip = False
        expected_cc: int | None = None
        try:
            clip_ok, expected_cc = self._set_clipboard_text_with_cc(text)
            if not clip_ok:
                return False, "Не удалось скопировать текст в буфер обмена."
            did_modify_clip = True

            ok, info = self._run_paste_submit_jxa(
                target_title=target.title,
                focus_shortcut=focus_shortcut,
                do_paste=True,
                submit=submit,
                submit_key=submit_key,
                verify_text_change=True,
                expected_cc=expected_cc,
            )
            if not ok:
                return False, f"Ошибка вставки в {self.cfg.app_name}: {info}"
            return True, info
        finally:
            if did_modify_clip and prev_clip is not None:
                # Give Electron time to finish reading the clipboard before restoring
                time.sleep(0.25)
                self._restore_clipboard_if_unchanged(prev_clip, expected_cc)

    async def paste_text_to_prompt(
        self,
        text: str,
        target_title: str | None = None,
        target_index: int | None = None,
        submit: bool = True,
        focus_shortcut: str | None = None,
        submit_key: str | None = None,
    ) -> tuple[bool, str]:
        async with self.gui_lock:
            return await asyncio.to_thread(
                self._paste_text_sync,
                text,
                target_title,
                target_index,
                submit,
                focus_shortcut if focus_shortcut is not None else self.cfg.focus_chat_shortcut,
                submit_key,
            )

    def _paste_file_sync(
        self,
        file_path: Path,
        caption: str,
        target_title: str | None,
        target_index: int | None,
        submit: bool,
        focus_shortcut: str | None,
        submit_key: str | None = None,
    ) -> tuple[bool, str]:
        target, err = self._resolve_target_for_action(target_title, target_index)
        if err or not target:
            return False, err or "Окно не найдено."

        prev_clip = self._get_clipboard_text() if self.cfg.restore_clipboard else None
        did_modify_clip = False
        expected_cc: int | None = None
        try:
            file_ok, expected_cc = self._set_clipboard_file_with_cc(file_path)
            win_info = target.title

            if file_ok:
                did_modify_clip = True
                ok, info = self._run_paste_submit_jxa(
                    target_title=target.title,
                    focus_shortcut=focus_shortcut,
                    do_paste=True,
                    submit=False,
                    submit_key=submit_key,
                    verify_text_change=False,
                    expected_cc=expected_cc,
                )
                if ok:
                    win_info = info
                else:
                    file_ok = False
                    log.warning("File paste failed, falling back to path text: %s", info)

            if not file_ok:
                # Fallback: insert the saved absolute file path so Antigravity can read it
                fallback_text = f"Файл вложения: {file_path}"
                if caption:
                    fallback_text += f"\n{caption}"
                clip_ok, expected_cc = self._set_clipboard_text_with_cc(fallback_text)
                if not clip_ok:
                    return False, "Не удалось скопировать путь к файлу в буфер обмена."
                did_modify_clip = True
                ok, info = self._run_paste_submit_jxa(
                    target_title=target.title,
                    focus_shortcut=focus_shortcut,
                    do_paste=True,
                    submit=submit,
                    submit_key=submit_key,
                    verify_text_change=True,
                    expected_cc=expected_cc,
                )
                if not ok:
                    return False, f"Ошибка вставки файла/пути: {info}"
                return True, f"{info} (вставлен путь к файлу)"

            # If file pasted directly, now optionally paste caption text and submit
            if caption:
                time.sleep(0.35)
                clip_ok, expected_cc = self._set_clipboard_text_with_cc(caption)
                if not clip_ok:
                    return False, "Файл вставлен, но не удалось скопировать подпись в буфер обмена."
                did_modify_clip = True
                ok, info = self._run_paste_submit_jxa(
                    target_title=target.title,
                    focus_shortcut="none",
                    do_paste=True,
                    submit=submit,
                    submit_key=submit_key,
                    verify_text_change=True,
                    expected_cc=expected_cc,
                )
                if not ok:
                    return False, f"Файл вставлен, но ошибка вставки подписи: {info}"
                win_info = info
            elif submit:
                time.sleep(0.35)
                ok, info = self._run_paste_submit_jxa(
                    target_title=target.title,
                    focus_shortcut="none",
                    do_paste=False,
                    submit=True,
                    submit_key=submit_key,
                    verify_text_change=False,
                )
                if not ok:
                    return False, f"Файл вставлен, но ошибка отправки: {info}"
                win_info = info

            return True, win_info
        finally:
            if did_modify_clip and prev_clip is not None:
                time.sleep(0.25)
                self._restore_clipboard_if_unchanged(prev_clip, expected_cc)

    async def paste_file_to_prompt(
        self,
        file_path: Path,
        caption: str = "",
        target_title: str | None = None,
        target_index: int | None = None,
        submit: bool = True,
        focus_shortcut: str | None = None,
        submit_key: str | None = None,
    ) -> tuple[bool, str]:
        async with self.gui_lock:
            return await asyncio.to_thread(
                self._paste_file_sync,
                file_path,
                caption,
                target_title,
                target_index,
                submit,
                focus_shortcut if focus_shortcut is not None else self.cfg.focus_chat_shortcut,
                submit_key,
            )

    def _send_escape_sync(self, target_title: str | None, target_index: int | None) -> tuple[bool, str]:
        target, err = self._resolve_target_for_action(target_title, target_index)
        if err or not target:
            return False, err or "Окно не найдено."

        jxa = _JXA_COMMON + r'''
function run(argv) {
    var appName = argv[0];
    var wantTitle = argv[1] || "";
    var app = findRunningApp(appName);
    if (!app) return JSON.stringify({ok: false, error: "NOT_RUNNING"});
    var pid = getAppPid(app);
    var root = $.AXUIElementCreateApplication(pid);
    var ctx = ensureTargetWindow(root, app, pid, wantTitle, true, false);
    if (!ctx.info) return JSON.stringify({ok: false, error: "WINDOW_NOT_FOUND"});
    if (ctx.info.winCount > 1 && !ctx.info.isMain) {
        ensureTargetWindow(root, app, pid, ctx.info.title || wantTitle, true, true);
        delay(0.1);
    }
    var sent = sendKeyToPid(pid, 53, 0);
    if (!ctx.wasActive) {
        delay(0.05);
        restoreFrontApp(ctx.prevApp, pid);
    }
    if (!sent) return JSON.stringify({ok: false, error: "KEY_EVENT_FAILED"});
    return JSON.stringify({ok: true, title: ctx.info.title || wantTitle});
}
'''
        res: dict[str, Any] | None = None
        if mac_ax.is_available():
            try:
                native_res = mac_ax.send_escape(self.cfg.app_name, target.title)
                if native_res.get("error") != "UNAVAILABLE":
                    res = native_res
            except Exception as exc:
                log.warning("send_escape native AX exception (title=%r): %s", target.title, exc)
                return False, str(exc)

        if res is None:
            rc, out, jerr = self._run_osascript(
                jxa, [self.cfg.app_name, target.title], lang="JavaScript", timeout=10
            )
            if rc != 0 or not out:
                return False, jerr or out or "osascript error"
            try:
                res = json.loads(out)
            except Exception:
                return False, out[:160]
        if not res.get("ok"):
            return False, str(res.get("error") or "Ошибка отправки Escape")
        return True, str(res.get("title") or target.title)

    async def send_escape(
        self, target_title: str | None = None, target_index: int | None = None
    ) -> tuple[bool, str]:
        async with self.gui_lock:
            return await asyncio.to_thread(self._send_escape_sync, target_title, target_index)

    def _press_changes_button_sync(
        self,
        action: str,  # "accept" | "reject"
        target_title: str | None,
        target_index: int | None,
    ) -> tuple[bool, str]:
        """Find and press 'Accept all' or 'Reject all' strictly via AXPress on interactive roles."""
        target, err = self._resolve_target_for_action(target_title, target_index)
        if err or not target:
            return False, err or "Окно не найдено."

        label_regex = r"^accept\s+all$" if action == "accept" else r"^reject\s+all$"
        display_btn = "Accept all" if action == "accept" else "Reject all"

        jxa = _JXA_COMMON + r'''
function isInteractiveChangesRole(el, role) {
    if (role === "AXButton" || role === "AXMenuItem") return true;
    if (role === "AXGroup" && hasAction(el, "AXPress")) return true;
    return false;
}

function run(argv) {
    var appName = argv[0];
    var pattern = new RegExp(argv[1], "i");
    var wantTitle = argv[2] || "";

    var app = findRunningApp(appName);
    if (!app) return JSON.stringify({ok: false, error: "NOT_RUNNING"});
    var pid = getAppPid(app);
    var root = $.AXUIElementCreateApplication(pid);
    var axManual = enableManualAccessibility(root);

    var ctx = ensureTargetWindow(root, app, pid, wantTitle, true, false);
    if (!ctx.info) {
        return JSON.stringify({ok: false, error: "NO_WINDOWS", ax_manual_err: axManual.err});
    }

    var matches = [];
    var stats = walkAX(ctx.info.win, {maxDepth: 80, maxNodes: 25000}, function(el) {
        var role = getStr(el, "AXRole");
        if (!isInteractiveChangesRole(el, role)) return true;
        var title = getStr(el, "AXTitle").trim();
        var desc = getStr(el, "AXDescription").trim();
        var hit = (title && pattern.test(title)) || (desc && pattern.test(desc));
        if (hit) {
            matches.push({el: el, role: role, label: title || desc});
        }
        return true;
    });

    if (matches.length === 0) {
        if (!ctx.wasActive) restoreFrontApp(ctx.prevApp, pid);
        return JSON.stringify({ok: false, error: "NOT_FOUND", ax_manual_err: axManual.err, walk: stats});
    }

    matches.sort(function(a, b) {
        var rank = function(r) {
            if (r === "AXButton") return 0;
            if (r === "AXMenuItem") return 1;
            return 2;
        };
        return rank(a.role) - rank(b.role);
    });

    for (var m = 0; m < matches.length; m++) {
        var cand = matches[m].el;
        if ($.AXUIElementPerformAction(cand, $("AXPress")) === 0) {
            if (!ctx.wasActive) restoreFrontApp(ctx.prevApp, pid);
            return JSON.stringify({ok: true, via: "AXPress", role: matches[m].role, label: matches[m].label, ax_manual_err: axManual.err, walk: stats});
        }
        var par = getEl(cand, "AXParent");
        if (par) {
            var prole = getStr(par, "AXRole");
            if (isInteractiveChangesRole(par, prole) && $.AXUIElementPerformAction(par, $("AXPress")) === 0) {
                if (!ctx.wasActive) restoreFrontApp(ctx.prevApp, pid);
                return JSON.stringify({ok: true, via: "AXPress_parent", role: prole, label: matches[m].label, ax_manual_err: axManual.err, walk: stats});
            }
        }
    }

    if (!ctx.wasActive) restoreFrontApp(ctx.prevApp, pid);
    return JSON.stringify({ok: false, error: "PRESS_FAILED", matched: matches.length, ax_manual_err: axManual.err, walk: stats});
}
'''
        res: dict[str, Any] | None = None
        if mac_ax.is_available():
            try:
                native_res = mac_ax.press_changes_button(
                    self.cfg.app_name, label_regex, target.title, timeout_sec=10.0
                )
                if native_res.get("error") != "UNAVAILABLE":
                    res = native_res
            except Exception as exc:
                log.warning("press_changes_button native AX exception (title=%r): %s", target.title, exc)
                return False, f"Ошибка Accessibility: {exc}"

        if res is None:
            rc, out, jerr = self._run_osascript(
                jxa,
                [self.cfg.app_name, label_regex, target.title],
                lang="JavaScript",
                timeout=15,
            )
            if rc != 0 or not out:
                return False, f"Ошибка Accessibility: {jerr or out}"
            try:
                res = json.loads(out)
            except Exception:
                return False, f"Ошибка ответа Accessibility: {out[:160]}"
        if res.get("ax_manual_err"):
            log.debug("AXManualAccessibility returned err=%s", res.get("ax_manual_err"))
        self._log_walk_truncation("press_changes_button", res.get("walk"))
        if res.get("ok"):
            return True, f"{display_btn} нажато в «{target.title}»"
        code = res.get("error")
        if code == "NOT_RUNNING":
            return False, f"{self.cfg.app_name} не запущен."
        if code == "NO_WINDOWS":
            return False, "Не найдено открытых окон Antigravity IDE."
        if code == "TIMEOUT":
            return False, f"Таймаут Accessibility при поиске кнопки «{display_btn}»."
        if code == "PRESS_FAILED":
            return False, f"Кнопка «{display_btn}» найдена, но AXPress не сработал в окне «{target.title}»."
        return False, f"Кнопка «{display_btn}» не найдена в окне «{target.title}»."

    async def press_changes_button(
        self,
        action: str,
        target_title: str | None = None,
        target_index: int | None = None,
    ) -> tuple[bool, str]:
        async with self.gui_lock:
            return await asyncio.to_thread(
                self._press_changes_button_sync, action, target_title, target_index
            )

    def _read_chat_state_sync(self, target_title: str | None) -> dict[str, Any]:
        """Read live Antigravity IDE chat state without stealing focus or switching Spaces."""
        jxa = _JXA_COMMON + r'''
function run(argv) {
    var appName = argv[0];
    var wantTitle = argv[1] || "";
    var app = findRunningApp(appName);
    if (!app) return JSON.stringify({ok: false, reason: "not_running"});
    var pid = getAppPid(app);
    var root = $.AXUIElementCreateApplication(pid);
    var axManual = enableManualAccessibility(root);

    var info = findAXWindowDirect(root, wantTitle);
    if (!info) {
        return JSON.stringify({ok: false, window_title: wantTitle, reason: "unavailable", ax_manual_err: axManual.err});
    }
    var targetWin = info.win;

    var state = {
        ok: true,
        window_title: info.title || getStr(targetWin, "AXTitle"),
        minimized: info.minimized,
        conversation: "",
        model: "",
        permission_mode: "",
        status_pulse: "",
        has_accept_all: false,
        is_running: false,
        has_review: false,
        has_undo: false,
        has_fork: false,
        ax_manual_err: axManual.err,
    };
    var stats = walkAX(targetWin, {maxDepth: 80, maxNodes: 20000}, function(el) {
        var role = getStr(el, "AXRole");
        if (role === "AXButton" || role === "AXPopUpButton" || role === "AXMenuButton" || role === "AXToggleButton") {
            var lbl = (getStr(el, "AXTitle") || getStr(el, "AXDescription") || getStr(el, "AXValue")).replace(/\s+/g, " ").trim();
            if (lbl) {
                if (!state.conversation && /^Conversation:\s*/i.test(lbl)) {
                    state.conversation = lbl.replace(/^Conversation:\s*/i, "");
                } else if (!state.model && /^Select model,\s*current:\s*/i.test(lbl)) {
                    state.model = lbl.replace(/^Select model,\s*current:\s*/i, "");
                } else if (!state.permission_mode && /^Agent permissions preset selector,\s*current:\s*/i.test(lbl)) {
                    state.permission_mode = lbl.replace(/^Agent permissions preset selector,\s*current:\s*/i, "");
                } else if (!state.status_pulse && /^pulse AGY/i.test(lbl)) {
                    state.status_pulse = lbl;
                } else if (/^accept\s+all$/i.test(lbl)) {
                    state.has_accept_all = true;
                } else if (/^(stop|cancel)(\s+generation|\s+response|\s+streaming)?$/i.test(lbl)) {
                    state.is_running = true;
                } else if (/^Review$/i.test(lbl)) {
                    state.has_review = true;
                } else if (/^Undo to this point$/i.test(lbl)) {
                    state.has_undo = true;
                } else if (/^Fork Conversation$/i.test(lbl)) {
                    state.has_fork = true;
                }
            }
        }
        return true;
    });
    state.walk = stats;
    return JSON.stringify(state);
}
'''
        data: dict[str, Any] | None = None
        if mac_ax.is_available():
            try:
                native_data = mac_ax.read_chat_state(
                    self.cfg.app_name, target_title or "", timeout_sec=8.0
                )
                if native_data.get("reason") != "unavailable" or native_data.get("window_title") == (target_title or ""):
                    data = native_data
                if data is not None and data.get("reason") == "timeout":
                    log.warning("read_chat_state native AX timed out (title=%r)", target_title)
            except Exception as exc:
                log.warning("read_chat_state native AX exception (title=%r): %s; falling back to JXA", target_title, exc)
                data = None

        if data is None:
            rc, out, err = self._run_osascript(
                jxa, [self.cfg.app_name, target_title or ""], lang="JavaScript", timeout=10
            )
            if rc != 0 or not out:
                log.warning("read_chat_state failed (rc=%s, title=%r): %s", rc, target_title, err or out)
                return {"ok": False, "reason": "osascript_error"}
            try:
                data = json.loads(out)
            except Exception as exc:
                log.warning("read_chat_state JSON parse failed (title=%r): %s", target_title, exc)
                return {"ok": False, "reason": "bad_json"}
        if data.get("ax_manual_err"):
            log.debug("AXManualAccessibility returned err=%s", data.get("ax_manual_err"))
        self._log_walk_truncation("read_chat_state", data.pop("walk", None))
        data.pop("ax_manual_err", None)
        return data

    async def read_chat_state(self, target_title: str | None = None) -> dict[str, Any]:
        async with self.gui_lock:
            return await asyncio.to_thread(self._read_chat_state_sync, target_title)

    def read_workspace_last_conversations_sync(self) -> dict[str, str]:
        """Map normalized project folder path -> latest lastConversationId from IDE workspaceStorage."""
        ws_root = self.cfg.storage_json.parent.parent / "workspaceStorage"
        if not ws_root.is_dir():
            self._ws_conv_cache.clear()
            return {}
        best: dict[str, tuple[int, str]] = {}
        try:
            entries = list(ws_root.iterdir())
        except OSError as exc:
            log.debug("Failed listing workspaceStorage %s: %s", ws_root, exc)
            return {}
        seen_keys: set[str] = set()
        for ws in entries:
            wj = ws / "workspace.json"
            sdb = ws / "state.vscdb"
            wal = ws / "state.vscdb-wal"
            if not wj.is_file() or not sdb.is_file():
                continue
            try:
                sdb_st = sdb.stat()
                wj_st = wj.stat()
                wal_st = wal.stat() if wal.exists() else None
                wal_mtime_ns = wal_st.st_mtime_ns if wal_st is not None else 0
                wal_size = wal_st.st_size if wal_st is not None else 0
                cache_key = (
                    sdb_st.st_mtime_ns,
                    sdb_st.st_size,
                    wal_mtime_ns,
                    wal_size,
                    wj_st.st_mtime_ns,
                    wj_st.st_size,
                )
                mtime_ns = max(sdb_st.st_mtime_ns, wal_mtime_ns)
            except OSError as exc:
                log.debug("Skipping workspace entry %s: %s", ws, exc)
                continue

            sdb_key = str(sdb)
            seen_keys.add(sdb_key)
            cached = self._ws_conv_cache.get(sdb_key)
            if cached is not None and cached[0] == cache_key:
                folder_path_c, cached_mtime_ns, lcid_c = cached[1], cached[2], cached[3]
                if folder_path_c and lcid_c:
                    prev = best.get(folder_path_c)
                    if prev is None or cached_mtime_ns > prev[0]:
                        best[folder_path_c] = (cached_mtime_ns, lcid_c)
                continue

            try:
                folder_uri = json.loads(wj.read_text(encoding="utf-8")).get("folder")
                raw_path = _file_uri_to_path(folder_uri)
                resolved = _safe_resolve_path(raw_path) if raw_path else None
                folder_path = str(resolved) if resolved is not None else None
            except Exception as exc:
                log.debug("Skipping workspace entry %s: %s", ws, exc)
                self._ws_conv_cache[sdb_key] = (cache_key, None, 0, "")
                continue
            if not folder_path:
                self._ws_conv_cache[sdb_key] = (cache_key, None, 0, "")
                continue

            try:
                conn = sqlite3.connect(f"{sdb.as_uri()}?mode=ro", uri=True, timeout=1.5)
                try:
                    row = conn.execute(
                        "SELECT value FROM ItemTable WHERE key='google.google-antigravity'"
                    ).fetchone()
                finally:
                    conn.close()
            except sqlite3.Error as exc:
                log.debug("Failed reading state.vscdb %s: %s", sdb, exc)
                continue
            except Exception as exc:
                log.debug("Failed reading state.vscdb %s: %s", sdb, exc)
                self._ws_conv_cache[sdb_key] = (cache_key, None, 0, "")
                continue

            lcid = ""
            if row and row[0]:
                try:
                    data = json.loads(row[0])
                    if isinstance(data, dict):
                        cand_id = str(data.get("lastConversationId") or "").strip()
                        if _SAFE_CONVERSATION_ID_RE.fullmatch(cand_id):
                            lcid = cand_id
                        elif cand_id:
                            log.warning(
                                "Ignoring unsafe lastConversationId in %s: %r", sdb, cand_id[:64]
                            )
                except Exception as exc:
                    log.debug("Failed parsing state.vscdb JSON %s: %s", sdb, exc)

            self._ws_conv_cache[sdb_key] = (cache_key, folder_path, mtime_ns, lcid)
            if not lcid:
                continue
            prev = best.get(folder_path)
            if prev is None or mtime_ns > prev[0]:
                best[folder_path] = (mtime_ns, lcid)

        for stale in list(self._ws_conv_cache.keys()):
            if stale not in seen_keys:
                self._ws_conv_cache.pop(stale, None)
        return {k: v[1] for k, v in best.items()}

    async def read_workspace_last_conversations(self) -> dict[str, str]:
        return await asyncio.to_thread(self.read_workspace_last_conversations_sync)

    def _switch_to_conversation_sync(
        self,
        target_title: str | None,
        target_index: int | None,
        conv_title: str,
        project_name: str | None = None,
    ) -> tuple[bool, str]:
        """Ensure the requested conversation is open in the target IDE window.

        Checks the live AX active conversation first (opening the chat panel if hidden),
        then matches an expanded sidebar AXLink, and finally falls back to the
        "Search Conversations" popover (matching AXMenuItem by title + project name,
        and filtering via the search AXComboBox if the chat isn't in the recent list).
        """
        want_conv = " ".join((conv_title or "").split()).strip()
        if not want_conv:
            return False, "Не указано название чата."
        target, err = self._resolve_target_for_action(target_title, target_index)
        if err or not target:
            return False, err or "Окно не найдено."

        proj = (project_name or target.project_name or "").strip()

        jxa = _JXA_COMMON + r'''
function collectStaticTexts(rootEl, maxNodes) {
    var texts = [];
    var seen = 0;
    var stack = [rootEl];
    while (stack.length > 0 && seen < (maxNodes || 40)) {
        var el = stack.pop();
        seen++;
        var role = getStr(el, "AXRole");
        if (role === "AXStaticText") {
            var v = (getStr(el, "AXValue") || getStr(el, "AXTitle") || getStr(el, "AXDescription")).replace(/\s+/g, " ").trim();
            if (v) texts.push(v.toLowerCase());
        }
        var kids = getArr(el, "AXChildren");
        if (kids) {
            for (var i = kids.count - 1; i >= 0; i--) {
                stack.push(kids.objectAtIndex(i));
            }
        }
    }
    return texts;
}

function isSearchConvPlaceholder(ph) {
    if (!ph || ph.length > 512) return false;
    var low = ph.toLowerCase();
    var i = low.indexOf("search");
    return i !== -1 && low.indexOf("conversation", i + 6) !== -1;
}

function titleHasProject(title, projLow) {
    if (!title || !projLow) return false;
    var t = String(title).trim();
    var parts = [t];
    var seps = [" — ", " - "];
    for (var s = 0; s < seps.length; s++) {
        if (t.indexOf(seps[s]) !== -1) {
            parts = t.split(seps[s]);
            break;
        }
    }
    for (var i = 0; i < parts.length; i++) {
        if (parts[i].trim().toLowerCase() === projLow) return true;
    }
    return false;
}

function findConversationControls(win) {
    var out = {curConv: "", links: [], searchBtn: null, combo: null, walk: null};
    out.walk = walkAX(win, {maxDepth: 80, maxNodes: 25000}, function(el) {
        var role = getStr(el, "AXRole");
        if (role === "AXButton" || role === "AXPopUpButton") {
            var blbl = (getStr(el, "AXTitle") || getStr(el, "AXDescription") || getStr(el, "AXValue")).replace(/\s+/g, " ").trim();
            if (!out.curConv && /^Conversation:\s*/i.test(blbl)) {
                out.curConv = blbl.replace(/^Conversation:\s*/i, "").trim();
            } else if (!out.searchBtn && /^Search Conversations$/i.test(blbl)) {
                out.searchBtn = el;
            }
        } else if (role === "AXLink") {
            var llbl = (getStr(el, "AXTitle") || getStr(el, "AXDescription") || getStr(el, "AXValue")).replace(/\s+/g, " ").trim();
            if (llbl) out.links.push({el: el, label: llbl});
        } else if (!out.combo && (role === "AXComboBox" || role === "AXTextField")) {
            var ph = getStr(el, "AXPlaceholderValue");
            if (isSearchConvPlaceholder(ph)) {
                out.combo = el;
            }
        }
        return true;
    });
    return out;
}

function findMatchingMenuItem(win, wantLow, projLow) {
    var best = null;
    var bestScore = 0;
    var menuSeps = [" — ", " - ", " · ", " | ", " / "];
    walkAX(win, {maxDepth: 80, maxNodes: 25000}, function(el) {
        if (getStr(el, "AXRole") !== "AXMenuItem") return true;
        var lbl = (getStr(el, "AXTitle") || getStr(el, "AXDescription") || getStr(el, "AXValue")).replace(/\s+/g, " ").trim();
        var lblLow = lbl.toLowerCase();
        var texts = collectStaticTexts(el, 32);

        var exactText = false;
        var projExact = false;
        for (var i = 0; i < texts.length; i++) {
            if (texts[i] === wantLow) exactText = true;
            if (projLow && texts[i] === projLow) projExact = true;
        }
        var prefixMatch = (lblLow === wantLow) || (lblLow.indexOf(wantLow + " ") === 0);
        if (!exactText && !prefixMatch) return true;

        var projMatch = false;
        if (projLow) {
            projMatch = projExact;
            if (!projMatch) {
                for (var s = 0; s < menuSeps.length; s++) {
                    var suf = menuSeps[s] + projLow;
                    if (lblLow.length >= suf.length && lblLow.slice(-suf.length) === suf) {
                        projMatch = true;
                        break;
                    }
                }
            }
            if (!projMatch && lblLow.length > projLow.length && lblLow.slice(-projLow.length - 1) === (" " + projLow)) {
                projMatch = true;
            }
        }

        var score = 0;
        if (exactText && projMatch) score = 4;
        else if (exactText && !projLow) score = 3;
        else if (prefixMatch && projMatch) score = 2;
        else if (prefixMatch && !projLow) score = 1;

        if (score > bestScore && hasAction(el, "AXPress")) {
            bestScore = score;
            best = {el: el, label: lbl, score: score};
        }
        return true;
    });
    return best;
}

function run(argv) {
    var appName = argv[0];
    var wantTitle = argv[1] || "";
    var wantConv = argv[2] || "";
    var projName = (argv[3] || "").trim();
    var doPasteFilter = argv[4] === "1";
    var expectedCcRaw = argv[5] || "";
    var hasExpectedCc = expectedCcRaw !== "";
    var expectedCc = hasExpectedCc ? Number(expectedCcRaw) : NaN;
    var wantLow = wantConv.toLowerCase();
    var projLow = projName.toLowerCase();

    var app = findRunningApp(appName);
    if (!app) return JSON.stringify({ok: false, error: "NOT_RUNNING"});
    var pid = getAppPid(app);
    var root = $.AXUIElementCreateApplication(pid);
    var axManual = enableManualAccessibility(root);

    var ctx = ensureTargetWindow(root, app, pid, wantTitle, true, false);
    if (!ctx.info) {
        return JSON.stringify({ok: false, error: "NO_WINDOWS", ax_manual_err: axManual.err});
    }
    var win = ctx.info.win;
    var winTitle = ctx.info.title || wantTitle;
    var initialHasProj = titleHasProject(winTitle, projLow);

    var ensureKey = function() {
        var ctx2 = ensureTargetWindow(root, app, pid, winTitle, true, true);
        if (!ctx2.info) return false;
        win = ctx2.info.win;
        ctx.info = ctx2.info;
        delay(0.12);
        if (ctx2.info.winCount > 1) {
            ctx2.info.isMain = getBool(win, "AXMain") === true;
            if (!ctx2.info.isMain) return false;
        }
        return true;
    };

    var isClipboardUnchanged = function() {
        if (!hasExpectedCc) return true;
        return Number($.NSPasteboard.generalPasteboard.changeCount) === expectedCc;
    };

    var finish = function(obj) {
        obj.ax_manual_err = axManual.err;
        if (!ctx.wasActive) restoreFrontApp(ctx.prevApp, pid);
        return JSON.stringify(obj);
    };

    var controls = findConversationControls(win);

    // If the chat panel is closed (no Conversation: button and no Search button), open it with Cmd+L.
    if (!controls.curConv && !controls.searchBtn && controls.links.length === 0) {
        if (ctx.info.winCount > 1 && !ctx.info.isMain) {
            if (!ensureKey()) {
                return finish({ok: false, error: "WINDOW_NOT_FOUND", walk: controls.walk});
            }
        }
        sendKeyToPid(pid, 37, $.kCGEventFlagMaskCommand);
        for (var o = 0; o < 4; o++) {
            delay(0.25);
            controls = findConversationControls(win);
            if (controls.curConv || controls.searchBtn || controls.links.length > 0) break;
        }
        if (!controls.curConv && !controls.searchBtn && controls.links.length === 0) {
            if (ctx.info.winCount > 1 && !ctx.info.isMain) {
                if (!ensureKey()) {
                    return finish({ok: false, error: "WINDOW_NOT_FOUND", walk: controls.walk});
                }
            }
            sendKeyToPid(pid, 37, $.kCGEventFlagMaskCommand);
            for (var o2 = 0; o2 < 4; o2++) {
                delay(0.25);
                controls = findConversationControls(win);
                if (controls.curConv || controls.searchBtn || controls.links.length > 0) break;
            }
        }
    }

    if (controls.curConv && controls.curConv.toLowerCase() === wantLow) {
        return finish({ok: true, status: "already_active", title: controls.curConv, walk: controls.walk});
    }

    var verifySwitch = function(method) {
        var activeAfter = "";
        for (var attempt = 0; attempt < 8; attempt++) {
            delay(0.2);
            activeAfter = readActiveConversation(win).conversation;
            if (activeAfter && activeAfter.toLowerCase() === wantLow) {
                var curTitle = getStr(win, "AXTitle").trim();
                if (projLow && initialHasProj && curTitle && !titleHasProject(curTitle, projLow)) {
                    return finish({ok: false, error: "SWITCH_NOT_VERIFIED", current: activeAfter, walk: controls.walk});
                }
                delay(0.15);
                return finish({ok: true, status: method, title: activeAfter, walk: controls.walk});
            }
        }
        return finish({ok: false, error: "SWITCH_NOT_VERIFIED", current: activeAfter, walk: controls.walk});
    };

    // Strategy 1: expanded sidebar AXLink
    var linkMatch = null;
    for (var i = 0; i < controls.links.length; i++) {
        if (controls.links[i].label.toLowerCase() === wantLow) { linkMatch = controls.links[i]; break; }
    }
    if (linkMatch) {
        if ($.AXUIElementPerformAction(linkMatch.el, $("AXPress")) === 0) {
            return verifySwitch("switched_link");
        }
    }

    // Strategy 2: Search Conversations popover (AXMenuItem matching title + project)
    if (!controls.searchBtn) {
        return finish({ok: false, error: "CONV_NOT_FOUND", current: controls.curConv, walk: controls.walk});
    }
    if ($.AXUIElementPerformAction(controls.searchBtn, $("AXPress")) !== 0) {
        return finish({ok: false, error: "SEARCH_OPEN_FAILED", current: controls.curConv, walk: controls.walk});
    }
    delay(0.45);

    var itemMatch = findMatchingMenuItem(win, wantLow, projLow);
    if (!itemMatch && doPasteFilter) {
        var afterOpen = findConversationControls(win);
        if (afterOpen.combo) {
            if (ctx.info.winCount > 1 && !ctx.info.isMain) {
                if (!ensureKey()) {
                    return finish({ok: false, error: "WINDOW_NOT_FOUND", walk: afterOpen.walk});
                }
            }
            var combo = afterOpen.combo;
            try { $.AXUIElementSetAttributeValue(combo, $("AXFocused"), $(true)); } catch (e) {}
            delay(0.1);
            var curFocus = getEl(root, "AXFocusedUIElement");
            if (!isSameElement(curFocus, combo)) {
                try { $.AXUIElementPerformAction(combo, $("AXPress")); } catch (e) {}
                delay(0.08);
                try { $.AXUIElementSetAttributeValue(combo, $("AXFocused"), $(true)); } catch (e) {}
                delay(0.1);
                curFocus = getEl(root, "AXFocusedUIElement");
            }
            if (!isSameElement(curFocus, combo)) {
                return finish({ok: false, error: "FOCUS_FAILED", walk: afterOpen.walk});
            }
            if (ctx.info.winCount > 1 && getBool(win, "AXMain") !== true) {
                return finish({ok: false, error: "WINDOW_NOT_FOUND", walk: afterOpen.walk});
            }
            if (!isClipboardUnchanged()) {
                return finish({ok: false, error: "CLIPBOARD_CHANGED", walk: afterOpen.walk});
            }
            sendKeyToPid(pid, 9, $.kCGEventFlagMaskCommand);
            delay(0.45);
            itemMatch = findMatchingMenuItem(win, wantLow, projLow);
        }
    }

    if (!itemMatch) {
        sendKeyToPid(pid, 53, 0);
        delay(0.1);
        return finish({ok: false, error: "CONV_NOT_FOUND", current: controls.curConv, walk: controls.walk});
    }
    if ($.AXUIElementPerformAction(itemMatch.el, $("AXPress")) !== 0) {
        sendKeyToPid(pid, 53, 0);
        delay(0.1);
        return finish({ok: false, error: "PRESS_FAILED", walk: controls.walk});
    }
    return verifySwitch("switched_search");
}
'''
        def _invoke(do_paste_filter: bool, expected_cc: int | None = None) -> tuple[dict[str, Any] | None, str]:
            if mac_ax.is_available():
                try:
                    native_res = mac_ax.switch_to_conversation(
                        self.cfg.app_name,
                        target.title,
                        want_conv,
                        proj,
                        do_paste_filter,
                        timeout_sec=16.0,
                        expected_cc=expected_cc,
                    )
                    if native_res.get("error") != "UNAVAILABLE":
                        return native_res, ""
                except Exception as exc:
                    log.warning("switch_to_conversation native AX exception: %s", exc)
                    return None, str(exc)
            rc, out, jerr = self._run_osascript(
                jxa,
                [
                    self.cfg.app_name,
                    target.title,
                    want_conv,
                    proj,
                    "1" if do_paste_filter else "0",
                    "" if expected_cc is None else str(expected_cc),
                ],
                lang="JavaScript",
                timeout=20,
            )
            if rc != 0 or not out:
                return None, jerr or out or "osascript error"
            try:
                return json.loads(out), ""
            except Exception:
                return None, out[:160]

        # First try without touching clipboard (works for all recent chats).
        parsed_res, err_msg = _invoke(False)

        # Retry once with clipboard-paste filtering if the chat wasn't in the initial list.
        if parsed_res and not parsed_res.get("ok") and parsed_res.get("error") == "CONV_NOT_FOUND":
            prev_clip = self._get_clipboard_text() if self.cfg.restore_clipboard else None
            did_modify_clip = False
            expected_cc: int | None = None
            try:
                clip_ok, expected_cc = self._set_clipboard_text_with_cc(want_conv)
                if clip_ok:
                    did_modify_clip = True
                    parsed_res2, err_msg2 = _invoke(True, expected_cc=expected_cc)
                    if parsed_res2 is not None:
                        parsed_res, err_msg = parsed_res2, err_msg2
            finally:
                if did_modify_clip and prev_clip is not None:
                    time.sleep(0.2)
                    self._restore_clipboard_if_unchanged(prev_clip, expected_cc)

        if parsed_res is None:
            log.warning("switch_to_conversation failed (title=%r, conv=%r): %s", target.title, want_conv, err_msg)
            return False, err_msg or "osascript error"
        res = parsed_res
        if res.get("ax_manual_err"):
            log.debug("AXManualAccessibility returned err=%s", res.get("ax_manual_err"))
        self._log_walk_truncation("switch_to_conversation", res.get("walk"))
        if not res.get("ok"):
            code = res.get("error")
            log.warning("switch_to_conversation error=%s (title=%r, conv=%r)", code, target.title, want_conv)
            if code == "SWITCH_NOT_VERIFIED":
                cur = res.get("current") or "неизвестно"
                return False, f"Переключение чата не подтверждено (активен: {cur})"
            if code == "TIMEOUT":
                return False, "Таймаут Accessibility при переключении чата."
            return False, str(code or "Ошибка переключения чата")
        return True, str(res.get("title") or want_conv)

    async def switch_to_conversation(
        self,
        target_title: str | None,
        target_index: int | None,
        conv_title: str,
        project_name: str | None = None,
    ) -> tuple[bool, str]:
        async with self.gui_lock:
            return await asyncio.to_thread(
                self._switch_to_conversation_sync,
                target_title,
                target_index,
                conv_title,
                project_name,
            )

    def _press_ide_button_sync(
        self,
        label_regex: str,
        display_name: str,
        target_title: str | None,
        target_index: int | None,
        pick_last: bool = False,
    ) -> tuple[bool, str]:
        target, err = self._resolve_target_for_action(target_title, target_index)
        if err or not target:
            return False, err or "Окно не найдено."

        jxa = _JXA_COMMON + r'''
function run(argv) {
    var appName = argv[0];
    var pattern = new RegExp(argv[1], "i");
    var wantTitle = argv[2] || "";
    var pickLast = argv[3] === "1";

    var app = findRunningApp(appName);
    if (!app) return JSON.stringify({ok: false, error: "NOT_RUNNING"});
    var pid = getAppPid(app);
    var root = $.AXUIElementCreateApplication(pid);
    var axManual = enableManualAccessibility(root);

    var ctx = ensureTargetWindow(root, app, pid, wantTitle, true, false);
    if (!ctx.info) {
        return JSON.stringify({ok: false, error: "NO_WINDOWS", ax_manual_err: axManual.err});
    }

    var matches = [];
    var stats = walkAX(ctx.info.win, {maxDepth: 80, maxNodes: 25000}, function(el) {
        var role = getStr(el, "AXRole");
        if (role === "AXButton" || role === "AXPopUpButton" || role === "AXMenuButton" || role === "AXToggleButton") {
            var lbl = (getStr(el, "AXTitle") || getStr(el, "AXDescription") || getStr(el, "AXValue")).replace(/\s+/g, " ").trim();
            if (lbl && pattern.test(lbl)) {
                matches.push({el: el, role: role, label: lbl});
            }
        }
        return true;
    });
    if (matches.length === 0) {
        if (!ctx.wasActive) restoreFrontApp(ctx.prevApp, pid);
        return JSON.stringify({ok: false, error: "NOT_FOUND", ax_manual_err: axManual.err, walk: stats});
    }
    var cand = pickLast ? matches[matches.length - 1] : matches[0];
    var ok = false;
    var via = "";
    if ($.AXUIElementPerformAction(cand.el, $("AXPress")) === 0) {
        ok = true;
        via = "AXPress";
    } else {
        var par = getEl(cand.el, "AXParent");
        if (par) {
            var prole = getStr(par, "AXRole");
            var isInteractiveParent = (
                prole === "AXButton" ||
                prole === "AXPopUpButton" ||
                prole === "AXMenuButton" ||
                prole === "AXToggleButton" ||
                prole === "AXMenuItem" ||
                (prole === "AXGroup" && hasAction(par, "AXPress"))
            );
            if (isInteractiveParent && $.AXUIElementPerformAction(par, $("AXPress")) === 0) {
                ok = true;
                via = "AXPress_parent";
            }
        }
    }
    if (!ctx.wasActive) restoreFrontApp(ctx.prevApp, pid);
    if (ok) {
        return JSON.stringify({ok: true, via: via, label: cand.label, ax_manual_err: axManual.err, walk: stats});
    }
    return JSON.stringify({ok: false, error: "PRESS_FAILED", ax_manual_err: axManual.err, walk: stats});
}
'''
        res: dict[str, Any] | None = None
        if mac_ax.is_available():
            try:
                native_res = mac_ax.press_ide_button(
                    self.cfg.app_name, label_regex, target.title, pick_last, timeout_sec=10.0
                )
                if native_res.get("error") != "UNAVAILABLE":
                    res = native_res
            except Exception as exc:
                log.warning("press_ide_button native AX exception (title=%r): %s", target.title, exc)
                return False, f"Ошибка Accessibility: {exc}"

        if res is None:
            rc, out, jerr = self._run_osascript(
                jxa,
                [self.cfg.app_name, label_regex, target.title, "1" if pick_last else "0"],
                lang="JavaScript",
                timeout=12,
            )
            if rc != 0 or not out:
                return False, f"Ошибка Accessibility: {jerr or out}"
            try:
                res = json.loads(out)
            except Exception:
                return False, f"Ошибка ответа Accessibility: {out[:160]}"
        if res.get("ax_manual_err"):
            log.debug("AXManualAccessibility returned err=%s", res.get("ax_manual_err"))
        self._log_walk_truncation("press_ide_button", res.get("walk"))
        if res.get("ok"):
            return True, f"{display_name} выполнено в «{target.title}»"
        code = res.get("error")
        if code == "NOT_RUNNING":
            return False, f"{self.cfg.app_name} не запущен."
        if code == "NO_WINDOWS":
            return False, "Не найдено открытых окон Antigravity IDE."
        if code == "TIMEOUT":
            return False, f"Таймаут Accessibility при поиске кнопки «{display_name}»."
        if code == "NOT_FOUND":
            return False, f"Кнопка «{display_name}» не найдена в окне «{target.title}»."
        return False, f"Не удалось нажать «{display_name}»: {code}"

    async def press_ide_button(
        self,
        label_regex: str,
        display_name: str,
        target_title: str | None = None,
        target_index: int | None = None,
        pick_last: bool = False,
    ) -> tuple[bool, str]:
        async with self.gui_lock:
            return await asyncio.to_thread(
                self._press_ide_button_sync,
                label_regex,
                display_name,
                target_title,
                target_index,
                pick_last,
            )

    def _popup_interact_sync(
        self,
        popup_regex: str,
        select_label: str | None,
        target_title: str | None,
        target_index: int | None,
    ) -> tuple[bool, list[str] | str]:
        """Open a popup button in Antigravity IDE directly in background, list items, or click one."""
        target, err = self._resolve_target_for_action(target_title, target_index)
        if err or not target:
            return False, err or "Окно не найдено."

        jxa = _JXA_COMMON + r'''
var _POPUP_ROLES = {
    "AXButton": true,
    "AXPopUpButton": true,
    "AXMenuButton": true,
    "AXMenuItem": true,
    "AXCheckBox": true,
    "AXRadioButton": true
};

var _POPUP_CONTAINER_ROLES = {
    "AXMenu": true,
    "AXPopover": true,
    "AXSheet": true
};

function scanInteractiveAndMenus(win) {
    var items = [];
    var menus = [];
    var containers = [];
    var openContainers = [];
    var stats = walkAX(win, {maxDepth: 80, maxNodes: 25000}, function(el, depth, ancestors) {
        while (openContainers.length > 0 && openContainers[openContainers.length - 1].depth >= depth) {
            openContainers.pop();
        }
        var role = getStr(el, "AXRole");
        if (_POPUP_CONTAINER_ROLES[role]) {
            var cidx = containers.length;
            containers.push(el);
            openContainers.push({depth: depth, idx: cidx});
            if (role === "AXMenu") {
                menus.push(el);
            }
            return true;
        }
        if (_POPUP_ROLES[role]) {
            var lbl = (getStr(el, "AXTitle") || getStr(el, "AXDescription") || getStr(el, "AXValue")).replace(/\s+/g, " ").trim();
            if (lbl) {
                var inMenu = (role === "AXMenuItem");
                if (!inMenu) {
                    for (var a = ancestors.length - 1; a >= 0; a--) {
                        if (getStr(ancestors[a], "AXRole") === "AXMenu") {
                            inMenu = true;
                            break;
                        }
                    }
                }
                var cidxs = openContainers.map(function(entry) { return entry.idx; });
                items.push({el: el, role: role, label: lbl, inMenu: inMenu, containerIdxs: cidxs});
            }
        }
        return true;
    });
    return {items: items, menus: menus, containers: containers, walk: stats};
}

function normLabel(s) {
    return String(s || "")
        .replace(/^[✓✔•▸›\-\s]+/, "")
        .replace(/\s+/g, " ")
        .trim()
        .toLowerCase();
}

function dismissPopup(root, app, pid, targetWin, ctx, winTitle, freshMenus, freshContainers) {
    for (var i = 0; i < freshMenus.length; i++) {
        try {
            if ($.AXUIElementPerformAction(freshMenus[i], $("AXCancel")) === 0) {
                return;
            }
        } catch (e) {}
    }
    for (var c = 0; c < freshContainers.length; c++) {
        try {
            if ($.AXUIElementPerformAction(freshContainers[c], $("AXCancel")) === 0) {
                return;
            }
        } catch (e) {}
    }
    if (ctx.info.winCount > 1 && !ctx.info.isMain) {
        var ctx2 = ensureTargetWindow(root, app, pid, winTitle, true, true);
        if (!ctx2.info || (ctx2.info.winCount > 1 && getBool(ctx2.info.win, "AXMain") !== true)) {
            return;
        }
        delay(0.08);
    } else if (targetWin) {
        try { $.AXUIElementSetAttributeValue(targetWin, $("AXFocused"), $(true)); } catch (e) {}
    }
    sendKeyToPid(pid, 53, 0);
}

function run(argv) {
    var appName = argv[0];
    var popupPat = new RegExp(argv[1], "i");
    var selectTarget = argv[2] || "";
    var wantTitle = argv[3] || "";

    var app = findRunningApp(appName);
    if (!app) return JSON.stringify({ok: false, error: "NOT_RUNNING"});
    var pid = getAppPid(app);
    var root = $.AXUIElementCreateApplication(pid);
    var axManual = enableManualAccessibility(root);

    var ctx = ensureTargetWindow(root, app, pid, wantTitle, true, false);
    if (!ctx.info) {
        return JSON.stringify({ok: false, error: "NO_WINDOWS", ax_manual_err: axManual.err});
    }
    var targetWin = ctx.info.win;
    var winTitle = ctx.info.title || wantTitle;

    var before = scanInteractiveAndMenus(targetWin);
    var beforeEls = before.items.map(function(x) { return x.el; });
    var beforeMenus = before.menus;
    var beforeContainers = before.containers;

    var popups = before.items.filter(function(x) { return popupPat.test(x.label); });
    if (popups.length === 0) {
        if (!ctx.wasActive) restoreFrontApp(ctx.prevApp, pid);
        return JSON.stringify({ok: false, error: "POPUP_NOT_FOUND", ax_manual_err: axManual.err, walk: before.walk});
    }

    var pErr = $.AXUIElementPerformAction(popups[0].el, $("AXPress"));
    if (pErr !== 0) {
        if (!ctx.wasActive) restoreFrontApp(ctx.prevApp, pid);
        return JSON.stringify({ok: false, error: "POPUP_PRESS_FAILED", ax_manual_err: axManual.err});
    }
    delay(0.35);

    var after = scanInteractiveAndMenus(targetWin);
    var freshMenus = after.menus.filter(function(m) { return !containsElement(beforeMenus, m); });
    var freshContainers = [];
    var freshContainerIdxMap = Object.create(null);
    for (var ci = 0; ci < after.containers.length; ci++) {
        if (!containsElement(beforeContainers, after.containers[ci])) {
            freshContainers.push(after.containers[ci]);
            freshContainerIdxMap[String(ci)] = true;
        }
    }
    var freshPopupItems = [];
    var freshMenuItems = [];
    for (var a = 0; a < after.items.length; a++) {
        var it = after.items[a];
        if (!containsElement(beforeEls, it.el) && it.label.length >= 2 && it.label.length <= 120) {
            if (it.role === "AXMenuItem" || it.inMenu) {
                freshMenuItems.push(it);
            } else {
                var inFreshContainer = false;
                for (var j = 0; j < it.containerIdxs.length; j++) {
                    if (freshContainerIdxMap[String(it.containerIdxs[j])]) {
                        inFreshContainer = true;
                        break;
                    }
                }
                if (inFreshContainer) {
                    freshPopupItems.push(it);
                }
            }
        }
    }
    var fresh = freshMenuItems.length > 0 ? freshMenuItems : freshPopupItems;

    if (!selectTarget) {
        dismissPopup(root, app, pid, targetWin, ctx, winTitle, freshMenus, freshContainers);
        if (!ctx.wasActive) restoreFrontApp(ctx.prevApp, pid);
        var seen = Object.create(null);
        var names = [];
        for (var f = 0; f < fresh.length; f++) {
            if (!seen[fresh[f].label]) {
                seen[fresh[f].label] = true;
                names.push(fresh[f].label);
            }
        }
        return JSON.stringify({ok: true, items: names, ax_manual_err: axManual.err, walk: after.walk});
    }

    var wantLow = selectTarget.replace(/\s+/g, " ").trim().toLowerCase();
    var wantNorm = normLabel(selectTarget);

    var matches = fresh.filter(function(it) {
        return it.label.replace(/\s+/g, " ").trim().toLowerCase() === wantLow;
    });
    if (matches.length === 0) {
        matches = fresh.filter(function(it) { return normLabel(it.label) === wantNorm; });
    }
    if (matches.length > 1) {
        dismissPopup(root, app, pid, targetWin, ctx, winTitle, freshMenus, freshContainers);
        if (!ctx.wasActive) restoreFrontApp(ctx.prevApp, pid);
        return JSON.stringify({
            ok: false,
            error: "AMBIGUOUS_OPTION",
            matches: matches.map(function(m) { return m.label; }),
            ax_manual_err: axManual.err,
            walk: after.walk
        });
    }
    if (matches.length === 0) {
        dismissPopup(root, app, pid, targetWin, ctx, winTitle, freshMenus, freshContainers);
        if (!ctx.wasActive) restoreFrontApp(ctx.prevApp, pid);
        return JSON.stringify({ok: false, error: "OPTION_NOT_FOUND", ax_manual_err: axManual.err, walk: after.walk});
    }
    var chosen = matches[0];
    var cErr = $.AXUIElementPerformAction(chosen.el, $("AXPress"));
    if (cErr !== 0) {
        dismissPopup(root, app, pid, targetWin, ctx, winTitle, freshMenus, freshContainers);
        if (!ctx.wasActive) restoreFrontApp(ctx.prevApp, pid);
        return JSON.stringify({ok: false, error: "OPTION_PRESS_FAILED", ax_manual_err: axManual.err, walk: after.walk});
    }
    if (!ctx.wasActive) restoreFrontApp(ctx.prevApp, pid);
    return JSON.stringify({ok: true, selected: chosen.label, ax_manual_err: axManual.err, walk: after.walk});
}
'''
        res: dict[str, Any] | None = None
        if mac_ax.is_available():
            try:
                native_res = mac_ax.popup_interact(
                    self.cfg.app_name, popup_regex, select_label or "", target.title, timeout_sec=12.0
                )
                if native_res.get("error") != "UNAVAILABLE":
                    res = native_res
            except Exception as exc:
                log.warning("popup_interact native AX exception (title=%r): %s", target.title, exc)
                return False, f"Ошибка Accessibility: {exc}"

        if res is None:
            rc, out, jerr = self._run_osascript(
                jxa,
                [self.cfg.app_name, popup_regex, select_label or "", target.title],
                lang="JavaScript",
                timeout=15,
            )
            if rc != 0 or not out:
                return False, f"Ошибка Accessibility: {jerr or out}"
            try:
                res = json.loads(out)
            except Exception:
                return False, f"Ошибка ответа: {out[:160]}"
        if res.get("ax_manual_err"):
            log.debug("AXManualAccessibility returned err=%s", res.get("ax_manual_err"))
        self._log_walk_truncation("popup_interact", res.get("walk"))
        if not res.get("ok"):
            code = res.get("error")
            if code == "AMBIGUOUS_OPTION":
                return False, f"Неоднозначный выбор: {', '.join(res.get('matches') or [])}"
            if code == "TIMEOUT":
                return False, "Таймаут Accessibility при работе с меню IDE."
            return False, str(code or "Ошибка")
        if select_label is None:
            return True, list(res.get("items") or [])
        return True, str(res.get("selected") or select_label)

    async def list_popup_options(
        self,
        popup_regex: str,
        target_title: str | None = None,
        target_index: int | None = None,
    ) -> tuple[bool, list[str] | str]:
        async with self.gui_lock:
            return await asyncio.to_thread(
                self._popup_interact_sync, popup_regex, None, target_title, target_index
            )

    async def select_popup_option(
        self,
        popup_regex: str,
        option_label: str,
        target_title: str | None = None,
        target_index: int | None = None,
    ) -> tuple[bool, str]:
        async with self.gui_lock:
            ok, res = await asyncio.to_thread(
                self._popup_interact_sync, popup_regex, option_label, target_title, target_index
            )
            return ok, str(res)
