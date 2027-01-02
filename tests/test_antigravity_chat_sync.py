"""Antigravity 会话库提取、增量解析与同步采集器验证。"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from services.antigravity_chat_collector import AntigravityChatCollector
from services.antigravity_chat_sync_service import AntigravityChatSyncService
from services.chat_sync_state import ChatSyncState


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        chunk = value & 0x7F
        value >>= 7
        out.append(chunk | (0x80 if value else 0))
        if not value:
            return bytes(out)


def _bytes_field(field: int, payload: bytes) -> bytes:
    return _varint(field << 3 | 2) + _varint(len(payload)) + payload


def _int_field(field: int, value: int) -> bytes:
    return _varint(field << 3) + _varint(value)


def _step_time(seconds: int) -> bytes:
    return _bytes_field(5, _bytes_field(1, _int_field(1, seconds)))


def _user(text: str, seconds: int = 1794541874) -> bytes:
    return _bytes_field(19, _bytes_field(2, text.encode())) + _step_time(seconds)


def _assistant(text: str, thinking: str = "") -> bytes:
    payload = b""
    if thinking:
        payload += _bytes_field(20, _bytes_field(3, thinking.encode()))
    return payload + _bytes_field(20, _bytes_field(1, text.encode())) + _step_time(1794541885)


def _tool(command: str, output: str, summary: str = "查看状态") -> tuple[bytes, bytes]:
    metadata = _bytes_field(
        4,
        _bytes_field(2, command.encode())
        + _bytes_field(3, json.dumps({"toolSummary": summary}, ensure_ascii=False).encode()),
    )
    payload = _bytes_field(140, _bytes_field(2, _bytes_field(1, output.encode())))
    return metadata, payload


def _user_images(text: str, *paths: str) -> bytes:
    attachments = b"".join(
        _bytes_field(9, _bytes_field(1, b"image/png") + _bytes_field(5, path.encode())) for path in paths
    )
    return _bytes_field(19, _bytes_field(2, text.encode()) + attachments) + _step_time(1794541874)


def _generated_image(status: int, uri: str = "") -> tuple[bytes, bytes]:
    """生成图片的工具步骤；status 为 2 时仍在执行，尚无结果。"""
    metadata = _bytes_field(4, _bytes_field(2, b"generate_image"))
    result = _bytes_field(1, b"done" if uri else b"")
    if uri:
        media = _bytes_field(1, uri.encode()) + _bytes_field(2, b"image/png")
        result += _bytes_field(3, _bytes_field(10, _bytes_field(2, media)))
    return metadata, _int_field(4, status) + _bytes_field(140, _bytes_field(2, result))


def _create_db(path: Path, rows: list[tuple]) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "create table steps (idx integer, step_type integer, metadata blob, step_payload blob)"
        )
        connection.executemany("insert into steps values (?, ?, ?, ?)", rows)
        connection.commit()
    finally:
        connection.close()


class TestAntigravityChatSync(unittest.TestCase):
    def test_recent_targets_and_manual_follow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            desktop = root / "antigravity" / "conversations"
            cli = root / "antigravity-cli" / "conversations"
            desktop.mkdir(parents=True)
            cli.mkdir(parents=True)
            old, newer, terminal = desktop / "old.db", desktop / "new.db", cli / "term.db"
            for index, path in enumerate((old, newer, terminal)):
                _create_db(path, [(0, 14, b"", _user(path.stem)), (1, 15, b"", _assistant("完成"))])
                stamp = time.time() - 60 + index
                os.utime(path, (stamp, stamp))
            _create_db(desktop / "empty.db", [])
            (desktop / "broken.db").write_bytes(b"invalid")
            service = AntigravityChatSyncService((desktop, cli))
            self.assertEqual([c.source_id for c in service.list_recent_conversations()], ["new", "old"])
            self.assertEqual(service.list_recent_conversations(1), [("new", "new", newer, "antigravity")])
            self.assertEqual(service.list_recent_conversations(source_app=None)[0].db_path, terminal)
            self.assertEqual(service.read_conversation(terminal).source_app, "antigravity-cli")
            self.assertEqual(service.read_incremental(old)[0].source_app, "antigravity")

            state = ChatSyncState()
            collector = AntigravityChatCollector(service, state, follow_interval=1)
            collector.watch(service.read_conversation(terminal))
            baseline = {}
            self.assertEqual(dict(state.take_since(baseline))["status"]["source_app"], "antigravity-cli")
            self.assertTrue(collector.bind_target(old))
            status = dict(state.take_since(baseline))["status"]
            self.assertTrue(status["manual"])
            self.assertEqual((status["db_path"], status["source_app"]), (str(old), "antigravity"))
            self.assertFalse(collector.bind_target(desktop / "broken.db"))
            newest = desktop / "latest.db"
            _create_db(newest, [(0, 14, b"", _user("另一对话"))])
            stamp = time.time() + 60
            os.utime(newest, (stamp, stamp))
            collector.poll()
            self.assertNotIn("status", dict(state.take_since(baseline)))
            self.assertTrue(collector.bind_target(None))
            status = dict(state.take_since(baseline))["status"]
            self.assertFalse(status["manual"])
            self.assertEqual(status["source_id"], "latest")

    @unittest.skipUnless(os.name == "nt", "Windows 路径大小写匹配")
    def test_mixed_case_wal_counts_for_ranking_and_candidate_retention(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service = AntigravityChatSyncService((root,))
            db = root / "Example.db"
            wal = root / "example.db-wal"
            db.touch()
            wal.write_bytes(b"nonempty")
            now = time.time()
            os.utime(db, (now - 60, now - 60))
            for i in range(12):
                newer = root / f"other{i}.db"
                newer.touch()
                os.utime(newer, (now - 30, now - 30))
            os.utime(wal, (now, now))
            self.assertEqual(service.newest_path().name, db.name)
            # 即使活跃时间排到第 13 位，非空 WAL 也必须使该库进入并发会话探测。
            os.utime(wal, (now - 45, now - 45))
            self.assertIn(db, service.candidate_paths(12))
            wal.write_bytes(b"")
            os.utime(wal, (now + 30, now + 30))
            self.assertNotIn(db, service.candidate_paths(12))
            self.assertNotEqual(service.newest_path().name, db.name)

    def test_closed_wal_db_probe_does_not_create_sidecars_or_bump_ranking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            closed_wal_db = root / "old_cli.db"
            conn = sqlite3.connect(closed_wal_db)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute(
                    "create table steps (idx integer, step_type integer, status integer, metadata blob, step_payload blob)"
                )
                conn.execute("insert into steps values (0, 14, 3, ?, ?)", (b"", _user("你好")))
                conn.commit()
            finally:
                conn.close()
            old_ts = time.time() - 3600
            os.utime(closed_wal_db, (old_ts, old_ts))

            total, max_idx, has_running = AntigravityChatSyncService.probe_session_activity(closed_wal_db)
            self.assertEqual((total, max_idx, has_running), (1, 0, False))
            conv, cache = AntigravityChatSyncService.read_incremental(closed_wal_db)
            self.assertEqual(cache.rows, 1)
            self.assertEqual(conv.title, "你好")
            self.assertFalse(Path(f"{closed_wal_db}-wal").exists())
            self.assertFalse(Path(f"{closed_wal_db}-shm").exists())

    def test_extracts_messages_thinking_and_tool_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.db"
            user_payload = _user("示例问题")
            answer_payload = _assistant("示例回答", "思考示例")
            tool_metadata, tool_payload = _tool(
                "run_command", "Command exited with code 0. Command output: ok"
            )
            _create_db(
                path,
                [
                    (0, 14, b"", user_payload),
                    (1, 15, b"", answer_payload),
                    (2, 132, tool_metadata, tool_payload),
                    (3, 15, b"", b""),
                ],
            )

            conversation = AntigravityChatSyncService.read_conversation(path)
            self.assertEqual(
                [message.kind for message in conversation.messages],
                ["message", "thinking", "message", "tool"],
            )
            self.assertEqual(
                [message.role for message in conversation.messages[:3]],
                ["user", "system", "assistant"],
            )
            self.assertEqual(conversation.messages[1].text, "思考示例")
            self.assertEqual(conversation.messages[2].text, "示例回答")
            tool_text = conversation.messages[3].text
            self.assertIn("run_command", tool_text)
            self.assertIn("查看状态", tool_text)
            self.assertIn("退出码 0", tool_text)
            self.assertTrue(conversation.messages[0].time.startswith("2026-"))
            self.assertEqual(conversation.title, "示例问题")

    def test_long_content_and_thinking_suffix_are_preserved(self) -> None:
        from services.antigravity_chat_sync_service import _decode_step

        text = ("完整长输出，保留换行。\n" * 700) + "末尾标记"
        thinking = text + "思维后缀"
        payload = _bytes_field(
            20, _bytes_field(3, thinking.encode()) + _bytes_field(1, text.encode())
        )
        seen = set()
        messages, _ = _decode_step(15, b"", payload, seen)
        self.assertEqual([m.text for m in messages], [thinking, text])
        extended = _bytes_field(20, _bytes_field(3, (thinking + "续写").encode()))
        messages, _ = _decode_step(15, b"", extended, seen)
        self.assertEqual(messages[0].text, thinking + "续写")
        user = _bytes_field(19, _bytes_field(2, text.encode()))
        messages, _ = _decode_step(14, b"", user, set())
        self.assertEqual(messages[0].text, text)

    def test_only_local_images_are_split_from_text(self) -> None:
        from services.chat_images import split_local_images

        text = (
            "前文\n\n![表情](<C:/Example/a b.png>)\n\n"
            "![图](file:///C:/Example/%E5%9B%BE.JPG)\n\n后文"
        )
        self.assertEqual(
            split_local_images(text), ("前文\n\n后文", ("C:/Example/a b.png", "C:/Example/图.JPG"))
        )
        # 逐字写入时末尾的半截语法先不显示。
        self.assertEqual(split_local_images("稍等\n![表情](<C:/Exam"), ("稍等", ()))
        # 网络地址、共享目录、非图片文件和代码示例都不读取，原文保留。
        for kept in (
            "![x](https://example.com/a.png)",
            "![x](//server/share/a.png)",
            "![x](<\\\\server\\share\\a.png>)",
            "![x](file://server/share/a.png)",
            "![x](<C:/Example/run.exe>)",
            "`![x](C:/Example/a.png)`",
            "```\n![x](C:/Example/a.png)\n```",
            "[a.png](file:///C:/Example/a.png)",
        ):
            self.assertEqual(split_local_images(kept), (kept, ()), kept)

    def test_image_only_question_is_kept_but_not_used_as_title(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "images.db"
            _create_db(path, [
                (0, 14, b"", _user_images("", "C:/Example/a.png", "C:/Example/b.png")),
                (1, 15, b"", _assistant("![表情](<C:/Example/c.png>)")),
                (2, 14, b"", _user("文字提问")),
            ])
            service = AntigravityChatSyncService((Path(tmp),))
            conversation = service.read_conversation(path)
            self.assertEqual(
                [(m.role, m.text, m.images) for m in conversation.messages],
                [
                    ("user", "", ("C:/Example/a.png", "C:/Example/b.png")),
                    ("assistant", "", ("C:/Example/c.png",)),
                    ("user", "文字提问", ()),
                ],
            )
            self.assertEqual(conversation.title, "文字提问")
            self.assertEqual(service.list_recent_conversations(source_app=None)[0].title, "文字提问")

    def test_repeated_thinking_text_is_collapsed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "repeat.db"
            step = _assistant("回答", "重复思考")
            _create_db(path, [(0, 15, b"", step), (1, 15, b"", step)])

            conversation = AntigravityChatSyncService.read_conversation(path)
            thinking = [message for message in conversation.messages if message.kind == "thinking"]
            self.assertEqual(len(thinking), 1)
            self.assertEqual(thinking[0].text, "重复思考")

    def test_latest_conversation_skips_empty_database(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            _create_db(directory / "empty.db", [])
            _create_db(directory / "full.db", [(0, 14, b"", _user("有内容的会话"))])

            service = AntigravityChatSyncService((directory,))
            conversation = service.latest_conversation()
            self.assertIsNotNone(conversation)
            assert conversation is not None
            self.assertEqual(conversation.source_id, "full")
            self.assertEqual(conversation.messages[0].text, "有内容的会话")


class TestIncrementalDecode(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "s1.db"
        _create_db(
            self.path,
            [
                (0, 14, b"", _user("问题一")),
                (1, 15, b"", _assistant("回答一", "想一想")),
                (2, 14, b"", _user("问题二")),
                (3, 15, b"", _assistant("回答二")),
            ],
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _texts(self, messages) -> list[str]:
        return [f"{m.role}/{m.kind}/{m.text}" for m in messages]

    def _write(self, sql: str, params: tuple = ()) -> None:
        connection = sqlite3.connect(self.path)
        try:
            connection.execute(sql, params)
            connection.commit()
        finally:
            connection.close()

    def test_first_read_matches_full_decode(self) -> None:
        incremental, cache = AntigravityChatSyncService.read_incremental(self.path)
        full = AntigravityChatSyncService.read_conversation(self.path)
        self.assertEqual(self._texts(incremental.messages), self._texts(full.messages))
        self.assertEqual(cache.rows, 4)
        # 4 步 = 两条提问 + 一条带思考的回复（思考单算一条）+ 一条回复。
        self.assertEqual(len(incremental.messages), 5)

    def test_rewritten_tail_matches_full_decode(self) -> None:
        _first, cache = AntigravityChatSyncService.read_incremental(self.path)
        self._write(
            "update steps set step_payload = ? where idx = 3",
            (_assistant("回答二，写完了"),),
        )
        incremental, cache = AntigravityChatSyncService.read_incremental(self.path, cache)
        full = AntigravityChatSyncService.read_conversation(self.path)
        self.assertEqual(self._texts(incremental.messages), self._texts(full.messages))
        self.assertEqual(incremental.messages[-1].text, "回答二，写完了")

    def test_appended_step_reuses_cached_prefix(self) -> None:
        _first, cache = AntigravityChatSyncService.read_incremental(self.path)
        self._write("insert into steps values (4, 14, ?, ?)", (b"", _user("问题三")))
        # 重复的思考文本应该继续被去重，说明前缀的去重集合被正确重建。
        self._write("insert into steps values (5, 15, ?, ?)", (b"", _assistant("回答三", "想一想")))
        incremental, cache = AntigravityChatSyncService.read_incremental(self.path, cache)
        full = AntigravityChatSyncService.read_conversation(self.path)
        self.assertEqual(self._texts(incremental.messages), self._texts(full.messages))
        self.assertEqual(incremental.messages[-1].text, "回答三")
        self.assertEqual(
            [m.text for m in incremental.messages].count("想一想"), 1, "思考文本不应重复出现"
        )

    def test_removed_row_falls_back_to_full_decode(self) -> None:
        _first, cache = AntigravityChatSyncService.read_incremental(self.path)
        self._write("delete from steps where idx = 1")
        incremental, cache = AntigravityChatSyncService.read_incremental(self.path, cache)
        full = AntigravityChatSyncService.read_conversation(self.path)
        self.assertEqual(self._texts(incremental.messages), self._texts(full.messages))
        self.assertEqual(cache.rows, 3)

    def test_corrupt_payload_is_skipped(self) -> None:
        self._write("update steps set step_payload = ? where idx = 3", (b"\x00\xff",))
        incremental, _cache = AntigravityChatSyncService.read_incremental(self.path)
        self.assertEqual([m.text for m in incremental.messages], ["问题一", "想一想", "回答一", "问题二"])

    def test_empty_database_yields_empty_conversation(self) -> None:
        empty = Path(self._tmp.name) / "empty.db"
        _create_db(empty, [])
        conversation, cache = AntigravityChatSyncService.read_incremental(empty)
        self.assertEqual(conversation.messages, [])
        self.assertEqual(cache.rows, 0)


class TestAntigravityChatCollector(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.directory = Path(self._tmp.name)
        self.path = self.directory / "s1.db"
        _create_db(self.path, [(0, 14, b"", _user("问题一"))])
        self.service = AntigravityChatSyncService((self.directory,))
        self.state = ChatSyncState()
        self.collector = AntigravityChatCollector(self.service, self.state, clock=lambda: 0.0)
        conversation = self.service.latest_conversation()
        assert conversation is not None
        self.collector.watch(conversation)
        self.baseline = self.state.counters()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, sql: str, params: tuple = ()) -> None:
        connection = sqlite3.connect(self.path)
        try:
            connection.execute(sql, params)
            connection.commit()
        finally:
            connection.close()
        os.utime(self.path, None)

    def _changes(self) -> dict[str, object]:
        self.collector.poll()
        return dict(self.state.take_since(self.baseline))

    def test_appended_messages_are_emitted_together(self) -> None:
        self._write("insert into steps values (1, 15, ?, ?)", (b"", _assistant("回答一")))
        self._write("insert into steps values (2, 14, ?, ?)", (b"", _user("问题二")))
        changes = self._changes()
        items = changes["events"]["items"]
        self.assertEqual([event.text for event in items], ["回答一", "问题二"])
        self.assertFalse(changes["events"]["replace"])

    def test_forced_poll_does_not_overwrite_unread_user_message(self) -> None:
        self._write("insert into steps values (1, 14, ?, ?)", (b"", _user("发送示例")))
        self.collector.poll(force=True)
        self._write("insert into steps values (2, 15, ?, ?)", (b"", _assistant("快速回复")))
        self.collector.poll(force=True)
        batches = [data for name, data in self.state.take_since(self.baseline) if name == "events"]
        self.assertEqual([event.text for b in batches for event in b["items"]], ["发送示例", "快速回复"])
        self.assertFalse(self.state.take_since(self.baseline))

    def test_identical_turns_survive_burst_and_switch_discards_old_batches(self) -> None:
        for i in range(1, 21):
            kind, payload = (14, _user("✦")) if i % 2 else (15, _assistant("收到"))
            self._write("insert into steps values (?, ?, ?, ?)", (i, kind, b"", payload))
            self.collector.poll(force=True)
        changes = self.state.take_since(self.baseline)
        texts = [item.text for name, batch in changes if name == "events" for item in batch["items"]]
        self.assertEqual(texts, ["✦", "收到"] * 10)
        self._write("insert into steps values (21, 14, ?, ?)", (b"", _user("切换前")))
        self.collector.poll(force=True)
        other = self.directory / "other.db"
        _create_db(other, [(0, 14, b"", _user("切换后"))])
        self.assertTrue(self.collector.bind_target(other))
        self.assertNotIn("events", dict(self.state.take_since(self.baseline)))
        self.assertFalse(self.state.has_changes_since(self.baseline))

    def test_growing_answer_is_marked_as_replacement(self) -> None:
        self._write("insert into steps values (1, 15, ?, ?)", (b"", _assistant("回答")))
        self._changes()
        self._write("update steps set step_payload = ? where idx = 1", (_assistant("回答更完整了"),))
        changes = self._changes()
        self.assertTrue(changes["events"]["replace"])
        self.assertEqual(changes["events"]["items"][-1].text, "回答更完整了")

    def test_finished_answer_and_next_question_are_both_emitted(self) -> None:
        self._write("insert into steps values (1, 15, ?, ?)", (b"", _assistant("回答")))
        self._changes()
        self._write("update steps set step_payload = ? where idx = 1", (_assistant("回答完成"),))
        self._write("insert into steps values (2, 14, ?, ?)", (b"", _user("问题二")))
        items = self._changes()["events"]["items"]
        self.assertEqual([event.text for event in items], ["回答完成", "问题二"])
        self.assertEqual([event.replace for event in items], [True, False])

    def test_parallel_generated_images_are_emitted_out_of_order(self) -> None:
        for idx in (1, 2):
            self._write("insert into steps values (?, 132, ?, ?)", (idx, *_generated_image(2)))
        self._changes()
        # 先发起的一张后完成，仍要补进播报，且各只出现一次。
        for idx in (2, 1):
            self._write(
                "update steps set step_payload = ? where idx = ?",
                (_generated_image(3, f"file:///C:/Example/{idx}.png")[1], idx),
            )
            items = self._changes()["events"]["items"]
            self.assertEqual(
                [event.images for event in items if event.kind == "image"], [(f"C:/Example/{idx}.png",)]
            )

    def test_identical_tool_notice_is_suppressed_within_cooldown(self) -> None:
        metadata, payload = _tool("run_command", "Command exited with code 0. Command output: ok")
        self._write("insert into steps values (1, 132, ?, ?)", (metadata, payload))
        first = self._changes()
        self.assertEqual(first["events"]["items"][-1].kind, "tool")
        self._write("insert into steps values (2, 132, ?, ?)", (metadata, payload))
        self.assertNotIn("events", self._changes())

    def test_failed_tool_is_labelled_with_reason(self) -> None:
        metadata, payload = _tool("run_command", "Command exited with code 2. Command output: boom")
        self._write("insert into steps values (1, 132, ?, ?)", (metadata, payload))
        event = self._changes()["events"]["items"][-1]
        self.assertEqual(event.kind, "error")
        self.assertIn("命令返回码 2", event.text)

    def test_permission_failure_is_reported_as_such(self) -> None:
        metadata, payload = _tool("run_command", "Command exited with code 1. Command output: denied")
        self._write("insert into steps values (1, 132, ?, ?)", (metadata, payload))
        event = self._changes()["events"]["items"][-1]
        self.assertEqual(event.kind, "error")
        self.assertIn("权限不足或访问被拒绝", event.text)

    def test_switches_to_newer_conversation(self) -> None:
        newer = self.directory / "s2.db"
        _create_db(newer, [(0, 14, b"", _user("新的会话"))])
        stamp = time.time() + 60
        os.utime(newer, (stamp, stamp))
        status = {}
        for _ in range(self.collector._follow_interval):
            self.collector.poll()
            status.update(
                {name: data for name, data in self.state.take_since(self.baseline) if name == "status"}
            )
        self.assertTrue(status["status"]["switched"])
        self.assertEqual(status["status"]["title"], "新的会话")

    def test_does_not_switch_to_stale_cli_session_when_only_mtime_or_empty_wal_changes(self) -> None:
        cli_dir = Path(self._tmp.name) / "cli"
        cli_dir.mkdir()
        stale_cli = cli_dir / "old_cli.db"
        conn = sqlite3.connect(stale_cli)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                "create table steps (idx integer, step_type integer, status integer, metadata blob, step_payload blob)"
            )
            conn.execute("insert into steps values (0, 14, 3, ?, ?)", (b"", _user("你好")))
            conn.commit()
        finally:
            conn.close()
        old_ts = time.time() - 3600
        os.utime(stale_cli, (old_ts, old_ts))

        service = AntigravityChatSyncService((self.directory, cli_dir))
        state = ChatSyncState()
        collector = AntigravityChatCollector(
            service, state, follow_interval=5, scan_interval=2, clock=lambda: 0.0
        )
        primary = service.latest_conversation()
        assert primary is not None
        self.assertEqual(primary.db_path, self.path)
        collector.watch(primary)
        baseline = state.counters()

        # 周期穿透探测后不得给旧 CLI 库生成空 WAL，也不得误切过去。
        for _ in range(15):
            collector.poll()
        self.assertFalse(Path(f"{stale_cli}-wal").exists())
        changes = dict(state.take_since(baseline))
        self.assertNotIn("status", changes)

        # 即使外部进程触碰了旧 CLI 库的 mtime（无新消息、无运行中步骤），也不应误切。
        future = time.time() + 120
        os.utime(stale_cli, (future, future))
        for _ in range(5):
            collector.poll()
        changes = dict(state.take_since(baseline))
        self.assertNotIn("status", changes)

        # 真正向该 CLI 会话追加新消息后，应立即正常切换过去。
        conn = sqlite3.connect(stale_cli)
        try:
            conn.execute("insert into steps values (1, 14, 3, ?, ?)", (b"", _user("继续 CLI 任务")))
            conn.commit()
        finally:
            conn.close()
        future2 = time.time() + 180
        os.utime(stale_cli, (future2, future2))
        for _ in range(5):
            collector.poll()
        changes = dict(state.take_since(baseline))
        self.assertIn("status", changes)
        self.assertTrue(changes["status"]["switched"])
        self.assertEqual(changes["status"]["source_id"], "old_cli")

    def test_ui_reads_never_wait_for_collector_scan(self) -> None:
        """后台采集长时间持锁扫描目录时，界面线程读取状态必须立即返回，否则会整帧卡住。"""
        collector = AntigravityChatCollector(self.service, self.state)
        done = threading.Event()

        def _read_from_ui() -> None:
            _ = (collector.is_watching, collector.working_ids)
            done.set()

        with collector._lock:
            threading.Thread(target=_read_from_ui, daemon=True).start()
            self.assertTrue(done.wait(timeout=2.0))

    def test_concurrent_working_sessions_wait_until_all_finish(self) -> None:
        # 历史未完成会话（基线前已存在且无新写入）不应被误判为正在工作。
        stale = self.directory / "stale.db"
        _create_db(stale, [(0, 14, b"", _user("昨天的中断会话"))])
        old_ts = time.time() - 3600
        os.utime(stale, (old_ts, old_ts))

        collector = AntigravityChatCollector(
            self.service,
            self.state,
            follow_interval=2,
            scan_interval=1,
            clock=lambda: 0.0,
        )
        conversation = AntigravityChatSyncService.read_conversation(self.path)
        collector.watch(conversation)
        baseline = self.state.counters()

        # 会话 s1 开始工作（思考中）
        self._write("insert into steps values (1, 15, ?, ?)", (b"", _assistant("", "s1 思考中")))
        collector.poll()
        changes = dict(self.state.take_since(baseline))
        self.assertEqual(changes["work"]["active_ids"], ["s1"])

        # 并发开启第二个工作会话 s2（新建会话库）
        s2 = self.directory / "s2.db"
        _create_db(s2, [(0, 14, b"", _user("s2 新任务"))])
        stamp2 = time.time() + 10
        os.utime(s2, (stamp2, stamp2))
        collector.poll()
        changes = dict(self.state.take_since(baseline))
        self.assertEqual(changes["work"]["active_ids"], ["s1", "s2"])
        self.assertNotIn("stale", changes["work"]["active_ids"])

        # s2 先完成回复，s1 仍在后台工作：工作集合仍保留 s1，不提前结束
        conn = sqlite3.connect(s2)
        try:
            conn.execute("insert into steps values (1, 15, ?, ?)", (b"", _assistant("s2 已完成")))
            conn.commit()
        finally:
            conn.close()
        stamp3 = time.time() + 20
        os.utime(s2, (stamp3, stamp3))
        collector.poll()
        changes = dict(self.state.take_since(baseline))
        self.assertEqual(changes["work"]["active_ids"], ["s1"])

        # 最后 s1 也完成回复：工作集合清空，并补发 s1 完成消息刷新气泡
        self._write("insert into steps values (2, 15, ?, ?)", (b"", _assistant("s1 也完成了")))
        collector.poll()
        changes = dict(self.state.take_since(baseline))
        self.assertEqual(changes["work"]["active_ids"], [])
        self.assertTrue(changes["work"]["completed"])
        self.assertEqual(changes["events"]["items"][-1].text, "s1 也完成了")
        self.assertEqual(changes["events"]["items"][-1].source_id, "s1")

    def test_streaming_assistant_status_running_keeps_work_active_when_other_session_finishes(self) -> None:
        # 复现真实场景：会话 A 的助手回复处于 status=2（流式生成中），会话 B 在此时完成（status=3），
        # 必须识别会话 A 仍在生成中、不提前结束工作态，直到 A 的 status 变为 3（DONE）才宣告全部完成。
        def _create_status_db(db_path: Path, rows: list[tuple]) -> None:
            conn = sqlite3.connect(db_path)
            try:
                conn.execute(
                    "create table steps (idx integer, step_type integer, status integer, metadata blob, step_payload blob)"
                )
                conn.executemany("insert into steps values (?, ?, ?, ?, ?)", rows)
                conn.commit()
            finally:
                conn.close()

        a_path = self.directory / "conv_stream.db"
        b_path = self.directory / "conv_fast.db"
        _create_status_db(b_path, [(0, 14, 3, b"", _user("快速任务")), (1, 15, 3, b"", _assistant("历史回复"))])
        # 会话 A 在建基线时已存在流式生成中的步骤（status=2，且已输出部分回答文本）
        _create_status_db(
            a_path,
            [
                (0, 14, 3, b"", _user("长思考任务")),
                (1, 15, 2, b"", _assistant("正在流式输出前半段", "长思考")),
            ],
        )
        ts = time.time() + 10
        os.utime(b_path, (ts + 5, ts + 5))
        os.utime(a_path, (ts, ts))

        collector = AntigravityChatCollector(
            self.service,
            self.state,
            follow_interval=25,
            scan_interval=10,  # 故意设大，验证主会话完成前会立刻主动复查并发会话
            clock=lambda: 0.0,
        )
        collector.watch(AntigravityChatSyncService.read_conversation(b_path))
        self.assertEqual(collector.working_ids, ("conv_stream",))
        baseline = self.state.counters()

        # 会话 B 开始新一轮并立刻完成（status=3）
        conn = sqlite3.connect(b_path)
        try:
            conn.execute("insert into steps values (2, 14, 3, ?, ?)", (b"", _user("快任务二")))
            conn.execute("insert into steps values (3, 15, 3, ?, ?)", (b"", _assistant("快任务二完成")))
            conn.commit()
        finally:
            conn.close()
        os.utime(b_path, (ts + 10, ts + 10))
        collector.poll()
        self.assertEqual(collector.working_ids, ("conv_stream",))

        # 会话 A 更新流式文案但仍是 status=2：继续保持工作态
        conn = sqlite3.connect(a_path)
        try:
            conn.execute(
                "update steps set step_payload = ? where idx = 1",
                (_assistant("长任务最终完整回答", "长思考"),),
            )
            conn.commit()
        finally:
            conn.close()
        os.utime(a_path, (ts + 15, ts + 15))
        collector.poll()
        self.assertEqual(collector.working_ids, ("conv_stream",))

        # 会话 A 最终把 status 从 2 改为 3（文案不变）：此时才宣告全部完成并补发最终回复
        conn = sqlite3.connect(a_path)
        try:
            conn.execute("update steps set status = 3 where idx = 1")
            conn.commit()
        finally:
            conn.close()
        os.utime(a_path, (ts + 20, ts + 20))
        collector.poll()
        changes = dict(self.state.take_since(baseline))
        self.assertEqual(collector.working_ids, ())
        self.assertEqual(changes["work"]["active_ids"], [])
        self.assertTrue(changes["work"]["completed"])
        self.assertEqual(changes["events"]["items"][-1].text, "长任务最终完整回答")
        self.assertFalse(changes["events"]["items"][-1].in_progress)

        # 验证 Windows NTFS 对打开中 WAL 缓存 stat（mtime/size 未变化）时，
        # 主会话完成前的穿透探测仍能发现并发会话并阻止提前退出。
        prev_stat = a_path.stat()
        conn = sqlite3.connect(a_path)
        try:
            conn.execute("insert into steps values (2, 14, 3, ?, ?)", (b"", _user("第三轮并发")))
            conn.execute("insert into steps values (3, 15, 2, ?, ?)", (b"", _assistant("流式输出中", "思考")))
            conn.commit()
        finally:
            conn.close()
        # 故意把 mtime 还原，模拟 NTFS stat 缓存未刷新
        os.utime(a_path, ns=(prev_stat.st_atime_ns, prev_stat.st_mtime_ns))
        collector._known_stamps[str(a_path)] = collector._read_stamp(str(a_path)) or (0, 0, 0, 0)

        conn = sqlite3.connect(b_path)
        try:
            conn.execute("insert into steps values (4, 14, 3, ?, ?)", (b"", _user("快任务三")))
            conn.execute("insert into steps values (5, 15, 3, ?, ?)", (b"", _assistant("快任务三完成")))
            conn.commit()
        finally:
            conn.close()
        os.utime(b_path, (ts + 30, ts + 30))
        collector.poll()
        self.assertEqual(collector.working_ids, ("conv_stream",))

    def test_canceled_or_idle_without_running_workflow_releases_work_state(self) -> None:
        def _create_status_db(db_path: Path, rows: list[tuple]) -> None:
            conn = sqlite3.connect(db_path)
            try:
                conn.execute(
                    "create table steps (idx integer, step_type integer, status integer, metadata blob, step_payload blob)"
                )
                conn.executemany("insert into steps values (?, ?, ?, ?, ?)", rows)
                conn.commit()
            finally:
                conn.close()

        # 1. 已完成回复后追加的 step_type=101 元信息步骤不应被误判为工作中。
        post_meta_db = self.directory / "post_meta.db"
        _create_status_db(
            post_meta_db,
            [
                (0, 14, 3, b"", _user("已完成提问")),
                (1, 15, 3, b"", _assistant("已经答复")),
                (2, 101, 3, b"", b""),
            ],
        )
        post_conv = AntigravityChatSyncService.read_conversation(post_meta_db)
        self.assertFalse(post_conv.is_working)
        self.assertTrue(post_conv.is_completed)

        # 1.5 提问后出现的 step_type=17 预思考步骤以及 status=9（流式生成中）必须保持工作中，不得提前结束。
        thinking_db = self.directory / "thinking_gen.db"
        _create_status_db(
            thinking_db,
            [
                (0, 14, 3, b"", _user("深度思考提问")),
                (1, 17, 3, b"", b""),
            ],
        )
        pre_conv = AntigravityChatSyncService.read_conversation(thinking_db)
        self.assertTrue(pre_conv.is_working)
        self.assertFalse(pre_conv.is_completed)

        conn = sqlite3.connect(thinking_db)
        try:
            conn.execute(
                "insert into steps values (2, 15, 9, ?, ?)",
                (b"", _assistant("正在流式输出内容...", "长思考中")),
            )
            conn.commit()
        finally:
            conn.close()
        gen_conv = AntigravityChatSyncService.read_conversation(thinking_db)
        self.assertTrue(gen_conv.has_running_step)
        self.assertTrue(gen_conv.is_working)
        self.assertFalse(gen_conv.is_completed)
        self.assertTrue(AntigravityChatSyncService.probe_session_activity(thinking_db)[2])

        # 流式生成完成后（status=3）才视为完成，避免影响后续独立取消用例。
        conn = sqlite3.connect(thinking_db)
        try:
            conn.execute("update steps set status = 3 where idx = 2")
            conn.commit()
        finally:
            conn.close()
        done_conv = AntigravityChatSyncService.read_conversation(thinking_db)
        self.assertFalse(done_conv.has_running_step)
        self.assertFalse(done_conv.is_working)
        self.assertTrue(done_conv.is_completed)

        # 2. 用户显式取消执行（status=6）：立即退出工作态，completed=False（不切开心动作）。
        now = [100.0]
        cancel_db = self.directory / "cancel_case.db"
        _create_status_db(cancel_db, [(0, 14, 3, b"", _user("第一轮"))])
        os.utime(cancel_db, (time.time() + 40, time.time() + 40))
        collector = AntigravityChatCollector(
            self.service,
            self.state,
            follow_interval=25,
            scan_interval=5,
            idle_work_timeout=8.0,
            clock=lambda: now[0],
        )
        collector.watch(AntigravityChatSyncService.read_conversation(cancel_db))
        baseline = self.state.counters()

        meta, pl = _tool("run_command", "Command exited with code 0. Command output: running")
        conn = sqlite3.connect(cancel_db)
        try:
            conn.execute("insert into steps values (1, 132, 2, ?, ?)", (meta, pl))
            conn.commit()
        finally:
            conn.close()
        os.utime(cancel_db, (time.time() + 45, time.time() + 45))
        collector.poll()
        self.assertEqual(collector.working_ids, ("cancel_case",))

        # 用户取消工具执行：status 变为 6（CANCELED）
        conn = sqlite3.connect(cancel_db)
        try:
            conn.execute("update steps set status = 6 where idx = 1")
            conn.commit()
        finally:
            conn.close()
        os.utime(cancel_db, (time.time() + 50, time.time() + 50))
        collector.poll()
        changes = dict(self.state.take_since(baseline))
        self.assertEqual(collector.working_ids, ())
        self.assertEqual(changes["work"]["active_ids"], [])
        self.assertFalse(changes["work"]["completed"])

        # 3. 取消后未写 status=6、仅剩 status=3 且无 RUNNING 步骤：空闲超时自动退出工作态。
        conn = sqlite3.connect(cancel_db)
        try:
            conn.execute("insert into steps values (2, 14, 3, ?, ?)", (b"", _user("被中断的新提问")))
            conn.commit()
        finally:
            conn.close()
        os.utime(cancel_db, (time.time() + 55, time.time() + 55))
        collector.poll()
        self.assertEqual(collector.working_ids, ("cancel_case",))
        self.state.take_since(baseline)

        # 未到超时前仍保留短暂衔接态，达到 8 秒无运行中工作流后每 4 拍复核自动释放。
        now[0] += 9.0
        for _ in range(4):
            collector.poll()
        changes = dict(self.state.take_since(baseline))
        self.assertEqual(collector.working_ids, ())
        self.assertEqual(changes["work"]["active_ids"], [])
        self.assertFalse(changes["work"]["completed"])


class TestClientWindowFollow(unittest.TestCase):
    """标注文件的写入方式取自桌面端实际行为：切换时同一时刻更新新旧两个对话，聚焦时只更新当前对话。"""

    BASE = 1_800_000_000

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.desktop = root / "antigravity" / "conversations"
        self.cli = root / "antigravity-cli" / "conversations"
        self.annotations = root / "antigravity" / "annotations"
        for folder in (self.desktop, self.cli, self.annotations):
            folder.mkdir(parents=True)
        self.now = float(self.BASE)
        self._stamp = self.BASE
        self.blank: bool | None = None
        self.service = AntigravityChatSyncService(
            (self.desktop, self.cli), blank_page_probe=lambda: self.blank
        )
        self.state = ChatSyncState()
        self.collector = AntigravityChatCollector(
            self.service, self.state, follow_interval=1, view_interval=1,
            clock=lambda: 0.0, wall_clock=lambda: self.now,
        )
        self.baseline: dict[str, int] = {}

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _touch(self, path: Path) -> None:
        self._stamp += 1
        os.utime(path, (self._stamp, self._stamp))

    def _conversation(self, name: str, folder: Path | None = None) -> Path:
        path = (folder or self.desktop) / f"{name}.db"
        _create_db(path, [(0, 14, b"", _user(name)), (1, 15, b"", _assistant("完成"))])
        self._touch(path)
        return path

    def _append(self, path: Path, step_type: int, payload: bytes) -> None:
        connection = sqlite3.connect(path)
        try:
            connection.execute(
                "insert into steps select max(idx) + 1, ?, ?, ? from steps", (step_type, b"", payload)
            )
            connection.commit()
        finally:
            connection.close()
        self._touch(path)

    def _view(self, offset: int, *names: str, title: str = "示例") -> None:
        for name in names:
            path = self.annotations / f"{name}.pbtxt"
            path.write_text(
                f'title:"{title}"  last_user_view_time:{{seconds:{self.BASE + offset}  nanos:5000000}}',
                encoding="utf-8",
            )
            self._touch(path)
        self.now = float(self.BASE + offset)

    def _watch(self, viewed: str) -> None:
        for name in ("a", "b", "c"):
            self._conversation(name)
        self._view(10, viewed)
        conversation = self.service.latest_conversation()
        self.assertEqual(conversation.source_id, viewed)
        self.collector.watch(conversation)
        self.state.take_since(self.baseline)

    def _target(self) -> str:
        """轮询一次，返回新切换到的对话；没有切换时为空串。"""
        self.collector.poll()
        return dict(self.state.take_since(self.baseline)).get("status", {}).get("source_id", "")

    def test_switching_window_follows_without_new_messages(self) -> None:
        self._watch("a")
        self._view(20, "a", "b")
        self.collector.poll()
        changes = dict(self.state.take_since(self.baseline))
        self.assertNotIn("events", changes, "历史只供聊天面板显示，不重播到气泡")
        status = changes["status"]
        self.assertEqual((status["source_id"], status["switched"], status["manual"]), ("b", True, False))
        self.assertEqual([event.text for event in status["recent"]], ["b", "完成"])
        self._view(30, "b")
        self.assertEqual(self._target(), "", "重新聚焦窗口不算切换")

        # 两个文件先后落盘，无论先读到哪一个，最终都停在新进入的对话。
        self._view(40, "b")
        self.assertEqual(self._target(), "")
        self._view(40, "a")
        self.assertEqual(self._target(), "a")
        self._view(50, "b")
        self.assertEqual(self._target(), "b")
        self._view(50, "a")
        self.assertEqual(self._target(), "")
        self._view(55, "b")
        self.assertEqual(self._target(), "")

        self._view(60, "a", "c")
        self.assertEqual(self._target(), "", "批量标为已读不算切换")
        # 两次轮询之间连续切换 b → a → c。
        self._view(70, "b")
        self._view(80, "a", "c")
        self.assertEqual(self._target(), "c")

    def test_pinned_target_ignores_window_until_auto_follow_resumes(self) -> None:
        self._watch("a")
        self.assertTrue(self.collector.bind_target(self.desktop / "b.db"))
        self.state.take_since(self.baseline)
        self._view(20, "a", "c")
        self.assertEqual(self._target(), "")
        self.assertTrue(self.collector.bind_target(None))
        status = dict(self.state.take_since(self.baseline))["status"]
        self.assertEqual((status["source_id"], status["manual"]), ("c", False))

    def test_background_writes_do_not_steal_but_new_cli_prompt_does(self) -> None:
        terminal = self._conversation("term", self.cli)
        self._watch("a")
        self._view(20, "a", "b")
        self.assertEqual(self._target(), "b")
        self._append(self.desktop / "c.db", 15, _assistant("后台任务输出"))
        self.assertEqual(self._target(), "")
        self._append(terminal, 14, _user("终端提问", self.BASE + 30))
        self.now = float(self.BASE + 31)
        self.assertEqual(self._target(), "term")
        # 回到桌面端窗口后，终端继续输出不能再把目标抢回去。
        self._view(40, "b")
        self.assertEqual(self._target(), "b")
        self._append(terminal, 15, _assistant("终端仍在输出"))
        self.assertEqual(self._target(), "")

    def test_title_text_is_not_a_field_and_unsaved_conversation_is_awaited(self) -> None:
        self._watch("a")
        forged = "last_user_view_time:{seconds:9999999999} \\\""
        self._view(5, "c", title=forged)
        self.assertEqual(self.service.viewed_conversations()[0].source_id, "a")
        self._view(20, "d")
        self.assertEqual(self._target(), "")
        self._conversation("d")
        self.assertEqual(self._target(), "d")

    def _status(self) -> dict:
        self.collector.poll()
        return dict(self.state.take_since(self.baseline)).get("status", {})

    def test_blank_page_clears_target_until_a_conversation_is_opened(self) -> None:
        self._watch("a")
        # 离开 a 回到空页面：查看记录先写入，标题随后才更新。
        self._view(20, "a")
        self.assertEqual(self._status(), {})
        self.blank = True
        self.assertTrue(self._status()["new"])
        self._append(self.desktop / "c.db", 15, _assistant("后台任务输出"))
        self.assertEqual(self._status(), {})
        # 重新打开同一个对话：标题还没更新时先等待，更新后恢复原目标。
        self._view(30, "a")
        self.assertEqual(self._status(), {})
        self.blank = False
        status = self._status()
        self.assertEqual((status.get("new"), status["source_id"]), (None, "a"))

        self.blank = True
        self.assertTrue(self._status()["new"])
        # 桌宠新建的对话不会因为客户端仍停在空页面而被清掉。
        self._conversation("created")
        self.assertTrue(self.collector.bind_created("created", threading.Event(), timeout=0))
        self.assertEqual(self._status()["source_id"], "created")
        self.assertEqual(self._status(), {})
        # 手动选回自动跟随时，仍以客户端当前的空页面为准。
        self.assertTrue(self.collector.bind_target(None))
        self.assertTrue(self._status()["new"])
        self.assertTrue(self.collector.bind_target(self.desktop / "b.db"))
        self.assertEqual(self._status()["source_id"], "b")
        self.blank = None
        self.assertEqual(self._status(), {})

    def test_starting_on_blank_page_does_not_bind_last_conversation(self) -> None:
        self.blank = True
        self._watch("a")
        self.assertTrue(self._status()["new"])

    def test_empty_host_adopts_created_or_first_conversation(self) -> None:
        stop = threading.Event()
        self.assertIsNone(self.service.latest_conversation())
        for name, adopt in (
            ("created", lambda: self.collector.bind_created("created", stop, timeout=0)),
            ("first", lambda: self.collector.poll(force=True)),
        ):
            with self.subTest(name):
                self.collector.watch_empty()
                adopt()
                self.assertEqual(self.state.take_since(self.baseline), [])
                self.assertFalse(self.collector.is_watching)
                path = self._conversation(name)
                adopt()
                status = dict(self.state.take_since(self.baseline))["status"]
                self.assertEqual((status["source_id"], status["manual"]), (name, False))
                self.assertEqual(status["recent"][0].text, name)
                path.unlink()
        self.assertFalse(self.collector.bind_created("../first", stop, timeout=0))


class TestSyncBubbleChatIsolation(unittest.TestCase):
    def test_blank_page_creates_on_host_and_keeps_regular_chat(self) -> None:
        from unittest.mock import Mock, patch

        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QApplication

        from models.pet_settings import PetSettings
        from services.antigravity_chat_collector import SyncEvent
        from services.antigravity_chat_sender import AntigravityChatSender, AntigravitySendResult
        from services.gemini_chat_service import GeminiChatService
        from services.sound_service import SoundService
        from services.sprite_manager import SpriteManager
        from services.system_monitor_service import SystemMonitorService
        from views.pet_window import PetWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, "home", return_value=Path(tmp)):
            root = Path(tmp)
            desktop = root / "antigravity" / "conversations"
            desktop.mkdir(parents=True)
            chat = Mock(spec=GeminiChatService)
            chat.get_api_error.return_value = ""
            chat.resolve_chat_provider.return_value = ""
            sender = Mock(spec=AntigravityChatSender)
            sender.create_conversation.side_effect = [
                AntigravitySendResult(False, "", "示例失败"),
                AntigravitySendResult(True, "created"),
            ]
            pet = PetWindow(
                PetSettings(auto_walk=False, chat_sync_enabled=False, sound_enabled=False),
                Mock(settings_path=root / "settings.json"),
                SpriteManager(), SoundService(), SystemMonitorService(), chat,
            )
            try:
                pet._ag_sync_timer.stop()
                pet._ag_sync_service = AntigravityChatSyncService((desktop,))
                pet._ag_sender = sender
                pet._ag_mirror_active = True
                pet._ag_source_app = "antigravity"
                pet._ag_current_source_id = "old"
                pet._ag_db_path = str(desktop / "old.db")
                blank = {"new": True, "manual": False, "switched": False}
                pet._ag_sync_state.write("status", blank)
                pet._consume_antigravity_changes()
                # 没有实时对话时默认仍是普通聊天，选择实时对话后无需再点按钮即可输入首条消息。
                pet.open_chat_dialog()
                self.assertFalse(pet._ag_viewing_sync)
                pet._chat_input.setText("普通草稿")
                rows = [pet._history_list.item(i) for i in range(pet._history_list.count())]
                pet._select_chat_session(next(
                    row for row in rows if row.data(Qt.ItemDataRole.UserRole) == pet._ag_sync_session_id
                ))
                self.assertTrue(pet._ag_viewing_sync)
                self.assertEqual(pet._chat_input.text(), "")
                self.assertTrue(pet._chat_input.isEnabled())
                self.assertEqual(pet._ag_poll_requests.get_nowait(), ("resume", None))
                # 原对话仍在后台更新，不能混进新对话的卡片。
                pet._ag_sync_state.write("events", {"items": [
                    SyncEvent("assistant", "原对话回复", "message", source_id="old"),
                ]})
                pet._consume_antigravity_changes()
                self.assertFalse(pet._chat_message_rows)

                pet._chat_input.setText("首条消息")
                for failed in (True, False):
                    pet._submit_chat()
                    self.assertTrue(pet._ag_send_worker.wait(2000))
                    app.processEvents()
                    self.assertEqual(pet._chat_input.text(), "首条消息" if failed else "")
                    self.assertEqual(pet._ag_error, "示例失败" if failed else "")
                sender.create_conversation.assert_called_with("首条消息")
                sender.send_message.assert_not_called()
                chat.ask.assert_not_called()
                self.assertEqual(pet._ag_poll_requests.get_nowait(), ("created", "created"))
                self.assertFalse(pet._chat_input.isEnabled())

                pet._ag_sync_state.write("status", {
                    "source_id": "created", "source_app": "antigravity", "switched": True,
                    "db_path": str(desktop / "created.db"), "title": "首条消息",
                    "recent": [SyncEvent("user", "首条消息", "message", source_id="created")],
                })
                pet._on_ag_target_ready(pet._ag_collector, True)
                self.assertEqual([label.text() for label in pet._ag_sync_labels], ["你：首条消息"])
                self.assertEqual(pet._ag_current_source_id, "created")
                self.assertFalse(pet._ag_new_target)
                self.assertTrue(pet._chat_input.isEnabled())

                pet._chat_input.setText("当前对话草稿")
                pet._ag_sync_state.write("status", blank)
                pet._consume_antigravity_changes()
                self.assertTrue(pet._ag_new_target)
                self.assertEqual(pet._chat_input.text(), "")
                self.assertFalse(pet._chat_message_rows)
                self.assertEqual(pet._ag_drafts[str(desktop / "created.db")][0], "当前对话草稿")

                # “＋ 新对话”始终新建普通聊天，不会发往宿主机。
                pet._new_chat_btn.click()
                self.assertFalse(pet._ag_viewing_sync)
                self.assertFalse(pet._chat_readonly)
                with patch("views.pet_window._ChatWorker") as regular_worker:
                    pet._chat_input.setText("普通消息")
                    pet._submit_chat()
                self.assertEqual(regular_worker.call_args.args[:2], (chat, "普通消息"))
                self.assertEqual(sender.create_conversation.call_count, 2)
            finally:
                if pet._ag_send_worker is not None:
                    pet._ag_send_worker.wait(2000)
                pet.close()

    def test_plain_bubble_talks_to_current_conversation(self) -> None:
        from unittest.mock import Mock, patch

        from PySide6.QtWidgets import QApplication

        from models.pet_settings import PetSettings
        from services.antigravity_chat_collector import SyncEvent
        from services.antigravity_chat_sender import AntigravityChatSender, AntigravitySendResult
        from services.gemini_chat_service import GeminiChatService
        from services.sound_service import SoundService
        from services.sprite_manager import SpriteManager
        from services.system_monitor_service import SystemMonitorService
        from views.pet_window import PetWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, "home", return_value=Path(tmp)):
            root = Path(tmp)
            chat = Mock(spec=GeminiChatService)
            chat.get_api_error.return_value = ""
            chat.resolve_chat_provider.return_value = ""
            sender = Mock(spec=AntigravityChatSender)
            sender.send_message.side_effect = [
                AntigravitySendResult(False, "a", "示例失败"), AntigravitySendResult(True, "a"),
            ]
            sender.create_conversation.return_value = AntigravitySendResult(True, "created")
            pet = PetWindow(
                PetSettings(auto_walk=False, chat_sync_enabled=False, sound_enabled=False),
                Mock(settings_path=root / "settings.json"),
                SpriteManager(), SoundService(), SystemMonitorService(), chat,
            )
            reply = pet._bubble_reply_input

            def switch(name: str, app_name: str = "antigravity", **extra) -> None:
                pet._ag_sync_state.write("status", {
                    "source_id": name, "source_app": app_name, "title": name,
                    "db_path": str(root / f"{name}.db"), **extra,
                })
                pet._consume_antigravity_changes()

            def send(text: str) -> None:
                reply.setText(text)
                pet._submit_bubble_reply()
                self.assertFalse(pet._bubble_reply_panel.isEnabled())
                self.assertTrue(pet._ag_send_worker.wait(2000))
                app.processEvents()

            try:
                pet.show()
                pet._frame_timer.stop()
                pet._ag_sync_timer.stop()
                pet._ag_sender = sender
                pet._ag_mirror_active = True
                pet._chat_input.setText("普通聊天草稿")
                switch("a")

                # 后台会话的播报不提供输入框，避免误发给当前对话；普通台词气泡也不显示。
                pet._show_sync_event(SyncEvent("assistant", "后台回复", "message", source_id="b"))
                self.assertFalse(pet._bubble_reply_panel.isVisible())
                pet._show_sync_event(SyncEvent("assistant", "当前回复", "message", source_id="a"))
                self.assertTrue(pet._bubble_reply_panel.isVisible())
                pet._close_bubble_click()
                pet.show_bubble("普通台词", 3.0, force=True)
                self.assertFalse(pet._bubble_reply_panel.isVisible())

                # 输入期间不自动隐藏，也不被其他会话的内容替换。
                pet.open_ag_bubble()
                self.assertFalse(pet._is_chat_open)
                reply.setText("继续")
                shown = pet._bubble_text_lbl.text()
                pet._show_sync_event(SyncEvent("assistant", "后台回复", "message", source_id="b"))
                pet._on_bubble_timeout()
                self.assertTrue(pet._speech_bubble.isVisible())
                self.assertEqual(pet._bubble_text_lbl.text(), shown)

                send("继续")
                self.assertEqual(reply.text(), "继续")
                self.assertEqual(pet._ag_notice.text(), "示例失败")
                self.assertTrue(pet._ag_notice.isVisible())
                send("继续")
                self.assertEqual(reply.text(), "")
                self.assertFalse(pet._ag_notice.isVisible())
                self.assertEqual(pet._ag_poll_requests.get_nowait(), ("refresh", None))
                sender.send_message.assert_called_with("a", "继续")

                # 草稿跟着原对话，不会带到切换后的对话；CLI 对话只读。
                reply.setText("给 a 的草稿")
                switch("b")
                self.assertEqual(reply.text(), "")
                switch("a")
                self.assertEqual(reply.text(), "给 a 的草稿")
                switch("term", "antigravity-cli")
                pet.open_ag_bubble()
                self.assertFalse(pet._bubble_reply_panel.isVisible())

                # 客户端停在空对话页时，首条消息新建对话，并立即显示已写入的内容。
                pet._ag_sync_state.write("status", {"new": True, "manual": False, "switched": False})
                pet._consume_antigravity_changes()
                pet.open_ag_bubble()
                send("首条消息")
                sender.create_conversation.assert_called_once_with("首条消息")
                self.assertEqual(pet._ag_poll_requests.get_nowait(), ("created", "created"))
                pet._on_bubble_timeout()
                self.assertTrue(pet._speech_bubble.isVisible())
                switch("created", switched=True, recent=[
                    SyncEvent("user", "首条消息", "message", source_id="created"),
                ])
                pet._on_ag_target_ready(pet._ag_collector, True)
                self.assertEqual(pet._bubble_text_lbl.text(), "你：首条消息")
                self.assertTrue(pet._bubble_reply_panel.isEnabled())
                self.assertFalse(pet._bubble_sending)

                # 全程不进入聊天模式，普通聊天的输入与接口不受影响。
                self.assertFalse(pet._is_chat_open)
                self.assertEqual(pet._chat_input.text(), "普通聊天草稿")
                chat.ask.assert_not_called()
                pet.open_chat_dialog()
                self.assertFalse(pet._bubble_reply_panel.isVisible())
            finally:
                if pet._ag_send_worker is not None:
                    pet._ag_send_worker.wait(2000)
                pet.close()

    def test_images_are_shown_in_bubble_and_chat_cards(self) -> None:
        from unittest.mock import Mock, patch

        from PySide6.QtCore import Qt
        from PySide6.QtGui import QImage
        from PySide6.QtWidgets import QApplication

        from models.pet_settings import PetSettings
        from services.antigravity_chat_collector import SyncEvent
        from services.gemini_chat_service import GeminiChatService
        from services.sound_service import SoundService
        from services.sprite_manager import SpriteManager
        from services.system_monitor_service import SystemMonitorService
        from views.chat_image_strip import _ImageThumb
        from views.pet_window import PetWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, "home", return_value=Path(tmp)):
            root = Path(tmp)
            image = QImage(1600, 900, QImage.Format.Format_RGB32)
            image.fill(Qt.GlobalColor.cyan)
            shot = str(root / "shot.png")
            self.assertTrue(image.save(shot))
            chat = Mock(spec=GeminiChatService)
            chat.get_api_error.return_value = ""
            chat.resolve_chat_provider.return_value = ""
            pet = PetWindow(
                PetSettings(auto_walk=False, chat_sync_enabled=False, sound_enabled=False),
                Mock(settings_path=root / "settings.json"),
                SpriteManager(), SoundService(), SystemMonitorService(), chat,
            )
            try:
                pet.show()
                pet._frame_timer.stop()
                pet._ag_sync_timer.stop()
                pet._ag_mirror_active = True
                pet._ag_source_app = "antigravity"
                pet._ag_current_source_id = "a"

                pet._show_sync_event(SyncEvent("assistant", "看图", "message", source_id="a"))
                app.processEvents()
                text_height = pet._speech_bubble.height()
                pet._show_sync_event(SyncEvent(
                    "assistant", "看图", "message", source_id="a", replace=True, images=(shot,)
                ))
                app.processEvents()
                thumb = pet._bubble_images.findChild(_ImageThumb)
                self.assertTrue(thumb.isVisible())
                self.assertAlmostEqual(thumb.width() / thumb.height(), 16 / 9, delta=0.15)
                self.assertGreater(pet._speech_bubble.height(), text_height + 100)
                # 只有图片的消息不留空白文字行；换回普通台词后不残留图片。
                pet._show_sync_event(SyncEvent("assistant", "", "image", source_id="a", images=(shot,)))
                self.assertTrue(pet._bubble_text_lbl.isHidden())
                self.assertFalse(pet._bubble_images.isHidden())
                pet._hide_speech_bubble()
                pet.show_bubble("普通台词", 3.0, force=True)
                self.assertFalse(pet._bubble_text_lbl.isHidden())
                self.assertTrue(pet._bubble_images.isHidden())

                pet.open_chat_dialog()
                for event in (
                    SyncEvent("user", "", "message", source_id="a", images=(shot,)),
                    SyncEvent("system", "generate_image", "tool", source_id="a"),
                    SyncEvent("assistant", "画好", "message", source_id="a"),
                    SyncEvent(
                        "assistant", "画好了", "message", source_id="a", replace=True,
                        images=(shot, str(root / "missing.png")),
                    ),
                ):
                    pet._show_sync_event(event)
                app.processEvents()
                self.assertEqual(len(pet._ag_sync_labels), 3)
                self.assertTrue(pet._ag_sync_labels[0].isHidden())
                self.assertIsNone(pet._ag_sync_strips[1])
                self.assertEqual(pet._ag_sync_labels[2].text(), "画好了")
                # 读不到的图片以文字说明代替，不影响其余图片。
                strip = pet._ag_sync_strips[2]
                self.assertEqual(len(strip.findChildren(_ImageThumb)), 1)
                self.assertEqual(strip._layout.count(), 2)
                self.assertLessEqual(strip.width(), pet._bubble_scroll.viewport().width())
            finally:
                pet.close()

    def test_sidecar_input_routing_draft_and_cli_isolation(self) -> None:
        from unittest.mock import Mock, patch

        from PySide6.QtWidgets import QApplication

        from models.pet_settings import PetSettings
        from services.antigravity_chat_collector import SyncEvent
        from services.antigravity_chat_sender import AntigravityChatSender, AntigravitySendResult
        from services.gemini_chat_service import GeminiChatService
        from services.sound_service import SoundService
        from services.sprite_manager import SpriteManager
        from services.system_monitor_service import SystemMonitorService
        from views.pet_window import PetWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, "home", return_value=Path(tmp)):
            root = Path(tmp)
            chat = Mock(spec=GeminiChatService)
            chat.get_api_error.return_value = ""
            chat.resolve_chat_provider.return_value = ""
            sender = Mock(spec=AntigravityChatSender)
            sender.send_message.side_effect = [
                AntigravitySendResult(False, "demo", "示例失败"),
                AntigravitySendResult(True, "demo"),
            ]
            pet = PetWindow(
                PetSettings(auto_walk=False, chat_sync_enabled=False, sound_enabled=False),
                Mock(settings_path=root / "settings.json"),
                SpriteManager(), SoundService(), SystemMonitorService(), chat,
            )
            try:
                pet._ag_sync_timer.stop()
                pet._ag_sender = sender
                pet._ag_mirror_active = True
                pet._ag_source_app = "antigravity"
                pet._ag_current_source_id = "demo"
                pet._ag_db_path = str(root / "demo.db")
                pet._chat_input.setText("宠物聊天草稿")
                pet.open_chat_dialog()
                self.assertFalse(pet._chat_readonly)
                self.assertTrue(pet._chat_input.isEnabled())
                self.assertFalse(pet._chat_model_btn.isEnabled())
                self.assertIn("Antigravity", pet._chat_channel_badge.text())
                pet._chat_input.setText("-示例草稿")
                for failed in (True, False):
                    pet._submit_chat()
                    worker = pet._ag_send_worker
                    self.assertIs(worker.parent(), pet)
                    self.assertFalse(pet._chat_input.isEnabled())
                    self.assertTrue(worker.wait(2000))
                    app.processEvents()
                    self.assertIsNone(pet._ag_send_worker)
                    self.assertEqual(pet._chat_input.text(), "-示例草稿" if failed else "")
                    self.assertEqual(pet._ag_error, "示例失败" if failed else "")
                    self.assertFalse(pet._chat_message_rows)
                self.assertEqual(pet._ag_poll_requests.get_nowait(), ("refresh", None))
                self.assertEqual(sender.send_message.call_count, 2)
                sender.send_message.assert_called_with("demo", "-示例草稿")
                chat.ask.assert_not_called()
                self.assertFalse(pet._chat_archive.session_path().exists())

                # 桌面和终端可能有同名库。只保留当前会话，卡片不受短气泡队列上限影响。
                for i in range(12):
                    event = SyncEvent("user", "✦", "message", source_id="demo")
                    pet._ag_sync_state.write("events", {"items": [event]})
                pet._ag_sync_state.write("events", {"items": [
                    SyncEvent("assistant", "终端完成", "message", source_id="cli:demo"),
                    SyncEvent("assistant", "草", "message", source_id="demo"),
                ]})
                pet._ag_sync_state.write("events", {"items": [
                    SyncEvent("assistant", "草稿已收到", "message", replace=True, source_id="demo"),
                    SyncEvent("user", "下一轮", "message", source_id="demo"),
                ]})
                pet._consume_antigravity_changes()
                self.assertEqual(
                    [label.text() for label in pet._ag_sync_labels],
                    ["你：✦"] * 12 + ["草稿已收到", "你：下一轮"],
                )
                pet._chat_input.setText("桌面草稿")
                pet._ag_sync_state.write("status", {
                    "source_id": "term", "source_app": "antigravity-cli",
                    "db_path": str(root / "term.db"), "title": "终端",
                })
                pet._consume_antigravity_changes()
                self.assertTrue(pet._chat_readonly)
                self.assertFalse(pet._chat_input.isEnabled())
                self.assertIn("CLI", pet._chat_input.placeholderText())
                pet._chat_input.setText("不可发送")
                pet._submit_chat()
                self.assertEqual(sender.send_message.call_count, 2)
                pet._ag_sync_state.write("status", {
                    "source_id": "demo", "source_app": "antigravity",
                    "db_path": str(root / "demo.db"), "title": "桌面",
                })
                pet._consume_antigravity_changes()
                self.assertEqual(pet._chat_input.text(), "桌面草稿")
                pet._return_to_regular_chat()
                self.assertEqual(pet._chat_input.text(), "宠物聊天草稿")
                self.assertTrue(pet._chat_model_btn.isEnabled())
            finally:
                if pet._ag_send_worker is not None:
                    pet._ag_send_worker.wait(2000)
                pet.close()

    def test_pending_symbol_send_does_not_overwrite_regular_draft_after_stop(self) -> None:
        from unittest.mock import Mock, patch
        from PySide6.QtWidgets import QApplication
        from models.pet_settings import PetSettings
        from services.antigravity_chat_sender import AntigravityChatSender, AntigravitySendResult
        from services.gemini_chat_service import GeminiChatService
        from services.sound_service import SoundService
        from services.sprite_manager import SpriteManager
        from services.system_monitor_service import SystemMonitorService
        from views.pet_window import PetWindow

        app = QApplication.instance() or QApplication([])
        entered, resume = threading.Event(), threading.Event()
        sender = Mock(spec=AntigravityChatSender)

        def send(source_id, content):
            entered.set()
            resume.wait(timeout=4)
            return AntigravitySendResult(False, source_id, "示例失败")

        sender.send_message.side_effect = send
        sender.cancel.side_effect = resume.set
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, "home", return_value=Path(tmp)):
            pet = PetWindow(
                PetSettings(auto_walk=False, chat_sync_enabled=False, sound_enabled=False),
                Mock(settings_path=Path(tmp) / "settings.json"),
                SpriteManager(), SoundService(), SystemMonitorService(), GeminiChatService(),
            )
            try:
                pet._ag_sync_timer.stop()
                pet._ag_sender = sender
                pet._ag_mirror_active = True
                pet._ag_source_app = "antigravity"
                pet._ag_current_source_id = "demo"
                path = pet._ag_db_path = str(Path(tmp) / "demo.db")
                pet._chat_input.setText("普通草稿")
                pet.open_chat_dialog()
                pet._chat_input.setText("✦")
                pet._submit_chat()
                worker = pet._ag_send_worker
                self.assertTrue(entered.wait(2))
                pet._close_bubble_click()
                pet.stop_antigravity_sync(silent=True)
                self.assertTrue(worker.wait(1500))
                app.processEvents()
                sender.send_message.assert_called_once_with("demo", "✦")
                self.assertIsNone(pet._ag_send_worker)
                self.assertEqual(pet._ag_drafts[path][0], "✦")
                self.assertEqual(pet._chat_input.text(), "普通草稿")
                self.assertFalse(pet._ag_viewing_sync)
                self.assertFalse(pet._ag_error)
            finally:
                resume.set()
                pet.close()

    def test_old_probe_cannot_overwrite_reconnected_collector(self) -> None:
        from unittest.mock import Mock, patch

        from PySide6.QtWidgets import QApplication

        from models.pet_settings import PetSettings
        from services.gemini_chat_service import GeminiChatService
        from services.sound_service import SoundService
        from services.sprite_manager import SpriteManager
        from services.system_monitor_service import SystemMonitorService
        from views.pet_window import PetWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service = AntigravityChatSyncService((root,))
            for name in ("old.db", "new.db"):
                _create_db(root / name, [(0, 14, b"", _user(name))])
            old = service.read_conversation(root / "old.db")
            new = service.read_conversation(root / "new.db")
            pet = PetWindow(
                PetSettings(auto_walk=False, chat_sync_enabled=True, sound_enabled=False),
                Mock(settings_path=root / "settings.json"),
                SpriteManager(), SoundService(), SystemMonitorService(), GeminiChatService(),
            )
            pet._ag_sync_service = service
            entered, resume = threading.Event(), threading.Event()
            workers = []
            watch = AntigravityChatCollector.watch

            def delayed_watch(collector, conversation):
                if conversation is old:
                    workers.append(threading.current_thread())
                    entered.set()
                    resume.wait(timeout=5)
                watch(collector, conversation)

            try:
                with (
                    patch.object(service, "latest_conversation", side_effect=[old, new, new]),
                    patch.object(AntigravityChatCollector, "watch", delayed_watch),
                    patch.object(pet, "_start_ag_poll_thread"),
                ):
                    pet._probe_antigravity_sync_async()
                    self.assertTrue(entered.wait(timeout=2))
                    old_token = pet._ag_probe_cancel
                    pet.set_antigravity_sync_enabled(False, silent=True)
                    pet.set_antigravity_sync_enabled(True, silent=True)
                    resume.set()
                    workers[0].join(timeout=2)
                    self.assertFalse(workers[0].is_alive())
                    app.processEvents()
                    self.assertEqual(pet._ag_current_source_id, "new")
                    self.assertEqual(pet._ag_collector._source_id, "new")
                    self.assertFalse(pet._ag_sync_state.has_changes_since(pet._ag_baseline))

                    # 即使上一轮的回调已经在 Qt 队列中，它也不能清除新探测的标记。
                    pet.stop_antigravity_sync(silent=True)
                    pet._probe_antigravity_sync_async()
                    new_token = pet._ag_probe_cancel
                    pet._on_ag_silent_connect_ready(old_token, None)
                    self.assertIs(pet._ag_probe_cancel, new_token)
                    deadline = time.monotonic() + 2.0
                    while not pet._ag_mirror_active and time.monotonic() < deadline:
                        app.processEvents()
                        time.sleep(0.005)
                    self.assertTrue(pet._ag_mirror_active)
                    self.assertEqual(pet._ag_collector._source_id, "new")
            finally:
                resume.set()
                pet.close()

    def test_long_sync_bubble_does_not_switch_to_chat_mode_after_closing_chat(self) -> None:
        from unittest.mock import Mock

        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication

        from models.pet_settings import PetSettings
        from services.antigravity_chat_collector import SyncEvent
        from services.gemini_chat_service import GeminiChatService
        from services.sound_service import SoundService
        from services.sprite_manager import SpriteManager
        from services.system_monitor_service import SystemMonitorService
        from views.pet_window import PetWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            settings = PetSettings(
                auto_walk=False, chat_sync_enabled=False, show_speech_bubble=True
            )
            service = Mock(settings_path=Path(tmp) / "settings.json")
            pet = PetWindow(
                settings,
                service,
                SpriteManager(),
                SoundService(),
                SystemMonitorService(),
                GeminiChatService(),
            )
            try:
                pet.show()
                pet._frame_timer.stop()
                pet._ag_mirror_active = True

                # 打开再关闭聊天模式后，非聊天状态应保持普通气泡，不切回聊天消息卡片区。
                pet.open_chat_dialog()
                app.processEvents()
                pet._close_bubble_click()
                app.processEvents()

                pet._show_sync_event(SyncEvent("user", "示例提问", "message"))
                app.processEvents()
                self.assertFalse(pet._is_chat_open)
                self.assertFalse(pet._chat_messages_panel.isVisible())
                self.assertTrue(pet._bubble_text_lbl.isVisible())

                long_context = (
                    "Long path: https://example.com/" + "very_long_segment_" * 12 + "\n\n"
                    + "这是一段较长的同步思维上下文，用于验证普通气泡保持紧凑换行展示。\n" * 60
                )
                pet._show_sync_event(SyncEvent("system", long_context, "thinking"))
                app.processEvents()
                self.assertFalse(pet._is_chat_open)
                self.assertFalse(pet._chat_messages_panel.isVisible())
                self.assertTrue(pet._bubble_text_lbl.isVisible())
                self.assertEqual(pet._bubble_scroll.horizontalScrollBar().maximum(), 0)

                pet._show_sync_event(
                    SyncEvent("system", long_context + "续写结尾", "thinking", replace=True)
                )
                app.processEvents()
                self.assertFalse(pet._chat_messages_panel.isVisible())
                self.assertTrue(pet._bubble_text_lbl.isVisible())
                self.assertTrue(pet._bubble_text_lbl.text().endswith("续写结尾"))

                # 点击固定思维气泡后收到其他同步事件，也不应切出聊天卡片面板。
                QTest.mouseClick(pet._bubble_text_lbl, Qt.MouseButton.LeftButton)
                app.processEvents()
                pet._show_sync_event(SyncEvent("assistant", "普通回复", "message"))
                app.processEvents()
                self.assertFalse(pet._chat_messages_panel.isVisible())
                self.assertTrue(pet._bubble_text_lbl.isVisible())

                # 重新进入聊天模式时，应能看到关闭期间累计记录的全部实时同步事件。
                pet.open_chat_dialog()
                app.processEvents()
                self.assertTrue(pet._is_chat_open)
                self.assertTrue(pet._ag_viewing_sync)
                self.assertTrue(pet._chat_messages_panel.isVisible())
                self.assertEqual(len(pet._ag_sync_events), 3)
                self.assertEqual(len(pet._ag_sync_labels), 3)

                # 再次关闭聊天并停止同步时，不应把普通气泡切回聊天面板或覆盖气泡内容。
                pet._close_bubble_click()
                app.processEvents()
                pet.show_bubble("正常提示气泡", 3.0, force=True)
                app.processEvents()
                pet.stop_antigravity_sync(silent=True)
                app.processEvents()
                self.assertFalse(pet._is_chat_open)
                self.assertFalse(pet._chat_messages_panel.isVisible())
                self.assertTrue(pet._bubble_text_lbl.isVisible())
                self.assertEqual(pet._bubble_text_lbl.text(), "正常提示气泡")
            finally:
                pet.close()

    def test_sync_poses_fixed_per_turn_completion_standard_mode_and_isolation(self) -> None:
        from unittest.mock import Mock

        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication

        from models.pet_settings import PetSettings, PetStyleMode
        from models.pet_state import PetState
        from services.antigravity_chat_collector import SyncEvent
        from services.gemini_chat_service import GeminiChatService
        from services.sound_service import SoundService
        from services.sprite_manager import SpriteManager
        from services.system_monitor_service import SystemMonitorService
        from views.pet_window import (
            PetWindow,
            _SYNC_BUSY_POSES,
            _SYNC_DONE_POSE,
            _SYNC_REPLACE_INTERVAL,
        )

        app = QApplication.instance() or QApplication([])
        sprites = SpriteManager()
        sprites.preload_all()
        with tempfile.TemporaryDirectory() as tmp:
            settings = PetSettings(
                auto_walk=False, chat_sync_enabled=False, show_speech_bubble=True
            )
            service = Mock(settings_path=Path(tmp) / "settings.json")
            pet = PetWindow(
                settings,
                service,
                sprites,
                SoundService(),
                SystemMonitorService(),
                GeminiChatService(),
            )
            try:
                pet.show()
                pet._frame_timer.stop()
                pet._ag_mirror_active = True
                # 清除启动问候动作，验证每轮新对话随机选定并固定前 4 个动作之一。
                pet._override_pose = None
                pet._override_is_autonomous = False
                pet._override_is_sync = False

                self.assertEqual(
                    _SYNC_BUSY_POSES,
                    (
                        PetState.BUSY_LEFT,
                        PetState.BUSY_RIGHT,
                        PetState.SWAMPED_LEFT,
                        PetState.SWAMPED_RIGHT,
                    ),
                )

                # 1. 新一轮对话开始：随机选定前 4 个动作之一，在思考/工具/异常等未完成阶段保持固定不变。
                pet._show_sync_event(SyncEvent("user", "第一轮任务", "message"))
                app.processEvents()
                turn1_pose = pet._override_pose
                self.assertIn(turn1_pose, _SYNC_BUSY_POSES)
                self.assertTrue(pet._override_is_sync)
                self.assertTrue(pet._sync_busy_active)
                self.assertEqual(pet._bubble_text_lbl.text(), "你：第一轮任务")

                # 即使新一轮用户气泡先 3 秒超时关闭，未完成前本轮动作依然保持固定。
                pet._on_bubble_timeout()
                app.processEvents()
                self.assertEqual(pet._override_pose, turn1_pose)
                self.assertTrue(pet._sync_busy_active)

                pet._show_sync_event(SyncEvent("system", "正在思考方案\n" * 60, "thinking"))
                app.processEvents()
                self.assertEqual(pet._override_pose, turn1_pose)
                self.assertTrue(pet._bubble_text_lbl.text().startswith("💭 正在思考方案"))

                # 同步进行中普通非强制气泡不得覆盖实时消息，且同步期间不触发无操作随机台词。
                pet.show_bubble("普通闲聊消息", 3.0, force=False)
                self.assertTrue(pet._bubble_text_lbl.text().startswith("💭 正在思考方案"))
                self.assertFalse(pet._can_trigger_idle_speech())

                # 工具调用与中间工具异常均属未完成阶段，动作保持与本轮一致不重新随机。
                pet._show_sync_event(SyncEvent("system", "run_command · 执行检查", "tool"))
                pet._frame_timer_tick()
                self.assertEqual(pet._override_pose, turn1_pose)
                pet._show_sync_event(SyncEvent("system", "run_command · 失败重试", "error"))
                self.assertEqual(pet._override_pose, turn1_pose)
                self.assertTrue(pet._sync_busy_active)

                # 切换到标准立绘版：保持同一固定忙碌动作并加载标准版对应贴图。
                pet._settings.style_mode = PetStyleMode.STANDARD
                pet._refresh_sprite_visual()
                self.assertEqual(pet._override_pose, turn1_pose)
                self.assertIs(pet._active_static_pixmap, sprites.get(turn1_pose, PetStyleMode.STANDARD))

                # 点击固定思维气泡并滚动到底部后，完成回复仍应切到开心（hum）动作并刷新气泡到顶部。
                pet._show_sync_event(SyncEvent("system", "最终整理思路\n" * 60, "thinking"))
                app.processEvents()
                bar = pet._bubble_scroll.verticalScrollBar()
                if bar.maximum() > 0:
                    bar.setValue(bar.maximum())
                QTest.mouseClick(pet._bubble_text_lbl, Qt.MouseButton.LeftButton)
                app.processEvents()
                self.assertTrue(pet._sync_thinking_pinned)

                pet._show_sync_event(SyncEvent("assistant", "任务已完成啦！\n" * 50, "message"))
                app.processEvents()
                self.assertEqual(pet._override_pose, _SYNC_DONE_POSE)
                self.assertIs(pet._active_static_pixmap, sprites.get(_SYNC_DONE_POSE, PetStyleMode.STANDARD))
                self.assertFalse(pet._sync_busy_active)
                self.assertIsNone(pet._sync_turn_pose)
                self.assertFalse(pet._sync_thinking_pinned)
                self.assertTrue(pet._bubble_text_lbl.text().startswith("任务已完成啦！"))
                self.assertEqual(bar.value(), bar.minimum())
                self.assertTrue(pet._bubble_timer.isActive())

                # 2. 节流窗口内的末次流式续写不应丢失，下一拍补刷后气泡应显示最终文本。
                pet._ag_last_replace = time.monotonic()
                pet._ag_sync_state.write(
                    "events",
                    {
                        "items": [SyncEvent("assistant", "最终完整回复✦", "message", replace=True)],
                        "replace": True,
                    },
                )
                pet._consume_antigravity_changes()
                self.assertIsNotNone(pet._ag_pending_replace)
                pet._ag_last_replace -= _SYNC_REPLACE_INTERVAL + 0.05
                pet._play_antigravity_queue()
                app.processEvents()
                self.assertIsNone(pet._ag_pending_replace)
                self.assertEqual(pet._bubble_text_lbl.text(), "最终完整回复✦")
                self.assertEqual(pet._override_pose, _SYNC_DONE_POSE)

                # 3. 下一轮新对话在标准版下同样从前 4 个动作中重新随机选定（避开上一轮动作）。
                pet._show_sync_event(SyncEvent("user", "第二轮任务", "message"))
                app.processEvents()
                turn2_pose = pet._override_pose
                self.assertIn(turn2_pose, _SYNC_BUSY_POSES)
                self.assertNotEqual(turn2_pose, turn1_pose)
                self.assertIs(pet._active_static_pixmap, sprites.get(turn2_pose, PetStyleMode.STANDARD))

                # 3.5 工作期间屏蔽除查看额度外的全部交互动作，查看额度放行并在额度动作结束后回到固定工作动作。
                from datetime import datetime, timedelta, timezone
                from types import SimpleNamespace
                from PySide6.QtCore import QEvent, QPointF
                from PySide6.QtGui import QMouseEvent

                self.assertTrue(pet._is_sync_working_locked())
                pat_before = pet._settings.total_pats
                pet.trigger_pat()
                pet._handle_body_poke(
                    time.monotonic(), QPointF(100.0, 200.0), pet._get_local_sprite_rect(), is_double_click=False
                )
                pet.preview_state(PetState.STRETCH)
                pet.show_and_greet("测试打招呼")
                self.assertEqual(pet._settings.total_pats, pat_before)
                self.assertEqual(pet._override_pose, turn2_pose)
                self.assertFalse(pet._is_drag_float_allowed())
                self.assertFalse(pet._process_drag_shake_step(80.0, 0.0, time.monotonic(), 0.0))

                # 双击身体仍直接放行查看额度，并允许播放额度查询动作，查完过期后恢复本轮固定工作动作。
                quota_calls = []
                pet.open_quota_requested.connect(lambda: quota_calls.append(True))
                body_rect = pet._get_local_sprite_rect()
                body_pt = QPointF(body_rect.center().x(), body_rect.top() + body_rect.height() * 0.75)
                dbl = QMouseEvent(
                    QEvent.Type.MouseButtonDblClick,
                    body_pt,
                    body_pt,
                    Qt.MouseButton.LeftButton,
                    Qt.MouseButton.LeftButton,
                    Qt.KeyboardModifier.NoModifier,
                )
                pet._on_stage_mouse_double_click(dbl)
                self.assertEqual(len(quota_calls), 1)

                pet.react_quota_lookup_started()
                self.assertEqual(pet._override_pose, PetState.SEARCHING)
                pet.react_quota_lookup_finished(SimpleNamespace(success=True))
                self.assertEqual(pet._override_pose, PetState.HAPPY)
                # 额度动作播完后若仍在工作期，自动回到本轮固定工作动作。
                pet._override_until_utc = datetime.now(timezone.utc) - timedelta(seconds=1)
                pet._frame_timer_tick()
                self.assertEqual(pet._override_pose, turn2_pose)

                # 工作屏蔽期放行贴边吸附：拖至屏幕左侧松手进入贴边态，同步事件不覆盖贴边形象，拖回桌面恢复工作动作。
                from models.pet_settings import DockSide

                area, srect, _, _, _, floor_top = pet._visible_sprite_work_bounds()
                pet._settings.edge_dock_enabled = True
                dock_y = int(round(floor_top))
                pet.move(int(round(area.left() - srect.left() + 8.0)), dock_y)
                pet._is_dragging = True
                pet._finish_drag_release(time.monotonic())
                self.assertEqual(pet._settings.docked_side, DockSide.LEFT)
                self.assertIsNone(pet._override_pose)
                self.assertEqual(pet._visual_state, PetState.EDGE_LEFT)
                # 贴边期间继续收到工作事件与帧刷新，仍保持贴边状态与同步气泡不被覆盖。
                self.assertTrue(pet._sync_bubble_active and pet._speech_bubble.isVisible())
                pet._show_sync_event(SyncEvent("system", "贴边中工具调用", "tool"))
                pet.set_speech_bubble_enabled(False)
                pet.set_speech_bubble_enabled(True)
                pet._show_sync_event(SyncEvent("user", "✦", "message"))
                pet._frame_timer_tick()
                self.assertEqual(pet._settings.docked_side, DockSide.LEFT)
                self.assertIsNone(pet._override_pose)
                self.assertTrue(pet._sync_bubble_active and pet._speech_bubble.isVisible())
                self.assertEqual(pet._bubble_text_lbl.text(), "⚙ 贴边中工具调用")
                # 从侧边拖回桌面松手：恢复本轮固定工作动作。
                pet._drag_start_global = QPointF(float(area.left() + 40), float(dock_y + 120))
                pet._last_move_global = QPointF(float(area.left() + 40), float(dock_y + 120))
                pet._win_start_left = float(pet.x())
                pet._win_start_top = float(pet.y())
                pet._start_drag_at_global_pos(QPointF(float(area.left() + 280), float(dock_y + 120)))
                self.assertEqual(pet._settings.docked_side, DockSide.NONE)
                self.assertEqual(pet._override_pose, turn2_pose)
                pet._finish_drag_release(time.monotonic())
                self.assertEqual(pet._settings.docked_side, DockSide.NONE)
                self.assertEqual(pet._override_pose, turn2_pose)
                self.assertFalse(pet._is_falling)

                # 工作屏蔽期放行回弹系列物理交互：拖拽跟手倾角、松手甩动抛掷弹跳与点击 Q 弹挤压均生效且保持工作动作。
                pet._is_dragging = True
                pet._motion_engine.push_drag_velocity(900.0, -300.0)
                pet._update_sprite_transforms(0.1)
                self.assertGreater(abs(pet._final_transform.angle), 0.5)
                t_fling = time.monotonic()
                pet._drag_trail.clear()
                for i in range(9):
                    pet._drag_trail.add_sample(400.0 + i * 24.0, 360.0 - i * 10.0, t_fling + i * 0.016)
                pet._finish_drag_release(t_fling + 8 * 0.016 + 0.01)
                self.assertTrue(pet._is_falling)
                self.assertGreater(pet._throw_vx, 400.0)
                self.assertTrue(pet._motion_engine.squash_spring.is_active)
                self.assertEqual(pet._override_pose, turn2_pose)
                # 复位落地态后验证点击放行 Q 弹回弹但不切换姿态或增加摸头计数。
                pet._is_falling = False
                pet._throw_vx = 0.0
                pet._fall_velocity_y = 0.0
                pet._motion_engine.reset_transient_effects(clear_drag_tilt=True)
                pat_count_click = pet._settings.total_pats
                pet._mouse_down = True
                pet._is_dragging = False
                click_rel = QMouseEvent(
                    QEvent.Type.MouseButtonRelease,
                    body_pt,
                    body_pt,
                    Qt.MouseButton.LeftButton,
                    Qt.MouseButton.NoButton,
                    Qt.KeyboardModifier.NoModifier,
                )
                pet._on_stage_mouse_release(click_rel)
                self.assertTrue(pet._motion_engine.squash_spring.is_active)
                self.assertEqual(pet._override_pose, turn2_pose)
                self.assertEqual(pet._settings.total_pats, pat_count_click)

                # 4. 锁定交互动作播放期与打盹模式下，同步事件不得强行打断当前动作。
                pet._set_temporary_pose(PetState.REDHOT, 5.0, locked=True)
                pet._show_sync_event(SyncEvent("system", "工具调用中", "tool"))
                self.assertEqual(pet._override_pose, PetState.REDHOT)
                pet._override_locked = False
                pet._override_pose = None
                pet._settings.doze_mode = True
                pet._show_sync_event(SyncEvent("assistant", "打盹期间完成", "message"))
                self.assertIsNone(pet._override_pose)
                pet._settings.doze_mode = False

                # 5. 回复完成结束后释放全部交互动作，且同步气泡关闭后普通消息气泡逻辑恢复正常。
                pet._show_sync_event(SyncEvent("assistant", "回复完成，准备结束播报", "message"))
                app.processEvents()
                self.assertEqual(pet._override_pose, _SYNC_DONE_POSE)
                self.assertFalse(pet._is_sync_working_locked())
                self.assertFalse(pet._sync_waiting_for_reply)
                pet._on_bubble_timeout()
                app.processEvents()
                self.assertFalse(pet._sync_bubble_active)
                pet.trigger_pat()
                self.assertEqual(pet._override_pose, PetState.PAT)
                self.assertEqual(pet._settings.total_pats, pat_before + 1)
                pet.show_bubble("恢复正常气泡消息", 3.0, force=False)
                app.processEvents()
                self.assertTrue(pet._speech_bubble.isVisible())
                self.assertEqual(pet._bubble_text_lbl.text(), "恢复正常气泡消息")

                # 6. 多对话并发工作：其中一个完成时刷新气泡但保持工作动作与交互屏蔽，全部完成后才切开心并释放。
                pet._override_pose = None
                pet._override_is_autonomous = False
                pet._override_is_sync = False
                pet._show_sync_event(SyncEvent("user", "并发任务 A", "message", source_id="conv_a"))
                app.processEvents()
                multi_pose = pet._override_pose
                self.assertIn(multi_pose, _SYNC_BUSY_POSES)
                self.assertTrue(pet._is_sync_working_locked())

                pet._show_sync_event(SyncEvent("user", "并发任务 B", "message", source_id="conv_b"))
                app.processEvents()
                self.assertEqual(pet._override_pose, multi_pose)
                self.assertEqual(pet._sync_working_sessions, {"conv_a", "conv_b"})

                # 会话 B 先完成：气泡刷新为 B 的回复，但因为 A 仍在工作，不退出工作动作也不释放摸头。
                pet._show_sync_event(SyncEvent("assistant", "任务 B 完成啦", "message", source_id="conv_b"))
                app.processEvents()
                self.assertEqual(pet._bubble_text_lbl.text(), "任务 B 完成啦")
                self.assertEqual(pet._override_pose, multi_pose)
                self.assertTrue(pet._is_sync_working_locked())
                self.assertEqual(pet._sync_working_sessions, {"conv_a"})
                pats_mid = pet._settings.total_pats
                pet.trigger_pat()
                self.assertEqual(pet._settings.total_pats, pats_mid)

                # 会话 A 也完成后：所有工作会话结束，切开心（hum）、刷新气泡并释放交互。
                pet._show_sync_event(SyncEvent("assistant", "任务 A 也完成啦", "message", source_id="conv_a"))
                app.processEvents()
                self.assertEqual(pet._bubble_text_lbl.text(), "任务 A 也完成啦")
                self.assertEqual(pet._override_pose, _SYNC_DONE_POSE)
                self.assertFalse(pet._is_sync_working_locked())
                self.assertEqual(pet._sync_working_sessions, set())
                pet.trigger_pat()
                self.assertEqual(pet._override_pose, PetState.PAT)
                self.assertEqual(pet._settings.total_pats, pats_mid + 1)

                # 7. 用户取消或无工作流程空闲自动取消时，回归正常待机且不切开心动作，同时释放交互与气泡常亮。
                pet._override_pose = None
                pet._override_is_autonomous = False
                pet._override_is_sync = False
                pet._show_sync_event(SyncEvent("system", "正在思考中", "thinking", source_id="conv_cancel"))
                app.processEvents()
                self.assertIn(pet._override_pose, _SYNC_BUSY_POSES)
                self.assertTrue(pet._is_sync_working_locked())
                self.assertTrue(pet._sync_waiting_for_reply)

                pet._apply_sync_working_snapshot(set(), completed=False, has_pending_events=False)
                app.processEvents()
                self.assertIsNone(pet._override_pose)
                self.assertFalse(pet._is_sync_working_locked())
                self.assertFalse(pet._sync_waiting_for_reply)
                self.assertTrue(pet._bubble_timer.isActive())

                # 流式结束包没有正文时保留有效内容，同时解除工作态和气泡常亮。
                pet._show_sync_event(SyncEvent("assistant", "有效回复", "message", in_progress=True))
                pet._show_sync_event(SyncEvent("assistant", "…", "message", replace=True))
                self.assertEqual(pet._bubble_text_lbl.text(), "有效回复")
                self.assertFalse(pet._is_sync_working_locked())
                self.assertFalse(pet._sync_waiting_for_reply)
                self.assertTrue(pet._bubble_timer.isActive())
            finally:
                pet.close()


if __name__ == "__main__":
    unittest.main()
