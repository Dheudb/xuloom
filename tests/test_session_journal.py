"""Recovery and publication invariants for large conversations."""
import asyncio
import json
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from xuloom.core import session_journal as journal
from xuloom.core.run_result import RunResult
from xuloom.core.session import SessionManager
from xuloom.core.session_lock import SessionConflictError
from xuloom.core.storage import atomic_bytes


class ReceiptTests(unittest.TestCase):
    def test_expected_stops_are_distinct_from_crashes(self):
        for reason, expected in {"input_required": "waiting_input", "approval_required": "waiting_approval",
                                 "budget_exhausted": "budget_exhausted", "cost_limit": "budget_exhausted",
                                 "turn_limit": "budget_exhausted",
                                 "session_busy": "busy", "blocked": "blocked", "api_error": "crashed",
                                 "completed": "completed", "cancelled": "cancelled"}.items():
            with self.subTest(reason=reason):
                result = RunResult("", reason, True)
                self.assertEqual(result.status, expected)
                self.assertEqual(result.to_dict()["status"], expected)
                self.assertEqual(result.legacy_status, reason if reason in ("completed", "cancelled") else "crashed")
                self.assertEqual(result.ok, reason == "completed")
        self.assertEqual(RunResult("", "completed", False).status, "crashed")


class JournalTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name, "long.json")
        self.base = Path(str(self.path) + ".snapshot")
        self.writer = SessionManager(tmp.name)
        self.addCleanup(self.writer.release_writer)
        self.messages = [{"role": "user", "content": "开场\n" + "a" * 1100000}, {"numbers": [True]}]
        self.save()

    def save(self, **meta):
        self.assertTrue(self.writer.save_session_state("long", self.messages, meta), self.writer.last_save_error)
        with SessionManager(self.path.parent) as other:
            state = other.load_session_state("long")
            self.assertEqual(state["messages"], self.messages)
            self.assertEqual(state["metadata"], meta)
            self.assertTrue(other.large_session("long"))

    def test_small_writes_reload_edits_and_periodic_compaction(self):
        self.messages.append({"role": "assistant", "content": "tail"})
        self.save(turn=1)
        self.assertLess(self.path.stat().st_size, 4096)
        self.assertTrue(self.base.exists())
        self.assertEqual(json.loads(self.path.read_bytes())["messages"]["title"], "开场")
        self.messages[1]["numbers"][0] = 1
        self.messages.pop()
        self.save(turn=2)
        self.assertIs(type(self.writer.load_session("long")[1]["numbers"][0]), int)
        self.save(turn=3)
        self.assertLess(self.path.stat().st_size, 4096)
        with patch("xuloom.core.session_journal.SNAPSHOT_INTERVAL", 4):
            self.save(turn=4)
        self.assertFalse(self.base.exists())
        self.assertEqual(json.loads(self.path.read_bytes())["messages"], self.messages)

    def test_failed_and_ambiguous_publication(self):
        initial = self.path.read_bytes()
        with patch("xuloom.core.storage.atomic_bytes", side_effect=OSError("full")):
            self.assertFalse(self.writer.save_session_state("long", self.messages))
        self.assertEqual(self.path.read_bytes(), initial)
        self.messages.append({"content": "once"})
        def publish_then_raise(path, data):
            atomic_bytes(path, data)
            raise OSError("lost acknowledgement")
        with patch("xuloom.core.storage.atomic_bytes", publish_then_raise):
            self.save()
        self.assertLess(self.path.stat().st_size, 4096)
        self.save()
        self.assertEqual(json.loads(self.path.read_bytes())["revision"], 3)

    def test_damaged_or_missing_snapshot_never_overwritten(self):
        self.save()
        before = self.path.read_bytes()
        for damage in (lambda: self.base.write_bytes(b"{}"), self.base.unlink):
            damage()
            with self.assertRaises(SessionConflictError):
                self.writer.load_session_state("long")
            self.assertFalse(self.writer.save_session_state("long", self.messages))
            self.assertEqual(self.path.read_bytes(), before)

    def test_corrupt_log_or_external_revision_is_a_conflict(self):
        self.save()
        raw = json.loads(self.path.read_bytes())
        raw["messages"]["entries"][0]["keep"] = -1
        self.path.write_text(json.dumps(raw), encoding="utf8")
        with self.assertRaises(SessionConflictError):
            self.writer.load_session_state("long")
        self.assertFalse(self.writer.save_session_state("long", []))

    def test_replay_checks_sequence_even_with_valid_checksum(self):
        self.save()
        raw = json.loads(self.path.read_bytes())
        del raw["checksum"]
        raw["messages"]["entries"][0]["revision"] += 1
        raw["checksum"] = journal._checksum(raw)
        self.path.write_text(json.dumps(raw), encoding="utf8")
        with self.assertRaises(SessionConflictError):
            journal.read_checkpoint(self.path)

    def test_warm_snapshot_and_head_conflicts(self):
        self.save()
        self.writer.release_writer()
        with SessionManager(self.path.parent) as other:
            messages = other.load_session("long")
            messages.append({"content": "winner"})
            self.assertTrue(other.save_session_state("long", messages))
        self.writer.get_recent_sessions()
        self.assertFalse(self.writer.save_session_state("long", self.messages))
        self.assertEqual(journal.read_checkpoint(self.path)["messages"], messages)

    def test_rotation_failure_and_reader_crossing_a_rotation(self):
        with patch("xuloom.core.session_journal.os.link", side_effect=OSError("no links")):
            self.save(turn=1)
        before = self.path.read_bytes()
        self.messages.append({"content": "latest"})
        with patch.object(journal, "SNAPSHOT_INTERVAL", 2):
            with patch("xuloom.core.storage._atomic_write", side_effect=OSError("full")):
                self.assertFalse(self.writer.save_session_state("long", self.messages))
            self.assertEqual(self.path.read_bytes(), before)
            self.assertEqual(journal.read_checkpoint(self.path)["metadata"], {"turn": 1})
            replay = journal._replay
            def race(path, head):
                self.assertTrue(self.writer.save_session_state("long", self.messages))
                return replay(path, head)
            with patch.object(journal, "_replay", race):
                self.assertEqual(journal.read_checkpoint(self.path)["messages"], self.messages)
        self.assertFalse(self.base.exists())

    def test_editing_replayed_suffix_does_not_mutate_the_baseline(self):
        self.messages.append({"content": [{"text": "first"}]})
        self.save()
        self.messages = self.writer.load_session("long")
        self.messages[-1]["content"][0]["text"] = "second"
        self.save()
        self.assertEqual(len(json.loads(self.path.read_bytes())["messages"]["entries"]), 2)
        self.messages.append({"content": "x" * 1100000})
        self.save()
        self.assertFalse(self.base.exists())

    def test_cancelled_owner_waits_for_detached_delta(self):
        started, release = threading.Event(), threading.Event()
        def publish(path, data):
            started.set()
            if not release.wait(5):
                raise TimeoutError("loop blocked")
            atomic_bytes(path, data)

        async def check():
            self.messages.append({"content": "frozen"})
            with patch("xuloom.core.storage.atomic_bytes", publish):
                task = asyncio.create_task(self.writer.save_owned_checkpoint("long", self.messages, {}))
                try:
                    self.assertTrue(await asyncio.to_thread(started.wait, 3))
                    self.messages[-1]["content"] = "later"
                    task.cancel()
                    await asyncio.sleep(0)
                    self.assertFalse(task.done())
                finally:
                    release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertEqual(journal.read_checkpoint(self.path)["messages"][-1]["content"], "frozen")
            self.save()
        asyncio.run(check())

    def test_rotation_uses_bounded_encoder_and_preserves_numeric_types(self):
        self.messages = [{"role": "user", "content": [{"type": "text", "text": "界" * 5000}]} for _ in range(160)]
        self.messages.append({"values": [True, -0.0, 1.1]})
        self.save()
        self.messages = self.writer.load_session("long")
        self.messages[-1]["values"][:2] = [1, 0.0]
        self.save()
        restored = journal.read_checkpoint(self.path)["messages"]
        self.assertEqual(json.dumps(restored[-1]), json.dumps(self.messages[-1]))
        self.messages.append({"content": "last"})
        encode = journal.encode
        def bounded(value):
            if isinstance(value, dict) and isinstance(value.get("messages"), list):
                raise AssertionError("encoded the entire transcript")
            return encode(value)
        with patch.object(journal, "SNAPSHOT_INTERVAL", 2), patch.object(journal, "encode", bounded):
            self.save()
        self.assertEqual(json.loads(self.path.read_bytes())["messages"], self.messages)

    def test_delete_removes_both_files(self):
        self.save()
        self.assertTrue(self.base.exists())
        self.assertTrue(self.writer.delete_session("long"))
        self.assertFalse(self.base.exists())
        self.assertFalse(self.path.exists())
