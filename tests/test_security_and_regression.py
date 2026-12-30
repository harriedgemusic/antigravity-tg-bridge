from __future__ import annotations

import asyncio
import json
import signal
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import ReopenForumTopic, SendMessage
from aiogram.types import MessageEntity

import bot as bot_mod
import config as config_mod
import formatting
import handlers
import hook_server
import ide_controller
import mac_ax
import realtime_sync
import state as state_mod
import watcher as watcher_mod


class ConfigAndHookServerTests(unittest.TestCase):
    def test_safe_env_parsers(self) -> None:
        self.assertEqual(config_mod._parse_int("PORT", "bad", 8765, minimum=1, maximum=65535), 8765)
        self.assertEqual(config_mod._parse_int("PORT", "99999", 8765, minimum=1, maximum=65535), 65535)
        self.assertEqual(config_mod._parse_float("POLL", "oops", 0.8, minimum=0.25), 0.8)
        self.assertEqual(config_mod._parse_int_set("1,abc,2,-100"), {1, 2, -100})

    def test_hook_server_refuses_non_loopback_without_token(self) -> None:
        cfg = config_mod.Config(
            bot_token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
            hook_server_host="0.0.0.0",
            hook_server_token="",
        )
        srv = hook_server.HookServer(cfg, AsyncMock())
        with self.assertRaises(ValueError):
            asyncio.run(srv.start())

    def test_loopback_check(self) -> None:
        self.assertTrue(hook_server._is_loopback_host("127.0.0.1"))
        self.assertTrue(hook_server._is_loopback_host("localhost"))
        self.assertTrue(hook_server._is_loopback_host("::1"))
        self.assertFalse(hook_server._is_loopback_host("0.0.0.0"))


