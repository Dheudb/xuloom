"""The journal stores receipt changes, not an ever-growing metadata copy."""
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from tests.test_model_adapters import AdapterFixture
from xuloom.core import session_journal as journal
from xuloom.core.session import SessionManager
from xuloom.core.session_lock import SessionConflictError
from xuloom.core.storage import atomic_bytes


def row(i):
    return {"tool_use_id": str(i), "user_turn_id": "task", "status": "ok",
            "tool_result": {"content": str(i) + ("x" * 4000), "is_error": False}}


class ReceiptJournalTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.manager = SessionManager(folder.name)
        self.addCleanup(self.manager.release_writer)
        self.path = Path(folder.name, "task.json")
        self.recent = [row(i) for i in range(300)]
        self.metadata = {"tool_activity": {"recent": self.recent, "in_progress": {}}}
        self.messages = [{"content": "go"}]

    def save(self):
        self.assertTrue(self.manager.save_session_state("task", self.messages, self.metadata),
                        self.manager.last_save_error)

    def test_large_receipt_set_stays_incremental_and_reloads_during_rotation(self):
        self.save()
        self.assertGreater(self.path.stat().st_size, journal.MAX_HEAD_BYTES)
        with patch.object(journal, "SNAPSHOT_INTERVAL", 4):
            for i in range(1, 10):
                self.messages.append({"content": str(i)})
                self.recent.insert(0, row(-i))
                self.save()
                self.assertEqual(self.path.stat().st_size < 20000, i % 4 != 0)
                if i % 4:
                    self.assertEqual(len(json.loads(self.path.read_bytes())["metadata"]["tool_activity"]["recent"]), i % 4)
                self.assertEqual(journal.read_checkpoint(self.path)["metadata"], self.metadata)
                if i == 2:
                    self.manager.release_writer()
                    self.manager = SessionManager(self.path.parent)
                    self.addCleanup(self.manager.release_writer)
                    self.assertEqual(self.manager.load_session_state("task")["metadata"], self.metadata)

    def test_many_small_results_switch_before_the_head_becomes_large(self):
        self.recent[:] = [{"tool_use_id": str(i), "content": "x" * 850} for i in range(40)]
        self.save()
        self.assertLess(self.path.stat().st_size, 64 * 1024)
        self.recent.insert(0, {"tool_use_id": "new", "content": "new result"})
        self.save()
        self.assertLess(self.path.stat().st_size, 2048)
        self.assertEqual(journal.read_checkpoint(self.path)["metadata"], self.metadata)

    def test_empty_message_stream_and_tail_edits_are_exact(self):
        self.messages = []
        self.save()
        self.recent.insert(0, row(-1))
        self.save()
        self.assertLess(self.path.stat().st_size, 10000)
        self.recent[20]["tool_result"]["is_error"] = 0
        self.save()
        self.assertLess(self.path.stat().st_size, 110000)
        raw = journal.read_checkpoint(self.path)["metadata"]
        self.assertIs(type(raw["tool_activity"]["recent"][20]["tool_result"]["is_error"]), int)
        self.recent[:] = self.recent[1:9]
        self.save()
        self.assertEqual(journal.read_checkpoint(self.path)["metadata"], self.metadata)

    def test_carry_corruption_is_detected_and_old_reader_fails_closed(self):
        self.save()
        self.recent.insert(0, row(-1))
        self.save()
        raw = json.loads(self.path.read_bytes())
        checksum = raw.pop("checksum")
        self.assertNotEqual(checksum, journal._checksum(raw))
        raw["messages"]["receipt_tail"] = 9999
        raw["checksum"] = journal.RECEIPT_CHECKSUM + journal._checksum(raw)
        self.path.write_bytes(journal.encode(raw))
        with self.assertRaises(SessionConflictError):
            journal.read_checkpoint(self.path)
        self.assertFalse(self.manager.save_session_state("task", self.messages, self.metadata))

    def test_mid_size_receipt_journal_verifies_snapshot_after_writer_released(self):
        self.recent[:] = self.recent[:25]
        self.save()
        self.recent.insert(0, row(-1))
        self.save()
        self.manager.release_writer()
        snapshot = journal.snapshot_path(self.path)
        self.assertTrue(snapshot.is_file())
        snapshot.write_bytes(b"{}")
        self.assertFalse(self.manager.save_session_state("task", self.messages, self.metadata))

    def test_failed_head_never_publishes_receipts_or_loses_old_evidence(self):
        self.save()
        self.recent.insert(0, row(-1))
        self.save()
        before = self.path.read_bytes()
        self.recent.insert(0, row(-2))
        with patch("xuloom.core.storage.atomic_bytes", side_effect=OSError("disk full")):
            self.assertFalse(self.manager.save_session_state("task", self.messages, self.metadata))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(journal.read_checkpoint(self.path)["metadata"]["tool_activity"]["recent"], self.recent[1:])
        self.save()
        self.assertEqual(journal.read_checkpoint(self.path)["metadata"], self.metadata)


