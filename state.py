from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from styles import WindowStyle, get_style_by_id, pick_style_for_window

log = logging.getLogger(__name__)

_MAX_SENT_STEP_KEYS = 2000
_MAX_SENT_STEP_KEYS_HARD = 2500
_MAX_SENT_ARTIFACTS = 3000
_MAX_TRANSCRIPT_OFFSETS = 1000
_MAX_TRANSCRIPT_OFFSETS_RECENT = 500
_MAX_CONV_WINDOW_MAP = 500
_MAX_CHAT_MESSAGE_KEYS = 500
_MAX_CHAT_MESSAGE_IDS_PER_KEY = 500
_MAX_LAST_ATTACHMENTS = 30
_MAX_RECENT_TG_INPUTS = 50
_MAX_PENDING_QUESTIONS = 100
_MAX_PENDING_CHANGES = 50
_MAX_CHECKLIST_MESSAGES = 200


def _to_int(value: Any, field_name: str) -> int:
    if isinstance(value, (bool, float)):
        raise ValueError(f"{field_name} must be an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip():
        return int(value.strip())
    raise ValueError(f"{field_name} must be an integer")


def _to_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a number")
    return float(value)


def _require_bool(value: Any, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{field_name} must be a boolean")
    return value


def _require_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    return value


def _require_opt_str(raw: dict[str, Any], key: str) -> str | None:
    value = raw.get(key)
    if value is None:
        return None
    return _require_str(value, key)


def _require_opt_int(raw: dict[str, Any], key: str) -> int | None:
    value = raw.get(key)
    if value is None:
        return None
    return _to_int(value, key)


def _require_dict(raw: dict[str, Any], key: str) -> dict[str, Any]:
    if key not in raw:
        return {}
    value = raw[key]
    if not isinstance(value, dict):
        raise ValueError(f"{key} must be a JSON object")
    return value


def _require_list(raw: dict[str, Any], key: str) -> list[Any]:
    if key not in raw:
        return []
    value = raw[key]
    if not isinstance(value, list):
        raise ValueError(f"{key} must be a JSON array")
    return value


def _trim_dict_oldest(mapping: dict[Any, Any], max_size: int) -> None:
    excess = len(mapping) - max_size
    if excess > 0:
        for k in list(mapping.keys())[:excess]:
            mapping.pop(k, None)


@dataclass
class PendingQuestion:
    qid: str
    conversation_id: str
    question_text: str
    options: list[str]
    is_multi_select: bool = False
    selected_indices: list[int] = field(default_factory=list)
    answered: bool = False
    chat_id: int | None = None
    message_id: int | None = None
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "qid": self.qid,
            "conversation_id": self.conversation_id,
            "question_text": self.question_text,
            "options": list(self.options),
            "is_multi_select": self.is_multi_select,
            "selected_indices": list(self.selected_indices),
            "answered": self.answered,
            "chat_id": self.chat_id,
            "message_id": self.message_id,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PendingQuestion:
        if not isinstance(data, dict):
            raise ValueError("pending question must be a JSON object")
        qid = _require_str(data["qid"], "pending_questions.qid")
        options_raw = data.get("options", [])
        if not isinstance(options_raw, list):
            raise ValueError("pending_questions.options must be a list")
        selected_raw = data.get("selected_indices", [])
        if not isinstance(selected_raw, list):
            raise ValueError("pending_questions.selected_indices must be a list")
        is_multi = (
            _require_bool(data["is_multi_select"], "pending_questions.is_multi_select")
            if "is_multi_select" in data
            else False
        )
        answered = (
            _require_bool(data["answered"], "pending_questions.answered")
            if "answered" in data
            else False
        )
        created_at = (
            _to_float(data["created_at"], "pending_questions.created_at")
            if "created_at" in data
            else time.time()
        )
        return cls(
            qid=qid,
            conversation_id=_require_str(data.get("conversation_id", ""), "pending_questions.conversation_id"),
            question_text=_require_str(data.get("question_text", ""), "pending_questions.question_text"),
            options=[str(x) for x in options_raw],
            is_multi_select=is_multi,
            selected_indices=[_to_int(x, "pending_questions.selected_indices[]") for x in selected_raw],
            answered=answered,
            chat_id=_require_opt_int(data, "chat_id"),
            message_id=_require_opt_int(data, "message_id"),
            created_at=created_at,
        )


@dataclass
class PendingChanges:
    cid: str
    conversation_id: str
    files: list[dict[str, Any]]  # [{"path": str, "name": str, "added": int, "removed": int, "created": bool}]
    resolved: bool = False
    action: str = ""  # "accepted" | "rejected"
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cid": self.cid,
            "conversation_id": self.conversation_id,
            "files": [dict(f) for f in self.files],
            "resolved": self.resolved,
            "action": self.action,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PendingChanges:
        if not isinstance(data, dict):
            raise ValueError("pending changes must be a JSON object")
        cid = _require_str(data["cid"], "pending_changes.cid")
        files_raw = data.get("files", [])
        if not isinstance(files_raw, list):
            raise ValueError("pending_changes.files must be a list")
        resolved = (
            _require_bool(data["resolved"], "pending_changes.resolved")
            if "resolved" in data
            else False
        )
        created_at = (
            _to_float(data["created_at"], "pending_changes.created_at")
            if "created_at" in data
            else time.time()
        )
        return cls(
            cid=cid,
            conversation_id=_require_str(data.get("conversation_id", ""), "pending_changes.conversation_id"),
            files=[dict(f) for f in files_raw if isinstance(f, dict)],
            resolved=resolved,
            action=_require_str(data.get("action", ""), "pending_changes.action"),
            created_at=created_at,
        )


class BridgeState:
    def __init__(
        self,
        path: Path,
        default_auto_submit: bool = True,
        default_mirror: bool = True,
        default_show_progress: bool = True,
        default_send_temp_media: bool = True,
    ) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._io_lock = threading.Lock()
        self._default_auto_submit = default_auto_submit
        self._default_mirror = default_mirror
        self._default_show_progress = default_show_progress
        self._default_send_temp_media = default_send_temp_media

        # Runtime-only UI state
        self.awaiting_custom_answer_for: dict[int, dict[str, Any]] = {}  # user_id -> {qid, chat_id, thread_id, target_title, ts}
        self.awaiting_folder_path_for: dict[int, dict[str, Any]] = {}  # user_id -> {chat_id, thread_id, ts}
        self.folder_browser_paths: dict[str, str] = {}  # token -> abs_path
        self.recent_folder_tokens: dict[str, str] = {}  # token -> abs_path
        self.chat_tokens: dict[str, str] = {}  # token -> conv_id
        self.model_tokens: dict[str, str] = {}  # token -> model label
        self.mode_tokens: dict[str, str] = {}  # token -> permission mode label
        # In-memory buffer of texts just sent from Telegram -> IDE so we don't echo them back as IDE quotes
        self.recent_tg_inputs: list[tuple[float, str, str, int | None]] = []  # (ts, norm_text, target_title_low, thread_id)

        self._reset_persisted_fields()
        self.load()

    def _reset_persisted_fields(self) -> None:
        self._loaded_keys: set[str] = set()
        self.chat_ids: set[int] = set()
        self.target_window_title: str | None = None
        self.target_window_index: int | None = None
        self.selected_conversation_id: str = "auto"  # "auto" or UUID
        self.auto_submit: bool = self._default_auto_submit
        self.mirror_enabled: bool = self._default_mirror
        self.show_progress: bool = self._default_show_progress
        self.send_temp_media: bool = self._default_send_temp_media
        self.focus_shortcut: str | None = None
        self.submit_key: str | None = None

        # Transcript tailing state
        self.transcript_offsets: dict[str, int] = {}
        self.sent_step_keys: list[str] = []
        self._sent_step_keys_set: set[str] = set()
        self.sent_artifacts: dict[str, str] = {}  # abs_path -> "mtime:size"

        # Interactive UI state
        self.pending_questions: dict[str, PendingQuestion] = {}
        self.pending_changes: dict[str, PendingChanges] = {}
        self.last_attachments: list[str] = []
        self.chat_message_ids: dict[str, list[int]] = {}  # str(chat_id) -> [message_id, ...]
        # Forum mode mappings (persisted)
        self.window_topics: dict[str, dict[str, Any]] = {}  # window_key -> {thread_id, title, project_name, project_path, topic_name, style_id, ...}
        self.window_styles: dict[str, str] = {}  # window_key -> style_id
        self.chat_topics: dict[str, dict[str, Any]] = {}  # conv_id -> {thread_id, window_key, title, topic_name, closed, seen_in_db, style_id, ...}
        self.pending_chat_topics: dict[str, dict[str, Any]] = {}  # window_key -> {thread_id, window_key, topic_name, closed, has_sent_message, sent_at, prev_last_conv_id, ...}
        self.subagent_topics: dict[str, dict[str, Any]] = {}  # sub_conv_id -> {thread_id, role, parent_conv_id, window_key, created_at, reported_parent, style_id, ...}
        self.conv_window_map: dict[str, str] = {}  # conv_id -> window_key
        self.eager_chat_sync_keys: set[str] = set()  # window keys whose full non-archived chat list stays synced
        self.checklist_messages: dict[str, dict[str, Any]] = {}  # f"{chat_id}:{conv_id}" -> {chat_id, thread_id, message_id, pinned, steps, all_terminal, turn_closed, last_text, updated_at}

    def load(self) -> None:
        with self._lock:
            if not self.path.exists():
                return
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError("state root is not a JSON object")

                self._loaded_keys = set(raw.keys())
                self.chat_ids = {
                    _to_int(x, "chat_ids[]") for x in _require_list(raw, "chat_ids")
                }
                self.target_window_title = _require_opt_str(raw, "target_window_title")
                self.target_window_index = _require_opt_int(raw, "target_window_index")
                self.selected_conversation_id = (
                    _require_str(raw["selected_conversation_id"], "selected_conversation_id")
                    if "selected_conversation_id" in raw
                    else "auto"
                )
                if "auto_submit" in raw:
                    self.auto_submit = _require_bool(raw["auto_submit"], "auto_submit")
                if "mirror_enabled" in raw:
                    self.mirror_enabled = _require_bool(raw["mirror_enabled"], "mirror_enabled")
                if "show_progress" in raw:
                    self.show_progress = _require_bool(raw["show_progress"], "show_progress")
                if "send_temp_media" in raw:
                    self.send_temp_media = _require_bool(raw["send_temp_media"], "send_temp_media")
                if "focus_shortcut" in raw:
                    self.focus_shortcut = _require_opt_str(raw, "focus_shortcut")
                if "submit_key" in raw:
                    self.submit_key = _require_opt_str(raw, "submit_key")
                self.transcript_offsets = {
                    str(k): _to_int(v, "transcript_offsets[]")
                    for k, v in _require_dict(raw, "transcript_offsets").items()
                }
                self.sent_step_keys = [
                    str(x) for x in _require_list(raw, "sent_step_keys")
                ][-_MAX_SENT_STEP_KEYS:]
                self._sent_step_keys_set = set(self.sent_step_keys)
                self.sent_artifacts = {
                    str(k): str(v) for k, v in _require_dict(raw, "sent_artifacts").items()
                }
                self.pending_questions = {
                    str(k): PendingQuestion.from_dict(v)
                    for k, v in _require_dict(raw, "pending_questions").items()
                    if isinstance(v, dict)
                }
                self.pending_changes = {
                    str(k): PendingChanges.from_dict(v)
                    for k, v in _require_dict(raw, "pending_changes").items()
                    if isinstance(v, dict)
                }
                self.last_attachments = [
                    str(x) for x in _require_list(raw, "last_attachments")
                ][-_MAX_LAST_ATTACHMENTS:]
                self.chat_message_ids = {
                    str(k): [
                        _to_int(m, "chat_message_ids[][]")
                        for m in v[-_MAX_CHAT_MESSAGE_IDS_PER_KEY:]
                    ]
                    for k, v in _require_dict(raw, "chat_message_ids").items()
                    if isinstance(v, list)
                }
                self.window_topics = {
                    str(k): dict(v)
                    for k, v in _require_dict(raw, "window_topics").items()
                    if isinstance(v, dict)
                }
                self.window_styles = {
                    str(k): str(v)
                    for k, v in _require_dict(raw, "window_styles").items()
                    if isinstance(v, str) and get_style_by_id(v) is not None
                }
                for wk, info in self.window_topics.items():
                    sid = info.get("style_id")
                    if wk not in self.window_styles and isinstance(sid, str) and get_style_by_id(sid) is not None:
                        self.window_styles[wk] = sid
                self.chat_topics = {
                    str(k): dict(v)
                    for k, v in _require_dict(raw, "chat_topics").items()
                    if isinstance(v, dict)
                }
                self.pending_chat_topics = {}
                for k, v in _require_dict(raw, "pending_chat_topics").items():
                    if not isinstance(v, dict):
                        continue
                    entry = dict(v)
                    entry.pop("sending", None)
                    self.pending_chat_topics[str(k)] = entry
                self.subagent_topics = {
                    str(k): dict(v)
                    for k, v in _require_dict(raw, "subagent_topics").items()
                    if isinstance(v, dict)
                }
                self.conv_window_map = {
                    str(k): str(v)
                    for k, v in _require_dict(raw, "conv_window_map").items()
                }
                self.eager_chat_sync_keys = {
                    str(x).rstrip("/") if not str(x).startswith("title:") else str(x)
                    for x in _require_list(raw, "eager_chat_sync_keys")
                    if str(x).strip()
                }
                self.checklist_messages = {
                    str(k): dict(v)
                    for k, v in _require_dict(raw, "checklist_messages").items()
                    if isinstance(v, dict)
                }
                self._prune_old_questions()
            except Exception as exc:
                self._reset_persisted_fields()
                backup = self.path.with_name(f"{self.path.name}.corrupt.{int(time.time())}")
                log.warning("Failed loading state file %s (%s); backing up to %s", self.path, exc, backup)
                try:
                    self.path.replace(backup)
                except OSError:
                    pass
                return

    def has_persisted_key(self, key: str) -> bool:
        with self._lock:
            return key in self._loaded_keys

    def set_bounded_token(
        self,
        mapping: dict[str, str],
        token: str,
        value: str,
        max_size: int = 400,
    ) -> None:
        with self._lock:
            if token in mapping:
                mapping.pop(token, None)
            mapping[token] = value
            while len(mapping) > max_size:
                oldest = next(iter(mapping))
                mapping.pop(oldest, None)

    def snapshot_payload(self) -> dict[str, Any]:
        with self._lock:
            self._prune_old_questions()
            return {
                "chat_ids": sorted(self.chat_ids),
                "target_window_title": self.target_window_title,
                "target_window_index": self.target_window_index,
                "selected_conversation_id": self.selected_conversation_id,
                "auto_submit": self.auto_submit,
                "mirror_enabled": self.mirror_enabled,
                "show_progress": self.show_progress,
                "send_temp_media": self.send_temp_media,
                "focus_shortcut": self.focus_shortcut,
                "submit_key": self.submit_key,
                "transcript_offsets": dict(self.transcript_offsets),
                "sent_step_keys": list(self.sent_step_keys[-_MAX_SENT_STEP_KEYS:]),
                "sent_artifacts": dict(self.sent_artifacts),
                "pending_questions": {
                    k: v.to_dict() for k, v in self.pending_questions.items()
                },
                "pending_changes": {
                    k: v.to_dict() for k, v in self.pending_changes.items()
                },
                "last_attachments": list(self.last_attachments[-_MAX_LAST_ATTACHMENTS:]),
                "chat_message_ids": {
                    k: list(v[-_MAX_CHAT_MESSAGE_IDS_PER_KEY:])
                    for k, v in self.chat_message_ids.items()
                },
                "window_topics": {k: dict(v) for k, v in self.window_topics.items()},
                "window_styles": dict(self.window_styles),
                "chat_topics": {k: dict(v) for k, v in self.chat_topics.items()},
                "pending_chat_topics": {
                    k: {ek: ev for ek, ev in v.items() if ek != "sending"}
                    for k, v in self.pending_chat_topics.items()
                },
                "subagent_topics": {k: dict(v) for k, v in self.subagent_topics.items()},
                "conv_window_map": dict(self.conv_window_map),
                "eager_chat_sync_keys": sorted(self.eager_chat_sync_keys),
                "checklist_messages": {k: dict(v) for k, v in self.checklist_messages.items()},
            }

    def save(self) -> None:
        with self._io_lock:
            with self._lock:
                payload = self.snapshot_payload()
                encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                parent = self.path.parent
                target_path = self.path
            parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{target_path.name}.", suffix=".tmp", dir=str(parent)
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(encoded)
                    fh.flush()
                    os.fsync(fh.fileno())
                try:
                    os.chmod(tmp_name, 0o600)
                except OSError:
                    pass
                os.replace(tmp_name, target_path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise

    def _prune_old_questions(self) -> None:
        with self._lock:
            now = time.time()
            cutoff = now - 7 * 24 * 3600
            for k in [
                k
                for k, v in self.pending_questions.items()
                if v.created_at < cutoff and v.answered
            ]:
                self.pending_questions.pop(k, None)
            if len(self.pending_questions) > _MAX_PENDING_QUESTIONS:
                items = sorted(self.pending_questions.items(), key=lambda kv: kv[1].created_at)
                for k, _ in items[:-_MAX_PENDING_QUESTIONS]:
                    self.pending_questions.pop(k, None)
            if len(self.pending_changes) > _MAX_PENDING_CHANGES:
                items = sorted(self.pending_changes.items(), key=lambda kv: kv[1].created_at)
                for k, _ in items[:-_MAX_PENDING_CHANGES]:
                    self.pending_changes.pop(k, None)
            if len(self.checklist_messages) > _MAX_CHECKLIST_MESSAGES:
                items = sorted(
                    self.checklist_messages.items(),
                    key=lambda kv: float(kv[1].get("updated_at") or 0.0),
                )
                for k, _ in items[:-_MAX_CHECKLIST_MESSAGES]:
                    self.checklist_messages.pop(k, None)
            _trim_dict_oldest(self.sent_artifacts, _MAX_SENT_ARTIFACTS)
            _trim_dict_oldest(self.conv_window_map, _MAX_CONV_WINDOW_MAP)
            if len(self.transcript_offsets) > _MAX_TRANSCRIPT_OFFSETS:
                keys = list(self.transcript_offsets.keys())
                recent_keep = set(keys[-_MAX_TRANSCRIPT_OFFSETS_RECENT:])
                older_limit = _MAX_TRANSCRIPT_OFFSETS - len(recent_keep)
                older = [(self.transcript_offsets[k], k) for k in keys[:-_MAX_TRANSCRIPT_OFFSETS_RECENT]]
                older.sort(key=lambda item: item[0], reverse=True)
                keep = recent_keep | {k for _, k in older[:older_limit]}
                for k in keys:
                    if k not in keep:
                        self.transcript_offsets.pop(k, None)
            _trim_dict_oldest(self.chat_message_ids, _MAX_CHAT_MESSAGE_KEYS)
            for ids in self.chat_message_ids.values():
                if len(ids) > _MAX_CHAT_MESSAGE_IDS_PER_KEY:
                    del ids[:-_MAX_CHAT_MESSAGE_IDS_PER_KEY]
            if self.recent_tg_inputs:
                self.recent_tg_inputs[:] = [
                    item for item in self.recent_tg_inputs if now - item[0] < 30.0
                ]
                if len(self.recent_tg_inputs) > _MAX_RECENT_TG_INPUTS:
                    del self.recent_tg_inputs[:-_MAX_RECENT_TG_INPUTS]

    def mark_step_sent(self, key: str) -> bool:
        with self._lock:
            if key in self._sent_step_keys_set:
                return False
            self.sent_step_keys.append(key)
            self._sent_step_keys_set.add(key)
            if len(self.sent_step_keys) > _MAX_SENT_STEP_KEYS_HARD:
                del self.sent_step_keys[:-_MAX_SENT_STEP_KEYS]
                self._sent_step_keys_set = set(self.sent_step_keys)
            return True

    def was_step_sent(self, key: str) -> bool:
        with self._lock:
            return key in self._sent_step_keys_set

    def record_attachment(self, path: str) -> None:
        with self._lock:
            if path in self.last_attachments:
                self.last_attachments.remove(path)
            self.last_attachments.append(path)
            if len(self.last_attachments) > _MAX_LAST_ATTACHMENTS:
                del self.last_attachments[:-_MAX_LAST_ATTACHMENTS]

    def track_message(self, chat_id: int, message_id: int) -> None:
        with self._lock:
            key = str(chat_id)
            ids = self.chat_message_ids.setdefault(key, [])
            if message_id not in ids:
                ids.append(message_id)
                if len(ids) > _MAX_CHAT_MESSAGE_IDS_PER_KEY:
                    del ids[:-_MAX_CHAT_MESSAGE_IDS_PER_KEY]
            _trim_dict_oldest(self.chat_message_ids, _MAX_CHAT_MESSAGE_KEYS)

    def pop_chat_messages(self, chat_id: int) -> list[int]:
        with self._lock:
            key = str(chat_id)
            ids = self.chat_message_ids.get(key)
            if not ids:
                return []
            out = list(ids)
            ids.clear()
            return out

    @staticmethod
    def _norm_text(text: str) -> str:
        return " ".join(text.split()).strip().lower()

    def record_tg_forwarded(
        self,
        text: str,
        target_title: str | None = None,
        thread_id: int | None = None,
    ) -> None:
        norm = self._norm_text(text)
        if not norm:
            return
        win_low = (target_title or "").strip().lower()
        now = time.time()
        with self._lock:
            self.recent_tg_inputs[:] = [
                item for item in self.recent_tg_inputs if now - item[0] < 30.0
            ]
            self.recent_tg_inputs.append((now, norm, win_low, thread_id))
            if len(self.recent_tg_inputs) > _MAX_RECENT_TG_INPUTS:
                del self.recent_tg_inputs[:-_MAX_RECENT_TG_INPUTS]

    def consume_if_tg_forwarded(
        self,
        text: str,
        target_title: str | None = None,
        thread_id: int | None = None,
    ) -> bool:
        norm = self._norm_text(text)
        if not norm:
            return False
        win_low = (target_title or "").strip().lower()
        now = time.time()
        with self._lock:
            self.recent_tg_inputs[:] = [
                item for item in self.recent_tg_inputs if now - item[0] < 30.0
            ]
            for idx, (_, t, w, rec_tid) in enumerate(self.recent_tg_inputs):
                if t != norm:
                    continue
                if win_low and w and w != win_low:
                    continue
                if rec_tid is not None and thread_id is not None and int(rec_tid) != int(thread_id):
                    continue
                self.recent_tg_inputs.pop(idx)
                return True
            return False

    def find_window_topic_by_thread(self, thread_id: int | None) -> tuple[str, dict[str, Any]] | None:
        if thread_id is None:
            return None
        tid = int(thread_id)
        with self._lock:
            for wkey, info in self.window_topics.items():
                if int(info.get("thread_id", -1)) == tid:
                    return wkey, info
            return None

    def find_chat_topic_by_thread(self, thread_id: int | None) -> tuple[str, dict[str, Any]] | None:
        if thread_id is None:
            return None
        tid = int(thread_id)
        with self._lock:
            for cid, info in self.chat_topics.items():
                if int(info.get("thread_id", -1)) == tid:
                    return cid, info
            return None

    def find_pending_chat_topic_by_thread(self, thread_id: int | None) -> tuple[str, dict[str, Any]] | None:
        if thread_id is None:
            return None
        tid = int(thread_id)
        with self._lock:
            for wkey, info in self.pending_chat_topics.items():
                if int(info.get("thread_id", -1)) == tid:
                    return wkey, info
            return None

    def find_subagent_by_thread(self, thread_id: int | None) -> tuple[str, dict[str, Any]] | None:
        if thread_id is None:
            return None
        tid = int(thread_id)
        with self._lock:
            for sid, info in self.subagent_topics.items():
                if int(info.get("thread_id", -1)) == tid:
                    return sid, info
            return None

    def get_window_style(self, window_key: str | None) -> WindowStyle | None:
        if not window_key:
            return None
        with self._lock:
            sid = self.window_styles.get(window_key)
            if sid:
                st = get_style_by_id(sid)
                if st is not None:
                    return st
            winfo = self.window_topics.get(window_key)
            if winfo:
                return get_style_by_id(winfo.get("style_id"))
            return None

    def ensure_window_style(
        self,
        window_key: str,
        active_keys: Iterable[str] | None = None,
    ) -> tuple[WindowStyle, bool]:
        with self._lock:
            cur = self.get_window_style(window_key)
            if cur is not None:
                changed = self.window_styles.get(window_key) != cur.style_id
                if changed:
                    self.window_styles[window_key] = cur.style_id
                return cur, changed
            picked = pick_style_for_window(
                window_key, self.window_styles, active_keys=active_keys
            )
            self.window_styles[window_key] = picked.style_id
            return picked, True

    def resolve_window_key_for_conv(self, conv_id: str | None) -> str | None:
        if not conv_id:
            return None
        with self._lock:
            cinfo = self.chat_topics.get(conv_id)
            if cinfo and cinfo.get("window_key"):
                return str(cinfo["window_key"])
            direct = self.conv_window_map.get(conv_id)
            if direct:
                return direct
            cur = conv_id
            visited: set[str] = set()
            while cur and cur not in visited:
                visited.add(cur)
                c_it = self.chat_topics.get(cur)
                if c_it and c_it.get("window_key"):
                    return str(c_it["window_key"])
                mapped = self.conv_window_map.get(cur)
                if mapped:
                    return mapped
                sinfo = self.subagent_topics.get(cur)
                if not sinfo:
                    break
                wk = sinfo.get("window_key")
                if wk:
                    return str(wk)
                cur = str(sinfo.get("parent_conv_id") or "")
            return None