class StateTests(unittest.TestCase):
    def test_corrupt_state_backed_up_and_send_temp_media_persists(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "state.json"
            p.write_text("{corrupt", encoding="utf-8")
            st = state_mod.BridgeState(p, default_send_temp_media=False)
            self.assertFalse(p.exists())
            backups = list(Path(td).glob("state.json.corrupt.*"))
            self.assertEqual(len(backups), 1)
            self.assertFalse(st.send_temp_media)
            st.save()
            reloaded = state_mod.BridgeState(p, default_send_temp_media=True)
            self.assertFalse(reloaded.send_temp_media)
            self.assertTrue(reloaded.has_persisted_key("send_temp_media"))

    def test_bounded_tokens_and_step_set(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st = state_mod.BridgeState(Path(td) / "state.json")
            m: dict[str, str] = {}
            for i in range(10):
                st.set_bounded_token(m, f"k{i}", f"v{i}", max_size=5)
            self.assertEqual(list(m.keys()), ["k5", "k6", "k7", "k8", "k9"])
            self.assertTrue(st.mark_step_sent("s1"))
            self.assertFalse(st.mark_step_sent("s1"))
            self.assertTrue(st.was_step_sent("s1"))


class FormattingTests(unittest.TestCase):
    def test_split_markdown_no_infinite_loop_and_strict_budget(self) -> None:
        def _timeout(_sig, _frm):
            raise TimeoutError("split_markdown_to_mdv2 looped")

        old = signal.signal(signal.SIGALRM, _timeout)
        signal.alarm(2)
        try:
            chunks = formatting.split_markdown_to_mdv2("```python\n" + "x" * 500 + "\n```", max_utf16=310)
            self.assertTrue(all(formatting.utf16_len(c) <= 310 for c in chunks))
            chunks2 = formatting.split_markdown_to_mdv2("a_" * 200, header_prefix_mdv2="H" * 3750, max_utf16=3850)
            self.assertTrue(all(formatting.utf16_len(c) <= 3850 for c in chunks2))
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old)

    def test_checklist_and_split_text_utf16(self) -> None:
        steps = [{"title": "🚀" * 60 + "_(a.b)", "status": "in_progress"}]
        out = formatting.format_checklist_mdv2(steps, max_utf16=40)
        self.assertLessEqual(formatting.utf16_len(out), 40)
        self.assertFalse(out.endswith("\\"))
        chunks = formatting.split_text("😀" * 2500, limit=3900)
        self.assertTrue(all(formatting.utf16_len(c) <= 3900 for c in chunks))

    def test_inline_backticks_and_fallback_and_filename(self) -> None:
        md = "```inline``` after\nMore **bold**"
        res = formatting.markdown_to_mdv2(md)
        self.assertNotIn("```inline\n", res)
        plain = formatting.mdv2_to_plain_fallback("**>line1\nline2||\nnext")
        self.assertNotIn("||", plain)
        safe = formatting.sanitize_filename("a" * 150 + ".tar.gz")
        self.assertLessEqual(len(safe), 120)
        self.assertTrue(safe.endswith(".tar.gz"))


class WatcherSecurityAndRecoveryTests(unittest.TestCase):
    def test_symlink_and_media_containment_and_archive_annotation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            conv_id = "conv-1"
            conv_dir = data_dir / "brain" / conv_id
            conv_dir.mkdir(parents=True)
            secret = root / ".env"
            secret.write_text("SECRET=1", encoding="utf-8")
            link = conv_dir / "evil.png"
            link.symlink_to(secret)
            ann_dir = data_dir / "annotations"
            ann_dir.mkdir(parents=True)
            (ann_dir / f"{conv_id}.pbtxt").write_text('title:"t" archived:true\n', encoding="utf-8")

            cfg = config_mod.Config(
                bot_token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                data_dir=data_dir,
                runtime_dir=root / "rt",
                inbox_dir=root / "rt" / "inbox",
                state_file=root / "rt" / "state.json",
            )
            st = state_mod.BridgeState(cfg.state_file)
            w = watcher_mod.TranscriptWatcher(cfg, st, AsyncMock())
            self.assertTrue(w._should_skip_artifact(link, conv_dir))
            self.assertIsNone(w._validate_media_path(str(secret), conv_dir, True))
            self.assertTrue(w._is_conv_archived(conv_id))

    def test_sqlite_uri_special_chars_and_chunking(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "dir#with?chars"
            data_dir.mkdir(parents=True)
            db = data_dir / "conversation_summaries.db"
            con = sqlite3.connect(db)
            con.execute(
                "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, "
                "workspace_uris TEXT, status TEXT, not_fully_idle INTEGER, non_top_level INTEGER, "
                "parent_conversation_id TEXT, spawner_conversation_id TEXT, agent_name TEXT, "
                "killed INTEGER, step_count INTEGER)"
            )
            con.execute(
                "INSERT INTO conversation_summaries VALUES ('c1','T','[]','IDLE',0,0,'','','',0,1)"
            )
            con.commit()
            con.close()
            cfg = config_mod.Config(
                bot_token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                data_dir=data_dir,
                runtime_dir=Path(td) / "rt",
                inbox_dir=Path(td) / "rt/inbox",
                state_file=Path(td) / "rt/state.json",
            )
            w = watcher_mod.TranscriptWatcher(cfg, state_mod.BridgeState(cfg.state_file), AsyncMock())
            ids = [f"x{i}" for i in range(1100)] + ["c1"]
            metas = w.get_conversations_meta_map(ids)
            self.assertIn("c1", metas)


class IdeControllerAndSyncTests(unittest.TestCase):
    def test_strict_resolve_target_window_and_osascript_separator(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = config_mod.Config(
                bot_token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                projects_roots=[root / "repos"],
                browser_default_dir=root / "repos",
                allow_unrestricted_fs=False,
                runtime_dir=root / "rt",
                inbox_dir=root / "rt/inbox",
                state_file=root / "rt/state.json",
            )
            (root / "repos").mkdir(parents=True)
            ide = ide_controller.IDEController(cfg)
            wins = [
                ide_controller.IDEWindow(index=1, title="Other", project_name="Other", project_path="/r/Other"),
            ]
            self.assertIsNone(ide.resolve_target_window(wins, "MissingRepo", 1))
            rc, out, _ = ide._run_osascript(
                "function run(argv){ return JSON.stringify(argv); }",
                ["-e", "1+1"],
                lang="JavaScript",
            )
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out), ["-e", "1+1"])

    def test_realtime_sync_off_loop_stop_and_monitor_race(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = config_mod.Config(
                bot_token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                data_dir=root / "data",
                runtime_dir=root / "rt",
                inbox_dir=root / "rt/inbox",
                state_file=root / "rt/state.json",
            )
            mon = realtime_sync.MacWindowMonitor("Antigravity IDE", lambda _: None)
            mon.stop()
            mon.start()
            self.assertIsNone(mon._thread)

            rs = realtime_sync.RealtimeSync(
                cfg,
                on_transcript_event=lambda _: None,
                on_chat_event=lambda _: None,
                on_window_event=lambda _: None,
            )
            t = threading.Thread(target=rs.stop)
            t.start()
            t.join(timeout=2)
            self.assertFalse(t.is_alive())

    def test_mac_ax_bucket_set_and_cf_bag_cleanup(self) -> None:
        released: list[int] = []
        objc_released: list[int] = []

        class FakeCF:
            def CFRetain(self, ptr: int) -> int:
                return ptr + 100

            def CFRelease(self, ptr: int) -> None:
                released.append(ptr)

        class FakeAX:
            def cf_hash(self, _ptr: int) -> int:
                return 7  # force hash collision

            def is_same_element(self, a: int, b: int) -> bool:
                return (a % 10) == (b % 10)

        s = mac_ax._ElementBucketSet(FakeAX())
        s.add(11)
        s.add(21)  # equal to 11
        s.add(12)  # same hash bucket, distinct element
        self.assertIn(31, s)
        self.assertIn(42, s)
        self.assertNotIn(43, s)
        s.pop(11)
        self.assertNotIn(31, s)
        self.assertIn(12, s)

        with self.assertRaises(RuntimeError):
            with mac_ax._CFBag(FakeCF(), objc_released.append) as bag:
                bag.own(1)
                self.assertEqual(bag.retain(2), 102)
                bag.own_objc(5)
                raise RuntimeError("boom")
        self.assertEqual(released, [102, 1])
        self.assertEqual(objc_released, [5])

    def test_ide_controller_native_ax_integration_and_no_double_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = config_mod.Config(
                bot_token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                runtime_dir=root / "rt",
                inbox_dir=root / "rt/inbox",
                state_file=root / "rt/state.json",
            )
            ide = ide_controller.IDEController(cfg)

            # paste_submit TIMEOUT returns clear Russian error and never falls back to JXA
            with (
                patch.object(mac_ax, "is_available", return_value=True),
                patch.object(
                    mac_ax,
                    "paste_submit",
                    return_value={"ok": False, "error": "TIMEOUT", "walk": {"visited": 100, "truncated": True, "reason": "timeout"}},
                ) as mock_native,
                patch.object(ide, "_run_osascript") as mock_osa,
            ):
                ok, msg = ide._run_paste_submit_jxa("Proj", "cmd+l", True, True, "ctrl+enter", True)
                self.assertFalse(ok)
                self.assertIn("Таймаут", msg)
                mock_native.assert_called_once()
                mock_osa.assert_not_called()

            # Mutating exception in native AX never double-executes via JXA
            with (
                patch.object(mac_ax, "is_available", return_value=True),
                patch.object(mac_ax, "paste_submit", side_effect=RuntimeError("boom")),
                patch.object(ide, "_run_osascript") as mock_osa,
            ):
                ok, msg = ide._run_paste_submit_jxa("Proj", "cmd+l", True, True, "ctrl+enter", True)
                self.assertFalse(ok)
                self.assertIn("boom", msg)
                mock_osa.assert_not_called()

            # list_windows TIMEOUT falls through to System Events AppleScript, skipping slow JXA
            with (
                patch.object(mac_ax, "is_available", return_value=True),
                patch.object(mac_ax, "list_windows", return_value={"ok": False, "error": "TIMEOUT"}),
                patch.object(ide, "_run_osascript", return_value=(0, "Proj\n", "")) as mock_osa,
            ):
                wins, ok = ide.list_windows_checked_sync()
                self.assertTrue(ok)
                self.assertEqual([w.title for w in wins], ["Proj"])
                mock_osa.assert_called_once()
                self.assertEqual(mock_osa.call_args.kwargs.get("strip"), False)

            # read_chat_state with native window not found does NOT retry via JXA
            with (
                patch.object(mac_ax, "is_available", return_value=True),
                patch.object(
                    mac_ax,
                    "read_chat_state",
                    return_value={"ok": False, "window_title": "Missing", "reason": "unavailable"},
                ),
                patch.object(ide, "_run_osascript") as mock_osa,
            ):
                st = ide._read_chat_state_sync("Missing")
                self.assertFalse(st["ok"])
                self.assertEqual(st["reason"], "unavailable")
                mock_osa.assert_not_called()

            # read_chat_state when mac_ax is unavailable falls back to JXA
            with (
                patch.object(mac_ax, "is_available", return_value=False),
                patch.object(
                    ide,
                    "_run_osascript",
                    return_value=(0, json.dumps({"ok": True, "conversation": "Chat"}), ""),
                ) as mock_osa,
            ):
                st = ide._read_chat_state_sync("Proj")
                self.assertTrue(st["ok"])
                self.assertEqual(st["conversation"], "Chat")
                mock_osa.assert_called_once()

    def test_ide_controller_serializes_list_windows_and_read_chat_state(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                cfg = config_mod.Config(
                    bot_token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                    runtime_dir=root / "rt",
                    inbox_dir=root / "rt/inbox",
                    state_file=root / "rt/state.json",
                )
                ide = ide_controller.IDEController(cfg)
                order: list[str] = []

                def fake_list() -> tuple[list[ide_controller.IDEWindow], bool]:
                    order.append("list_start")
                    import time as _t

                    _t.sleep(0.05)
                    order.append("list_end")
                    return [], True

                def fake_state(_title: str | None) -> dict[str, object]:
                    order.append("state_start")
                    import time as _t

                    _t.sleep(0.05)
                    order.append("state_end")
                    return {"ok": True}

                with (
                    patch.object(ide, "list_windows_checked_sync", side_effect=fake_list),
                    patch.object(ide, "_read_chat_state_sync", side_effect=fake_state),
                ):
                    await asyncio.gather(
                        ide.list_windows_checked(),
                        ide.read_chat_state("Proj"),
                    )
                self.assertIn(
                    order,
                    [
                        ["list_start", "list_end", "state_start", "state_end"],
                        ["state_start", "state_end", "list_start", "list_end"],
                    ],
                )

        asyncio.run(_run())


class HandlersAndBotTests(unittest.IsolatedAsyncioTestCase):
    async def test_handlers_auth_and_new_chat_filter_and_thread_norm(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = config_mod.Config(
                bot_token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                allowed_user_ids={1},
                forum_chat_id=-1001,
                data_dir=root / "data",
                runtime_dir=root / "rt",
                inbox_dir=root / "rt/inbox",
                state_file=root / "rt/state.json",
            )
            st = state_mod.BridgeState(cfg.state_file)
            h = handlers.BotHandlers(
                bot=SimpleNamespace(),
                cfg=cfg,
                state=st,
                ide=SimpleNamespace(),
                watcher=SimpleNamespace(),
            )
            self.assertIsNone(handlers._normalize_thread_id(1))
            self.assertEqual(handlers._normalize_thread_id(42), 42)
            self.assertTrue(
                handlers._contains_new_chat_command(
                    "😀 /new_chat", [MessageEntity(type="bot_command", offset=3, length=9)]
                )
            )
            self.assertTrue(handlers._contains_new_chat_command("/panel /new_chat"))
            self.assertFalse(handlers._contains_new_chat_command("Исправь команду new_chat"))
            foreign_group_msg = SimpleNamespace(
                from_user=SimpleNamespace(id=1),
                chat=SimpleNamespace(id=-9999, type="supergroup"),
                reply=AsyncMock(),
                answer=AsyncMock(),
            )
            self.assertFalse(await h._guard_message(foreign_group_msg))
            self.assertNotIn(-9999, st.chat_ids)

    async def test_ide_control_commands_never_forwarded_as_prompts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = config_mod.Config(
                bot_token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                allowed_user_ids={1},
                forum_chat_id=-1001,
                data_dir=root / "data",
                runtime_dir=root / "rt",
                inbox_dir=root / "rt/inbox",
                state_file=root / "rt/state.json",
            )
            st = state_mod.BridgeState(cfg.state_file)
            st.window_topics["/r"] = {"thread_id": 42, "title": "Proj", "closed": False}
            ide = SimpleNamespace(
                paste_text_to_prompt=AsyncMock(return_value=(True, "Proj")),
                paste_file_to_prompt=AsyncMock(return_value=(True, "Proj")),
            )
            h = handlers.BotHandlers(
                bot=SimpleNamespace(get_file=AsyncMock(), download_file=AsyncMock()),
                cfg=cfg,
                state=st,
                ide=ide,
                watcher=SimpleNamespace(),
            )
            h.send_temp_info = AsyncMock()

            # All slash IDE commands (anywhere, any case, @mention, trailing punctuation)
            for cmd in sorted(handlers.IDE_CONTROL_COMMANDS):
                self.assertEqual(handlers._find_ide_command(f"/{cmd}"), f"/{cmd}")
                self.assertEqual(handlers._find_ide_command(f"Привет /{cmd.upper()}!"), f"/{cmd}")
                self.assertEqual(handlers._find_ide_command(f"😀 /{cmd}@otherbot"), f"/{cmd}")
                self.assertEqual(handlers._find_ide_command(f"/{cmd}."), f"/{cmd}")
            self.assertEqual(
                handlers._find_ide_command(
                    "😀 /stop", [MessageEntity(type="bot_command", offset=3, length=5)]
                ),
                "/stop",
            )
            self.assertEqual(
                handlers._find_ide_command(
                    "😀 /stopgen", [MessageEntity(type="bot_command", offset=3, length=8)]
                ),
                "/stopgen",
            )

            # Bare unambiguous command identifiers
            for bare in ("new_chat", "new_window", "sync_topics", "stopgen"):
                self.assertEqual(handlers._find_ide_command(bare), f"/{bare}")
                self.assertEqual(handlers._find_ide_command(f"{bare}@mybot"), f"/{bare}")

            # Reply keyboard buttons (with stripped variation selectors, spacing, embedded)
            for btn in handlers.IDE_CONTROL_BUTTONS:
                self.assertEqual(handlers._find_ide_command(btn), btn)
                self.assertEqual(handlers._find_ide_command(f"текст\n{btn}"), btn)
            self.assertEqual(
                handlers._find_ide_command(handlers.BTN_MORE.replace("\ufe0f", "")),
                handlers.BTN_MORE,
            )

            # Legitimate prompts, paths, URLs, filenames, Antigravity slash commands, plain words
            allowed_samples = [
                "/plan составь план",
                "/goal доведи до конца",
                "/compact сожми контекст",
                "/Users/me/model/weights.pt",
                "/model/weights.pt",
                "/model.py",
                "/open/index.html",
                "/status/health",
                "./stop",
                "../clear",
                "~/files",
                "https://example.com/status",
                "http://localhost:8080/panel",
                "/open-api",
                "/draft-v2",
                "/stopped",
                "/models",
                "stop",
                "help",
                "open",
                "clear",
                "Исправь команду new_chat",
                "Пульт управления готов",
            ]
            for sample in allowed_samples:
                self.assertIsNone(handlers._find_ide_command(sample), f"False positive for: {sample!r}")

            # Guard blocks entity even on path-like boundaries
            self.assertIsNone(
                handlers._find_ide_command(
                    "/model/weights.pt",
                    [MessageEntity(type="bot_command", offset=0, length=6)],
                )
            )
            self.assertIsNone(
                handlers._find_ide_command(
                    "/model.py",
                    [MessageEntity(type="bot_command", offset=0, length=6)],
                )
            )

            # End-to-end forwarding rejection: topic text, DM /draft, attachment caption, custom answer
            topic_msg = SimpleNamespace(
                chat=SimpleNamespace(id=-1001, type="supergroup"),
                from_user=SimpleNamespace(id=1),
                message_id=10,
                message_thread_id=42,
                text="проверь /panel",
                entities=[MessageEntity(type="bot_command", offset=8, length=6)],
            )
            self.assertFalse(await h._forward_text_to_ide(topic_msg, topic_msg.text))
            ide.paste_text_to_prompt.assert_not_called()

            draft_msg = SimpleNamespace(
                chat=SimpleNamespace(id=-1001, type="supergroup"),
                from_user=SimpleNamespace(id=1),
                message_id=11,
                message_thread_id=42,
                text="/draft /stop",
                entities=[MessageEntity(type="bot_command", offset=0, length=6)],
            )
            self.assertFalse(
                await h._forward_text_to_ide(draft_msg, "/stop", submit_override=False)
            )
            ide.paste_text_to_prompt.assert_not_called()

            dm_msg = SimpleNamespace(
                chat=SimpleNamespace(id=1, type="private"),
                from_user=SimpleNamespace(id=1),
                message_id=12,
                message_thread_id=None,
                text="привет /model",
                entities=[MessageEntity(type="bot_command", offset=7, length=6)],
            )
            self.assertFalse(
                await h._forward_text_to_ide(dm_msg, dm_msg.text, allow_dm_in_forum_mode=True)
            )
            ide.paste_text_to_prompt.assert_not_called()

            att_msg = SimpleNamespace(
                chat=SimpleNamespace(id=-1001, type="supergroup"),
                from_user=SimpleNamespace(id=1),
                message_id=13,
                message_thread_id=42,
                caption="вот скрин /mode",
                caption_entities=[MessageEntity(type="bot_command", offset=10, length=5)],
                photo=[SimpleNamespace(file_id="f1")],
                document=None,
                video=None,
                audio=None,
                voice=None,
                sticker=None,
            )
            await h._download_and_paste_attachment(att_msg)
            h.bot.get_file.assert_not_called()
            ide.paste_file_to_prompt.assert_not_called()

            # Button label inside handle_text is rejected before awaiting_custom_answer_for
            st.awaiting_custom_answer_for[1] = {
                "qid": "q1",
                "chat_id": -1001,
                "thread_id": 42,
                "ts": 10**12,
            }
            # Every registered Command(...) / CommandStart(...) handler must be listed in IDE_CONTROL_COMMANDS
            registered_cmds: set[str] = set()
            for hr in h.router.message.handlers:
                for flt in hr.filters:
                    cb = getattr(flt, "callback", None)
                    cmds = getattr(cb, "commands", None)
                    if cmds:
                        for c in cmds:
                            registered_cmds.add(str(c).casefold())
            self.assertTrue(registered_cmds, "Expected registered command handlers")
            self.assertEqual(registered_cmds, set(handlers.IDE_CONTROL_COMMANDS))

            btn_msg = SimpleNamespace(
                chat=SimpleNamespace(id=-1001, type="supergroup"),
                from_user=SimpleNamespace(id=1),
                message_id=14,
                message_thread_id=42,
                text="текст " + handlers.BTN_QUOTA,
                entities=None,
            )
            handle_text_cb = next(
                hr.callback for hr in h.router.message.handlers if hr.callback.__name__ == "handle_text"
            )
            await handle_text_cb(btn_msg)
            ide.paste_text_to_prompt.assert_not_called()
            self.assertIn(1, st.awaiting_custom_answer_for)

    async def test_bot_flood_cooldown_and_topic_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = config_mod.Config(
                bot_token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                allowed_user_ids={1},
                forum_chat_id=-1001,
                data_dir=root,
                runtime_dir=root / "rt",
                inbox_dir=root / "rt/inbox",
                state_file=root / "rt/state.json",
            )
            app = bot_mod.BridgeApp.__new__(bot_mod.BridgeApp)
            app.cfg = cfg
            app.state = state_mod.BridgeState(cfg.state_file)
            app.bot = SimpleNamespace(
                reopen_forum_topic=AsyncMock(
                    side_effect=TelegramRetryAfter(
                        ReopenForumTopic(chat_id=-1001, message_thread_id=10), "flood", 20
                    )
                ),
                send_message=AsyncMock(
                    side_effect=[
                        TelegramBadRequest(SendMessage(chat_id=-1001, text="x"), "message thread not found"),
                        SimpleNamespace(message_id=55, message_thread_id=222),
                    ]
                ),
                create_forum_topic=AsyncMock(),
            )
            app.ide = SimpleNamespace(list_windows_checked=AsyncMock(return_value=([], True)))
            app.watcher = SimpleNamespace(get_conversation_meta=lambda _: None)
            app._forum_flood_until = 0.0
            app._reopen_cooldown_until = {}
            app._topic_style_edit_skip = set()
            app._chat_inactive_ticks = {}
            app._topic_lock = asyncio.Lock()
            app._chain_last_msg = {}
            app._resolve_forum_dest = AsyncMock(return_value=(111, "chat", {"thread_id": 111}))

            self.assertFalse(await app._reopen_chat_topic("c1", {"thread_id": 10, "closed": True}))
            self.assertTrue(app._in_forum_flood_cooldown())

            app._forum_flood_until = 0.0
            app.state.chat_topics["c2"] = {"thread_id": 222, "closed": False, "window_key": "/r"}
            sent = await app._send_to_forum("c2", "hi")
            self.assertEqual(sent.message_thread_id, 222)
            app.bot.create_forum_topic.assert_not_called()

    async def test_eager_and_lazy_project_chat_topic_sync(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            brain_dir = data_dir / "brain"
            ann_dir = data_dir / "annotations"
            brain_dir.mkdir(parents=True)
            ann_dir.mkdir(parents=True)
            db = data_dir / "conversation_summaries.db"
            con = sqlite3.connect(db)
            con.execute(
                "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, "
                "workspace_uris TEXT, status TEXT, not_fully_idle INTEGER, non_top_level INTEGER, "
                "parent_conversation_id TEXT, spawner_conversation_id TEXT, agent_name TEXT, "
                "killed INTEGER, step_count INTEGER, last_modified_time TEXT)"
            )
            rows = [
                ("p1-old", "", '["file:///repos/proj1"]', "IDLE", 0, 0, "", "", "", 0, 5, "2026-12-28T10:00:00Z"),
                ("p1-new", "Chat New", '["file:///repos/proj1"]', "IDLE", 0, 0, "", "", "", 0, 3, "2026-12-28T12:00:00Z"),
                ("p1-arch", "Archived", '["file:///repos/proj1"]', "IDLE", 0, 0, "", "", "", 0, 2, "2026-12-28T11:00:00Z"),
                ("p1-sub", "Subagent", '["file:///repos/proj1"]', "IDLE", 0, 1, "p1-new", "", "research", 0, 4, "2026-12-28T12:05:00Z"),
                ("p2-a", "Other A", '["file:///repos/proj2"]', "IDLE", 0, 0, "", "", "", 0, 2, "2026-12-28T09:00:00Z"),
                ("p2-b", "Other B", '["file:///repos/proj2"]', "IDLE", 0, 0, "", "", "", 0, 2, "2026-12-28T11:00:00Z"),
                ("p2-prefix", "Prefix", '["file:///repos/proj2-copy"]', "IDLE", 0, 0, "", "", "", 0, 2, "2026-12-28T13:00:00Z"),
            ]
            con.executemany("INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            con.commit()
            con.close()
            for cid in ("p1-old", "p1-new", "p1-arch", "p2-a", "p2-b", "p2-prefix"):
                log_dir = brain_dir / cid / ".system_generated" / "logs"
                log_dir.mkdir(parents=True)
                (log_dir / "transcript.jsonl").write_text(
                    json.dumps({"type": "USER_INPUT", "content": f"hello {cid}"}) + "\n",
                    encoding="utf-8",
                )
            (ann_dir / "p1-arch.pbtxt").write_text("archived:true\n", encoding="utf-8")

            cfg = config_mod.Config(
                bot_token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                allowed_user_ids={1},
                forum_chat_id=-1001,
                data_dir=data_dir,
                runtime_dir=root / "rt",
                inbox_dir=root / "rt/inbox",
                state_file=root / "rt/state.json",
            )
            st = state_mod.BridgeState(cfg.state_file)
            st.conv_window_map["p1-old"] = "/repos/proj1"
            watcher = watcher_mod.TranscriptWatcher(cfg, st, AsyncMock())

            # Project listing filters exact path, subagents, and archived chats
            p1_list = watcher.list_project_conversations("/repos/proj1", limit=20)
            self.assertEqual([m.conv_id for m in p1_list], ["p1-new", "p1-old"])
            p2_list = watcher.list_project_conversations("/repos/proj2", limit=20)
            self.assertEqual([m.conv_id for m in p2_list], ["p2-b", "p2-a"])

            next_tid = [100]
            created_names: list[str] = []

            async def _fake_create_topic(**kwargs):
                tid = next_tid[0]
                next_tid[0] += 1
                created_names.append(kwargs["name"])
                return SimpleNamespace(message_thread_id=tid)

            app = bot_mod.BridgeApp.__new__(bot_mod.BridgeApp)
            app.cfg = cfg
            app.state = st
            app.watcher = watcher
            app.bot = SimpleNamespace(
                create_forum_topic=AsyncMock(side_effect=_fake_create_topic),
                edit_forum_topic=AsyncMock(),
                close_forum_topic=AsyncMock(),
                reopen_forum_topic=AsyncMock(),
                send_message=AsyncMock(return_value=SimpleNamespace(message_id=1)),
                get_forum_topic_icon_stickers=AsyncMock(return_value=[]),
            )
            app._topic_icon_emoji_map = {}
            app._topic_icons_loaded = True
            app._topic_icons_retry_after = 0.0
            app._forum_flood_until = 0.0
            app._reopen_cooldown_until = {}
            app._topic_style_edit_skip = set()
            app._window_missing_ticks = {}
            app._chat_inactive_ticks = {}
            app._topic_lock = asyncio.Lock()
            app._topic_sync_lock = asyncio.Lock()

            win1 = ide_controller.IDEWindow(
                index=1, title="proj1", project_name="proj1", project_path="/repos/proj1"
            )
            win2 = ide_controller.IDEWindow(
                index=2, title="proj2", project_name="proj2", project_path="/repos/proj2"
            )
            ws_last_map = {"/repos/proj1": "p1-new", "/repos/proj2": "p2-b"}
            app.ide = SimpleNamespace(
                list_windows_checked=AsyncMock(return_value=([win1], True)),
                list_windows=AsyncMock(return_value=[win1]),
                read_workspace_last_conversations=AsyncMock(side_effect=lambda: dict(ws_last_map)),
            )

            # Initial sync: proj1 becomes eager -> BOTH p1-old (oldest first, fallback title) and p1-new created
            await app.sync_window_topics()
            self.assertEqual(st.eager_chat_sync_keys, {"/repos/proj1"})
            self.assertIn("p1-old", st.chat_topics)
            self.assertIn("p1-new", st.chat_topics)
            self.assertNotIn("p1-arch", st.chat_topics)
            self.assertNotIn("p1-sub", st.chat_topics)
            self.assertEqual(st.chat_topics["p1-old"]["title"], "hello p1-old")
            self.assertLess(st.chat_topics["p1-old"]["thread_id"], st.chat_topics["p1-new"]["thread_id"])
            self.assertFalse(st.chat_topics["p1-old"]["closed"])
            self.assertFalse(st.chat_topics["p1-new"]["closed"])

            # Opening proj2 creates only the active chat p2-b lazily (NOT p2-a)
            app.ide.list_windows_checked = AsyncMock(return_value=([win1, win2], True))
            app.ide.list_windows = AsyncMock(return_value=[win1, win2])
            await app.sync_window_topics()
            self.assertIn("p2-b", st.chat_topics)
            self.assertNotIn("p2-a", st.chat_topics)
            # Switching proj1 to p1-old does NOT close p1-new
            ws_last_map["/repos/proj1"] = "p1-old"
            await app.sync_window_topics()
            self.assertFalse(st.chat_topics["p1-new"]["closed"])
            # Opening p2-a in proj2 lazily creates p2-a while keeping p2-b open
            ws_last_map["/repos/proj2"] = "p2-a"
            await app.sync_window_topics()
            self.assertIn("p2-a", st.chat_topics)
            self.assertFalse(st.chat_topics["p2-b"]["closed"])

            # Pending /new_chat topic must not be hijacked by prev_last_conv_id
            st.pending_chat_topics["/repos/proj1"] = {
                "thread_id": 999,
                "window_key": "/repos/proj1",
                "prev_last_conv_id": "p1-old",
                "has_sent_message": False,
                "sent_at": 0.0,
            }
            self.assertIsNone(app._find_pending_for_window_locked("/repos/proj1", conv_id="p1-old"))

            # Closing proj2 closes its chat topics; reopening proj2 reopens them (separate minute window)
            app._forum_op_timestamps.clear()
            app.ide.list_windows_checked = AsyncMock(return_value=([win1], True))
            await app.sync_window_topics(force_close=True)
            self.assertTrue(st.chat_topics["p2-a"]["closed"])
            self.assertTrue(st.chat_topics["p2-b"]["closed"])
            self.assertFalse(st.chat_topics["p1-new"]["closed"])
            app.ide.list_windows_checked = AsyncMock(return_value=([win1, win2], True))
            await app.sync_window_topics()
            self.assertFalse(st.chat_topics["p2-a"]["closed"])
            self.assertFalse(st.chat_topics["p2-b"]["closed"])

            # Reopening a topic that was deleted in Telegram (TOPIC_ID_INVALID) recreates it cleanly
            old_p2a_tid = st.chat_topics["p2-a"]["thread_id"]
            st.chat_topics["p2-a"]["closed"] = True
            app.bot.reopen_forum_topic = AsyncMock(
                side_effect=TelegramBadRequest(
                    ReopenForumTopic(chat_id=-1001, message_thread_id=old_p2a_tid),
                    "TOPIC_ID_INVALID",
                )
            )
            await app.sync_window_topics()
            self.assertFalse(st.chat_topics["p2-a"]["closed"])
            self.assertNotEqual(st.chat_topics["p2-a"]["thread_id"], old_p2a_tid)

            # Legacy conv_window_map without chat_topics no longer dumps into window topic
            tid_res, kind_res, _ = await app._resolve_forum_dest("p2-prefix")
            self.assertEqual(kind_res, "chat")
            self.assertIn("p2-prefix", st.chat_topics)
            self.assertNotEqual(tid_res, st.window_topics["/repos/proj1"]["thread_id"])

    async def test_forum_chats_menu_quota_isolation_clear_and_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            f1 = data_dir / "brain" / "c1" / "a.txt"
            f2 = data_dir / "brain" / "c2" / "b.txt"
            f1.parent.mkdir(parents=True)
            f2.parent.mkdir(parents=True)
            f1.write_text("1", encoding="utf-8")
            f2.write_text("2", encoding="utf-8")

            cfg = config_mod.Config(
                bot_token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                allowed_user_ids={1},
                forum_chat_id=-1001,
                data_dir=data_dir,
                runtime_dir=root / "rt",
                inbox_dir=root / "rt/inbox",
                state_file=root / "rt/state.json",
            )
            st = state_mod.BridgeState(cfg.state_file)
            st.selected_conversation_id = "stale-conv"
            st.last_attachments = [str(f1), str(f2)]
            st.window_topics["/repos/p1"] = {
                "thread_id": 5,
                "title": "p1",
                "project_name": "p1",
                "project_path": "/repos/p1",
                "closed": False,
            }
            st.window_topics["/repos/p2"] = {
                "thread_id": 6,
                "title": "p2",
                "project_name": "p2",
                "project_path": "/repos/p2",
                "closed": False,
            }
            st.chat_topics["c1"] = {"thread_id": 10, "window_key": "/repos/p1", "title": "Chat 1", "closed": False}
            st.chat_topics["c2"] = {"thread_id": 20, "window_key": "/repos/p2", "title": "Chat 2", "closed": False}

            win1 = ide_controller.IDEWindow(index=1, title="p1", project_name="p1", project_path="/repos/p1")
            win2 = ide_controller.IDEWindow(index=2, title="p2", project_name="p2", project_path="/repos/p2")
            ide = SimpleNamespace(
                list_windows=AsyncMock(return_value=[win1, win2]),
                resolve_target_window=lambda wins, *_: wins[0],
                read_workspace_last_conversations=AsyncMock(return_value={"/repos/p1": "c1"}),
                read_chat_state=AsyncMock(return_value={"ok": True, "conversation": "Chat 1"}),
            )
            watcher = SimpleNamespace(
                list_project_conversations=lambda pp, limit=20: [
                    watcher_mod.ConversationMeta("c1", "Chat 1", "/repos/p1", "IDLE", False, False, "", "", "", False, 1),
                    watcher_mod.ConversationMeta("c3", "Chat 3", "/repos/p1", "IDLE", False, False, "", "", "", False, 1),
                ],
                get_conversation_title=lambda cid: f"Title-{cid}",
                get_conversation_context_stats=lambda cid: {
                    "conv_id": cid, "model": "m", "input_tokens": 10, "cache_read_tokens": 0,
                    "context_tokens": 10, "last_output_tokens": 1, "total_output_tokens": 1,
                    "user_messages": 1, "assistant_messages": 1, "total_steps": 2, "transcript_bytes": 10,
                },
                find_conversation_for_project=lambda *_: None,
            )
            on_open_topic = AsyncMock(return_value=(30, "https://t.me/c/1/30", True))
            h = handlers.BotHandlers(
                bot=SimpleNamespace(),
                cfg=cfg,
                state=st,
                ide=ide,
                watcher=watcher,
                on_open_chat_topic=on_open_topic,
            )
            h.send_temp_info = AsyncMock()
            h._fetch_quota_sync = lambda: (True, {"command": {"data": {"groups": []}}})

            # Forum mode ignores stale selected_conversation_id in /quota
            q_text, _ = await h._quota_and_context_text_and_kb(target_title="p1")
            self.assertIn("Title\\-c1", q_text)
            self.assertNotIn("stale\\-conv", q_text)

            # /chats in forum mode links existing topic c1 and offers lazy creation ctop: for c3
            _, chats_kb = await h._chats_text_and_kb(target_wkey="/repos/p1")
            flat_btns = [b for row in chats_kb.inline_keyboard for b in row]
            self.assertTrue(any(b.url and b.url.endswith("/10") for b in flat_btns))
            self.assertTrue(any(b.callback_data and b.callback_data.startswith("ctop:") for b in flat_btns))

            # /windows in forum mode exposes 🎯 button to change DM/General default target
            _, win_kb = await h._windows_text_and_kb()
            win_btns = [b for row in win_kb.inline_keyboard for b in row]
            self.assertTrue(any(b.callback_data and b.callback_data.startswith("win:") for b in win_btns))

            # /files filters strictly to topic conversation / window
            self.assertEqual([p.name for p in h._get_recent_existing_files(5, conv_id="c1")], ["a.txt"])
            self.assertEqual([p.name for p in h._get_recent_existing_files(5, window_key="/repos/p2")], ["b.txt"])

            # /clear in forum chat refuses honestly
            cmd_clear_cb = next(
                hr.callback for hr in h.router.message.handlers if hr.callback.__name__ == "cmd_clear"
            )
            await cmd_clear_cb(SimpleNamespace(
                from_user=SimpleNamespace(id=1),
                chat=SimpleNamespace(id=-1001, type="supergroup"),
                message_id=99,
                message_thread_id=10,
            ))
            sent_text = h.send_temp_info.call_args.args[1]
            self.assertIn("личном чате", sent_text)

    async def test_windows_menu_focus_buttons_forum_and_dm(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            w1 = ide_controller.IDEWindow(index=1, title="proj1", project_path="/repos/p1", project_name="p1")
            w2 = ide_controller.IDEWindow(index=2, title="proj2", project_path="/repos/p2", project_name="p2")
            st = state_mod.BridgeState(root / "rt/state.json")
            st.window_topics["/repos/p1"] = {"thread_id": 10, "title": "proj1"}
            st.window_topics["/repos/p2"] = {"thread_id": 20, "title": "proj2"}
            st.target_window_index = 1
            st.target_window_title = "proj1"

            ide = SimpleNamespace(
                list_windows=AsyncMock(return_value=[w1, w2]),
                resolve_target_window=lambda wins, _t, _i: wins[0] if wins else None,
                focus_window=AsyncMock(return_value=(True, "proj2")),
            )
            watcher = SimpleNamespace()
            bot = SimpleNamespace()

            # Forum mode: every window with topic URL gets a 🎯 Фокус button (including selected window)
            cfg_forum = config_mod.Config(
                bot_token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                allowed_user_ids={1},
                forum_chat_id=-1001,
                runtime_dir=root / "rt",
                inbox_dir=root / "rt/inbox",
                state_file=root / "rt/state.json",
            )
            hf = handlers.BotHandlers(bot, cfg_forum, st, ide, watcher)
            hf.send_temp_info = AsyncMock()
            hf._edit_mdv2 = AsyncMock()
            _, forum_kb = await hf._windows_text_and_kb()
            focus_btns = [
                b for row in forum_kb.inline_keyboard for b in row
                if b.text == "🎯 Фокус" and b.callback_data and b.callback_data.startswith("win:")
            ]
            self.assertEqual(len(focus_btns), 2)

            cb_switch = next(
                hr.callback for hr in hf.router.callback_query.handlers if hr.callback.__name__ == "cb_switch_win"
            )
            cb_msg = SimpleNamespace(chat=SimpleNamespace(id=-1001, type="supergroup"), message_id=50, message_thread_id=10)
            q_forum = SimpleNamespace(
                data=focus_btns[1].callback_data,
                from_user=SimpleNamespace(id=1),
                message=cb_msg,
                answer=AsyncMock(),
            )
            await cb_switch(q_forum)
            ide.focus_window.assert_awaited_with(index=2, title="proj2", restore_focus=False)
            self.assertEqual(st.target_window_index, 2)
            self.assertEqual(st.target_window_title, "proj2")

            # DM mode: every window gets both switch (win:) and focus-without-clear (winf:)
            ide.focus_window.reset_mock()
            cfg_dm = config_mod.Config(
                bot_token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                allowed_user_ids={1},
                forum_chat_id=None,
                runtime_dir=root / "rt",
                inbox_dir=root / "rt/inbox",
                state_file=root / "rt/state.json",
            )
            hd = handlers.BotHandlers(bot, cfg_dm, st, ide, watcher)
            hd.send_temp_info = AsyncMock()
            hd._edit_mdv2 = AsyncMock()
            hd.clear_chat_history = AsyncMock()
            hd.send_last_ide_messages = AsyncMock()
            _, dm_kb = await hd._windows_text_and_kb()
            dm_focus_btns = [
                b for row in dm_kb.inline_keyboard for b in row
                if b.text == "🎯 Фокус" and b.callback_data and b.callback_data.startswith("winf:")
            ]
            self.assertEqual(len(dm_focus_btns), 2)

            cb_switch_dm = next(
                hr.callback for hr in hd.router.callback_query.handlers if hr.callback.__name__ == "cb_switch_win"
            )
            q_dm = SimpleNamespace(
                data=dm_focus_btns[1].callback_data,
                from_user=SimpleNamespace(id=1),
                message=SimpleNamespace(chat=SimpleNamespace(id=1, type="private"), message_id=60, message_thread_id=None),
                answer=AsyncMock(),
            )
            await cb_switch_dm(q_dm)
            ide.focus_window.assert_awaited_with(index=2, title="proj2", restore_focus=False)
            hd.clear_chat_history.assert_not_awaited()
            hd.send_last_ide_messages.assert_not_awaited()

    async def test_chat_topic_routing_always_verifies_live_chat_and_fallback_title(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            st = state_mod.BridgeState(root / "rt/state.json")
            st.window_topics["/repos/proj"] = {"thread_id": 10, "title": "proj — main.py", "closed": False}
            st.chat_topics["cid-1"] = {
                "thread_id": 20,
                "window_key": "/repos/proj",
                "title": "Saved Chat Title",
                "closed": False,
            }
            cfg = config_mod.Config(
                bot_token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                allowed_user_ids={1},
                forum_chat_id=-1001,
                runtime_dir=root / "rt",
                inbox_dir=root / "rt/inbox",
                state_file=root / "rt/state.json",
            )
            ide = SimpleNamespace(
                # Stale workspaceStorage claims cid-1 is already active, yet live switch must still verify!
                read_workspace_last_conversations=AsyncMock(return_value={"/repos/proj": "cid-1"}),
                switch_to_conversation=AsyncMock(side_effect=[(False, "CONV_NOT_FOUND"), (True, "Saved Chat Title")]),
                paste_text_to_prompt=AsyncMock(return_value=(True, "proj — main.py")),
            )
            watcher = SimpleNamespace(
                get_conversation_meta=lambda _cid: SimpleNamespace(title="Updated DB Title"),
            )
            h = handlers.BotHandlers(SimpleNamespace(), cfg, st, ide, watcher)
            h.send_temp_info = AsyncMock()
            h._reply_mdv2 = AsyncMock()

            msg = SimpleNamespace(
                from_user=SimpleNamespace(id=1),
                chat=SimpleNamespace(id=-1001, type="supergroup"),
                message_id=77,
                message_thread_id=20,
                text="hello topic",
                entities=None,
            )
            ok = await h._forward_text_to_ide(msg, "hello topic")
            self.assertTrue(ok)
            self.assertEqual(ide.switch_to_conversation.await_count, 2)
            ide.switch_to_conversation.assert_any_await("proj — main.py", None, "Updated DB Title", project_name="proj")
            ide.switch_to_conversation.assert_any_await("proj — main.py", None, "Saved Chat Title", project_name="proj")
            ide.paste_text_to_prompt.assert_awaited_once()
            self.assertEqual(ide.paste_text_to_prompt.call_args.kwargs["target_title"], "proj — main.py")

    async def test_unmapped_forum_topic_never_falls_back_to_active_chat(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            st = state_mod.BridgeState(root / "rt/state.json")
            st.target_window_title = "proj — main.py"
            st.target_window_index = 1
            cfg = config_mod.Config(
                bot_token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                allowed_user_ids={1},
                forum_chat_id=-1001,
                runtime_dir=root / "rt",
                inbox_dir=root / "rt/inbox",
                state_file=root / "rt/state.json",
            )
            ide = SimpleNamespace(
                paste_text_to_prompt=AsyncMock(return_value=(True, "proj — main.py")),
                switch_to_conversation=AsyncMock(return_value=(True, "x")),
            )
            h = handlers.BotHandlers(SimpleNamespace(), cfg, st, ide, SimpleNamespace())
            h.send_temp_info = AsyncMock()

            msg = SimpleNamespace(
                from_user=SimpleNamespace(id=1),
                chat=SimpleNamespace(id=-1001, type="supergroup"),
                message_id=88,
                message_thread_id=893,
                text="Привет",
                entities=None,
            )
            ok = await h._forward_text_to_ide(msg, "Привет")
            self.assertFalse(ok)
            ide.paste_text_to_prompt.assert_not_awaited()
            h.send_temp_info.assert_awaited_once()
            self.assertIn("не привязан", h.send_temp_info.call_args.args[1])

            # General topic (thread_id=None or 1) still routes to default target window
            msg_general = SimpleNamespace(
                from_user=SimpleNamespace(id=1),
                chat=SimpleNamespace(id=-1001, type="supergroup"),
                message_id=89,
                message_thread_id=1,
                text="Привет",
                entities=None,
            )
            ok_gen = await h._forward_text_to_ide(msg_general, "Привет")
            self.assertTrue(ok_gen)
            ide.paste_text_to_prompt.assert_awaited_once()

    async def test_deleted_chat_deletes_topic_while_archived_only_closes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            brain_dir = data_dir / "brain"
            brain_dir.mkdir(parents=True)
            (brain_dir / "arch-1").mkdir()
            (data_dir / "conversation_summaries.db").write_text("", encoding="utf-8")

            cfg = config_mod.Config(
                bot_token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                allowed_user_ids={1},
                forum_chat_id=-1001,
                data_dir=data_dir,
                runtime_dir=root / "rt",
                inbox_dir=root / "rt/inbox",
                state_file=root / "rt/state.json",
            )
            st = state_mod.BridgeState(cfg.state_file)
            st.window_topics["/repo"] = {
                "thread_id": 5,
                "title": "repo",
                "project_name": "repo",
                "project_path": "/repo",
                "closed": False,
                "topic_name": "🔵 repo",
                "style_id": "blue_gem",
            }
            st.chat_topics["del-1"] = {
                "thread_id": 101,
                "window_key": "/repo",
                "title": "Deleted Chat",
                "topic_name": "🔵 💬 Deleted Chat",
                "closed": True,
                "seen_in_db": True,
                "created_at": 1.0,
            }
            st.chat_topics["arch-1"] = {
                "thread_id": 102,
                "window_key": "/repo",
                "title": "Archived Chat",
                "topic_name": "🔵 💬 Archived Chat",
                "closed": False,
                "seen_in_db": True,
                "created_at": 1.0,
            }
            st.conv_window_map["del-1"] = "/repo"
            st.checklist_messages["-1001:del-1"] = {"message_id": 9}

            arch_meta = watcher_mod.ConversationMeta(
                conv_id="arch-1",
                title="Archived Chat",
                workspace_path="/repo",
                status="IDLE",
                not_fully_idle=False,
                non_top_level=False,
                parent_conversation_id="",
                spawner_conversation_id="",
                agent_name="",
                killed=False,
                step_count=1,
                archived=True,
            )
            app = bot_mod.BridgeApp.__new__(bot_mod.BridgeApp)
            app.cfg = cfg
            app.state = st
            app.ide = SimpleNamespace(read_workspace_last_conversations=AsyncMock(return_value={}))
            app.bot = SimpleNamespace(
                delete_forum_topic=AsyncMock(return_value=True),
                close_forum_topic=AsyncMock(return_value=True),
                edit_forum_topic=AsyncMock(return_value=True),
                send_message=AsyncMock(return_value=SimpleNamespace(message_id=1)),
            )
            app._forum_flood_until = 0.0
            app._reopen_cooldown_until = {}
            app._topic_style_edit_skip = set()
            app._topic_icon_emoji_map = {}
            app._chat_inactive_ticks = {}
            app._window_missing_ticks = {}
            app._step_card_msg = {"del-1:1": 7}
            app._step_card_last_edit = {"del-1:1": 1.0}
            app._chain_last_msg = {("del-1", 101): 7}
            app._chain_msg_ids = {("del-1", 101): [7]}
            app._turn_user_msg_id = {("del-1", 101): 6}

            win = ide_controller.IDEWindow(index=1, title="repo", project_name="repo", project_path="/repo")

            # 1. Transient DB read failure (db_ok=False): never delete or close
            app.watcher = SimpleNamespace(
                list_project_conversations=lambda _pp, _lim=50: [],
                get_conversations_meta_map_checked=lambda _ids: ({}, False),
                get_conversation_title=lambda cid: cid[:8],
            )
            await app._sync_chat_topics_locked([win], True, {"/repo"}, ["/repo"])
            await app._sync_chat_topics_locked([win], True, {"/repo"}, ["/repo"])
            app.bot.delete_forum_topic.assert_not_called()
            app.bot.close_forum_topic.assert_not_called()

            # 2. DB readable: del-1 missing + no brain dir -> deleted on tick 2; arch-1 archived -> closed only
            app.watcher = SimpleNamespace(
                list_project_conversations=lambda _pp, _lim=50: [],
                get_conversations_meta_map_checked=lambda _ids: ({"arch-1": arch_meta}, True),
                get_conversation_title=lambda cid: cid[:8],
            )
            await app._sync_chat_topics_locked([win], True, {"/repo"}, ["/repo"])
            app.bot.delete_forum_topic.assert_not_called()
            app.bot.close_forum_topic.assert_not_called()

            await app._sync_chat_topics_locked([win], True, {"/repo"}, ["/repo"])
            app.bot.delete_forum_topic.assert_awaited_once_with(chat_id=-1001, message_thread_id=101)
            app.bot.close_forum_topic.assert_awaited_once_with(chat_id=-1001, message_thread_id=102)
            self.assertNotIn("del-1", st.chat_topics)
            self.assertNotIn("del-1", st.conv_window_map)
            self.assertNotIn("-1001:del-1", st.checklist_messages)
            self.assertEqual(app._step_card_msg, {})
            self.assertIn("arch-1", st.chat_topics)
            self.assertTrue(st.chat_topics["arch-1"]["closed"])

    def test_meta_map_checked_flags_missing_db(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = config_mod.Config(
                bot_token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                data_dir=root / "empty",
                runtime_dir=root / "rt",
                inbox_dir=root / "rt/inbox",
                state_file=root / "rt/state.json",
            )
            w = watcher_mod.TranscriptWatcher(cfg, state_mod.BridgeState(cfg.state_file), AsyncMock())
            metas, ok = w.get_conversations_meta_map_checked(["abc"])
            self.assertEqual(metas, {})
            self.assertFalse(ok)

    async def test_forum_rate_limiter_edit_deferred_and_step_card_pacing(self) -> None:
        from aiogram.methods import EditMessageText
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = config_mod.Config(
                bot_token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                allowed_user_ids={1},
                forum_chat_id=-1001,
                data_dir=root,
                runtime_dir=root / "rt",
                inbox_dir=root / "rt/inbox",
                state_file=root / "rt/state.json",
            )
            app = bot_mod.BridgeApp.__new__(bot_mod.BridgeApp)
            app.cfg = cfg
            app.state = state_mod.BridgeState(cfg.state_file)
            app.state.show_progress = True
            app._forum_flood_until = 0.0
            app._forum_op_timestamps = bot_mod.deque()
            app._forum_last_step_card_at = 0.0
            app._step_card_msg = {"c1:1": 77}
            app._step_card_last_edit = {"c1:1": 0.0}
            app._chain_msg_ids = {}
            app._chain_last_msg = {}
            app._turn_user_msg_id = {}
            app._send_to_forum = AsyncMock(return_value=SimpleNamespace(message_id=99, message_thread_id=10))
            app._resolve_forum_dest = AsyncMock(return_value=(10, "chat", {"thread_id": 10}))
            app.bot = SimpleNamespace(
                edit_message_text=AsyncMock(
                    side_effect=TelegramRetryAfter(
                        EditMessageText(chat_id=-1001, message_id=77, text="x"), "flood", 25
                    )
                ),
                send_message=AsyncMock(return_value=SimpleNamespace(message_id=123, message_thread_id=10)),
            )

            # Edit hits TelegramRetryAfter once: records cooldown and returns "deferred" (no sleep/retry)
            with patch("bot.asyncio.sleep", new_callable=AsyncMock) as sleep_mock:
                res = await app._edit_msg_result(-1001, 77, "hello", priority="low")
            self.assertEqual(res, "deferred")
            self.assertTrue(app._in_forum_flood_cooldown())
            self.assertEqual(app.bot.edit_message_text.await_count, 1)
            sleep_mock.assert_not_called()

            # While in cooldown, _edit_msg_result skips immediately and step_card keeps existing message_id
            res2 = await app._edit_msg_result(-1001, 77, "hello2", priority="low")
            self.assertEqual(res2, "deferred")
            self.assertEqual(app.bot.edit_message_text.await_count, 1)
            await app.on_watch_event(
                watcher_mod.WatchEvent(kind="step_card", conversation_id="c1", text="step update", step_id="c1:1")
            )
            self.assertEqual(app._step_card_msg.get("c1:1"), 77)
            app._send_to_forum.assert_not_called()

            # Low-priority checklist edit deferred preserves previous last_text and does not send replacement
            app.state.checklist_messages["-1001:c1"] = {
                "chat_id": -1001,
                "thread_id": 10,
                "message_id": 50,
                "pinned": True,
                "steps": [{"title": "a", "status": "in_progress"}],
                "all_terminal": False,
                "turn_closed": False,
                "last_text": "old",
                "updated_at": 1.0,
            }
            await app._upsert_checklist_message(
                -1001, "c1", 10, "new text", [{"title": "a", "status": "in_progress"}], False, is_forum=True
            )
            self.assertEqual(app.state.checklist_messages["-1001:c1"]["last_text"], "old")
            app._send_to_forum.assert_not_called()

            # Low-priority budget stops at 12, reserving slots up to 18 for high-priority sends
            app._forum_flood_until = 0.0
            app._forum_op_timestamps.clear()
            for _ in range(bot_mod._FORUM_RATE_LOW_MAX_OPS):
                self.assertTrue(app._try_acquire_forum_slot("low"))
            self.assertFalse(app._try_acquire_forum_slot("low"))
            sent = await app._send_msg_safe(-1001, "final reply", priority="high")
            self.assertIsNotNone(sent)
            self.assertEqual(app.bot.send_message.await_count, 1)

            # Global step-card spacing blocks a second step card immediately after the first
            app._forum_op_timestamps.clear()
            app._forum_last_step_card_at = 0.0
            app.bot.edit_message_text = AsyncMock(return_value=True)
            await app.on_watch_event(
                watcher_mod.WatchEvent(kind="step_card", conversation_id="c1", text="s1", step_id="c1:1")
            )
            await app.on_watch_event(
                watcher_mod.WatchEvent(kind="step_card", conversation_id="c2", text="s2", step_id="c2:1")
            )
            self.assertEqual(app.bot.edit_message_text.await_count, 1)
            app._send_to_forum.assert_not_called()

    async def test_delete_chain_messages_respects_flood_and_caps_fallback(self) -> None:
        from aiogram.methods import DeleteMessages

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = config_mod.Config(
                bot_token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                allowed_user_ids={1},
                forum_chat_id=-1001,
                data_dir=root,
                runtime_dir=root / "rt",
                inbox_dir=root / "rt/inbox",
                state_file=root / "rt/state.json",
            )
            app = bot_mod.BridgeApp.__new__(bot_mod.BridgeApp)
            app.cfg = cfg
            app._forum_flood_until = 0.0
            app._forum_op_timestamps = bot_mod.deque()
            app.bot = SimpleNamespace(
                delete_messages=AsyncMock(
                    side_effect=TelegramRetryAfter(
                        DeleteMessages(chat_id=-1001, message_ids=[1, 2]), "flood", 15
                    )
                ),
                delete_message=AsyncMock(),
            )
            await app._delete_chain_messages_safe(-1001, [1, 2, 3])
            self.assertTrue(app._in_forum_flood_cooldown())
            app.bot.delete_message.assert_not_called()

            # Already in cooldown: no Telegram calls at all
            app.bot.delete_messages.reset_mock()
            await app._delete_chain_messages_safe(-1001, [4, 5])
            app.bot.delete_messages.assert_not_called()

            # Non-flood BadRequest: fallback single deletes capped at _MAX_CHAIN_DELETE_FALLBACK
            app._forum_flood_until = 0.0
            app._forum_op_timestamps.clear()
            app.bot.delete_messages = AsyncMock(
                side_effect=TelegramBadRequest(
                    DeleteMessages(chat_id=-1001, message_ids=list(range(1, 31))), "bad request"
                )
            )
            await app._delete_chain_messages_safe(-1001, list(range(1, 31)))
            self.assertEqual(app.bot.delete_message.await_count, bot_mod._MAX_CHAIN_DELETE_FALLBACK)

    async def test_subagent_rate_limited_creation_and_deferred_delete_drain(self) -> None:
        import time

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = config_mod.Config(
                bot_token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                allowed_user_ids={1},
                forum_chat_id=-1001,
                data_dir=root,
                runtime_dir=root / "rt",
                inbox_dir=root / "rt/inbox",
                state_file=root / "rt/state.json",
            )
            app = bot_mod.BridgeApp.__new__(bot_mod.BridgeApp)
            app.cfg = cfg
            app.state = state_mod.BridgeState(cfg.state_file)
            app.state.subagent_topics["sub-1"] = {
                "thread_id": 555,
                "role": "worker",
                "parent_conv_id": "parent-1",
            }
            app._forum_flood_until = 0.0
            app._forum_op_timestamps = bot_mod.deque()
            app._deferred_topic_deletes = bot_mod.deque()
            app._topic_icons_loaded = True
            app._topic_icons_retry_after = 0.0
            app._topic_icon_emoji_map = {}
            app._reopen_cooldown_until = {}
            app._topic_style_edit_skip = set()
            app._chat_inactive_ticks = {}
            app._resolve_forum_dest = AsyncMock(return_value=(10, "chat", {"thread_id": 10}))
            app.bot = SimpleNamespace(
                create_forum_topic=AsyncMock(),
                delete_forum_topic=AsyncMock(),
                send_message=AsyncMock(),
            )

            # Exhaust low-priority budget -> subagent creation returns None without calling API
            for _ in range(bot_mod._FORUM_RATE_LOW_MAX_OPS):
                self.assertTrue(app._try_acquire_forum_slot("low"))
            meta = SimpleNamespace(non_top_level=True, parent_conversation_id="parent-1", spawner_conversation_id="", workspace_path="")
            created = await app._create_subagent_topic_locked("sub-2", "helper", "parent-1", meta=meta)
            self.assertIsNone(created)
            app.bot.create_forum_topic.assert_not_called()

            # Subagent finish during cooldown queues deletion and drains once cooldown ends
            app._forum_flood_until = time.monotonic() + 30.0
            await app._handle_subagent_finished(
                watcher_mod.WatchEvent(kind="subagent_finished", conversation_id="parent-1", subagent_id="sub-1", parent_conv_id="parent-1", text="done")
            )
            self.assertNotIn("sub-1", app.state.subagent_topics)
            self.assertEqual(list(app._deferred_topic_deletes), [555])
            app.bot.delete_forum_topic.assert_not_called()

            app._forum_flood_until = 0.0
            app._forum_op_timestamps.clear()
            await app._drain_deferred_topic_deletes()
            self.assertEqual(list(app._deferred_topic_deletes), [])
            app.bot.delete_forum_topic.assert_awaited_once_with(chat_id=-1001, message_thread_id=555)

    async def test_get_updates_retry_after_middleware_and_watchfiles_quiet(self) -> None:
        import logging
        from aiogram.methods import GetMe, GetUpdates
        from unittest.mock import patch

        self.assertGreaterEqual(logging.getLogger("watchfiles").level, logging.WARNING)
        self.assertGreaterEqual(bot_mod._POLLING_BACKOFF_CONFIG.max_delay, 30.0)

        mw = bot_mod._GetUpdatesRetryAfterMiddleware()
        method = GetUpdates(timeout=10)
        calls = 0

        async def _make_req(_bot, _method):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise TelegramRetryAfter(method, "flood", 5)
            return []

        with patch("bot.asyncio.sleep", new_callable=AsyncMock) as sleep_mock:
            res = await mw(_make_req, SimpleNamespace(), method)
        self.assertEqual(res, [])
        self.assertEqual(calls, 2)
        sleep_mock.assert_awaited_once_with(5.5)

        other_calls = 0

        async def _make_other(_bot, _method):
            nonlocal other_calls
            other_calls += 1
            raise TelegramRetryAfter(GetMe(), "flood", 5)

        with patch("bot.asyncio.sleep", new_callable=AsyncMock) as sleep_mock:
            with self.assertRaises(TelegramRetryAfter):
                await mw(_make_other, SimpleNamespace(), GetMe())
        self.assertEqual(other_calls, 1)
        sleep_mock.assert_not_called()


class ExtensionRuntimeTests(unittest.TestCase):
    def test_config_skip_dotenv_and_runtime_overrides(self) -> None:
        import os
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_file = root / ".env"
            env_file.write_text("TELEGRAM_BOT_TOKEN=999999:FROM_DOTENV_SHOULD_BE_IGNORED_123456\n", encoding="utf-8")
            rt_dir = root / "custom-rt"
            env = {
                "AG_TG_SKIP_DOTENV": "1",
                "AG_TG_RUNTIME_DIR": str(rt_dir),
                "TELEGRAM_BOT_TOKEN": "123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
            }
            with patch.dict(os.environ, env, clear=False):
                cfg = config_mod.load_config(env_path=env_file)
            self.assertEqual(cfg.bot_token, "123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
            self.assertEqual(cfg.runtime_dir, rt_dir.resolve())
            self.assertEqual(cfg.inbox_dir, rt_dir.resolve() / "inbox")
            self.assertEqual(cfg.state_file, rt_dir.resolve() / "state.json")
            self.assertTrue(rt_dir.is_dir())

    def test_secret_scrub_filter_redacts_tokens_and_tracebacks(self) -> None:
        import logging

        fake_tok = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefg"
        fake_hook = "my-hook-secret-123"
        fake_gh = "ghp_1234567890abcdefghijklmnopqr"
        flt = bot_mod._SecretScrubFilter((fake_tok, fake_hook))
        rec = logging.LogRecord(
            name="test",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="Failed GET https://api.telegram.org/bot%s/getMe hook=%s gh=%s",
            args=(fake_tok, fake_hook, fake_gh),
            exc_info=None,
        )
        self.assertTrue(flt.filter(rec))
        msg = rec.getMessage()
        self.assertNotIn(fake_tok, msg)
        self.assertNotIn(fake_hook, msg)
        self.assertNotIn(fake_gh, msg)
        self.assertIn("[REDACTED]", msg)

    def test_hook_forwarder_and_installer_target_file(self) -> None:
        import os
        import sys
        from unittest.mock import patch

        hooks_dir = str(Path(__file__).resolve().parent.parent / "hooks")
        if hooks_dir not in sys.path:
            sys.path.insert(0, hooks_dir)
        import hook_forwarder
        import install_hooks

        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "hook_target.json"
            target.write_text(
                json.dumps({"url": "http://127.0.0.1:9999/hook", "token": "loopback-tok"}),
                encoding="utf-8",
            )
            os.chmod(target, 0o644)
            with patch.dict(
                os.environ,
                {"AG_TG_HOOK_TARGET_FILE": str(target), "AG_TG_HOOK_URL": "", "HOOK_SERVER_TOKEN": ""},
                clear=False,
            ):
                self.assertEqual(hook_forwarder._resolve_target(), ("", ""))
            os.chmod(target, 0o600)
            with patch.dict(
                os.environ,
                {"AG_TG_HOOK_TARGET_FILE": str(target), "AG_TG_HOOK_URL": "", "HOOK_SERVER_TOKEN": ""},
                clear=False,
            ):
                url, token = hook_forwarder._resolve_target()
            self.assertEqual(url, "http://127.0.0.1:9999/hook")
            self.assertEqual(token, "loopback-tok")

            spec = install_hooks.build_hook_spec(
                Path("/opt/hooks/hook_forwarder.py"),
                python_bin="/usr/bin/python3",
                hook_target_file=target,
            )
            cmd = spec["Stop"][0]["command"]
            self.assertIn("AG_TG_HOOK_TARGET_FILE=", cmd)
            self.assertIn("/usr/bin/python3", cmd)
            self.assertIn("hook_forwarder.py", cmd)


if __name__ == "__main__":
    unittest.main()