class SmallCheckpointTests(AdapterFixture):
    async def test_exhausted_budget_publishes_once_off_loop_and_retains_failure_reason(self):
        async with self.engine() as engine:
            engine.require_writer()
            caller = threading.get_ident()
            threads = []

            def no_disk(path, data):
                threads.append(threading.get_ident())
                raise OSError("disk full")

            with patch("xuloom.core.storage.atomic_bytes", no_disk):
                result = await engine._recover_max_tokens([], {
                    "max_tokens_recovery_attempts": 0, "session_output_budget": 0,
                }, 1, str, None)
            self.assertEqual(result.reason, "persistence_error")
            self.assertEqual(result.execution_reason, "budget_exhausted")
            self.assertFalse(result.persisted)
            self.assertEqual(len(threads), 1)
            self.assertNotIn(caller, threads)

    async def test_early_failure_settlement_is_awaited_and_counted(self):
        from xuloom.core.run_result import PersistenceError
        from xuloom.observability.metrics import last_run_metrics
        async with self.engine() as engine:
            engine.require_writer()
            with patch.object(engine, "_run_task", side_effect=PersistenceError("delivery failed")):
                result = await engine._run_loop("go")
            counters = last_run_metrics(engine)
            self.assertEqual(result.reason, "persistence_error")
            self.assertTrue(result.persisted)
            self.assertEqual(counters["task_failed"], 1)
            self.assertEqual(counters["task_persisted"], 1)
            self.assertEqual(counters["persistence_calls"], 1)
            self.assertEqual(counters["persistence_failures"], 0)

    async def test_native_continuation_awaits_durable_boundary_off_loop(self):
        from xuloom.core.continuation import save
        async with self.engine() as engine:
            engine.require_writer()
            caller = threading.get_ident()
            threads = []

            def write(path, data):
                threads.append(threading.get_ident())
                atomic_bytes(path, data)

            with patch("xuloom.core.storage.atomic_bytes", write):
                await save(engine)
            self.assertEqual(len(threads), 1)
            self.assertNotIn(caller, threads)

    async def test_queued_checkpoint_cannot_publish_another_session_under_the_old_id(self):
        async with self.engine() as engine:
            engine.require_writer()
            old_sid = engine.session_id
            path = Path(engine.session_manager._session_path(old_sid))
            async with engine.session_manager.checkpoint_lock:
                task = asyncio.create_task(engine._persist_checkpoint())
                await asyncio.sleep(0)
                engine.session_id = "other"
            try:
                with self.assertRaises(SessionConflictError):
                    await task
                self.assertFalse(path.exists())
            finally:
                engine.session_id = old_sid

    async def test_short_owned_checkpoints_run_off_loop_including_children(self):
        async with self.engine() as engine:
            engine.require_writer()
            caller = threading.get_ident()
            threads = []

            def write(path, data):
                threads.append(threading.get_ident())
                atomic_bytes(path, data)

            with patch("xuloom.core.storage.atomic_bytes", write):
                self.assertTrue(await engine._persist_checkpoint())
                engine.agent_depth = 1
                engine.agent_id = "child"
                engine.tool_context["delegation"] = {"owner_session_id": engine.session_id}
                self.assertTrue(await engine._persist_checkpoint())
            engine.agent_depth = 0
            self.assertEqual(len(threads), 2)
            self.assertNotIn(caller, threads)
            self.assertEqual(engine.session_manager.load_subagent_transcript("child")["revision"], 1)
            self.assertFalse(engine.session_manager.checkpoint_lock.locked())
            await asyncio.sleep(0)
