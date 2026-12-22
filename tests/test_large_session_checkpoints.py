"""Large session checkpoints must yield during I/O without weakening publication order."""
import asyncio
import json
import threading
from pathlib import Path
from unittest.mock import patch

from tests.test_model_adapters import AdapterFixture
from xuloom import model_response
from xuloom.core.session import SessionManager
from xuloom.core.storage import atomic_bytes


class LargeSessionTests(AdapterFixture):
    def seed(self, engine):
        engine.messages.extend({"role": "user", "content": "a" * 3000} for _ in range(150))
        engine.messages.append({"role": "user", "_is_meta": True, "_origin": "system",
                                "content": "[CompactionBoundary: test]"})
        engine._update_compact_boundary()
        self.assertTrue(engine.persist_session_state())

    async def test_model_waits_for_worker_and_checkpoint_is_detached(self):
        async with self.engine() as engine:
            self.seed(engine)
            loop_thread = threading.get_ident()
            workers = []
            self.adapter.script = [model_response(text="done")]

            def publish(path, content):
                if str(path) == engine.session_manager.last_save_path:
                    workers.append(threading.get_ident())
                return atomic_bytes(path, content)

            with patch("xuloom.core.storage.atomic_bytes", publish):
                result = await engine.run("hello", sys_print_callback=lambda *_: None)
            self.assertTrue(result.ok)
            self.assertGreaterEqual(len(workers), 3)
            self.assertNotIn(loop_thread, workers)

    async def test_cancellation_waits_for_publish_and_keeps_writer(self):
        started, release = threading.Event(), threading.Event()
        async with self.engine() as engine:
            self.seed(engine)
            path = Path(engine.session_manager.last_save_path)

            def publish(target, content):
                if Path(target) == path and not started.is_set():
                    started.set()
                    if not release.wait(5):
                        raise TimeoutError("event loop did not advance")
                return atomic_bytes(target, content)

            with patch("xuloom.core.storage.atomic_bytes", publish):
                task = asyncio.create_task(engine.run("hold", sys_print_callback=lambda *_: None))
                try:
                    self.assertTrue(await asyncio.to_thread(started.wait, 3))
                    task.cancel()
                    await asyncio.sleep(.02)
                    self.assertFalse(task.done())
                    self.assertTrue(engine.session_manager.owns_writer(engine.session_id))
                    self.assertEqual(self.adapter.requests, [])
                finally:
                    release.set()
                    await asyncio.gather(task, return_exceptions=True)
                self.assertTrue(task.cancelled())
                state = json.loads(path.read_bytes())
                self.assertIn("hold", str(state["messages"][-1]))
                self.assertEqual(state["metadata"]["last_run_result"]["reason"], "cancelled")

    async def test_snapshot_ordering_sync_interop_and_disk_conflict(self):
        async with self.engine() as engine:
            self.seed(engine)
            path = Path(engine.session_manager.last_save_path)
            initial = json.loads(path.read_bytes())["revision"]
            started, release = threading.Event(), threading.Event()
            snapshots = []

            def publish(target, content):
                if Path(target) == path:
                    snapshots.append(json.loads(content))
                    started.set()
                    release.wait(3)
                return atomic_bytes(target, content)

            with patch("xuloom.core.storage.atomic_bytes", publish):
                first = asyncio.create_task(engine._persist_checkpoint())
                try:
                    self.assertTrue(await asyncio.to_thread(started.wait, 2))
                    engine.messages[0]["content"] = "new"
                    engine.session_token_usage["input_tokens"] = 27
                finally:
                    release.set()
                self.assertTrue(engine.persist_session_state())
                self.assertTrue(await first)
            self.assertEqual([s["revision"] for s in snapshots], [initial + 1, initial + 2])
            self.assertNotEqual(snapshots[0]["messages"][0]["content"], "new")
            self.assertNotEqual(snapshots[0]["metadata"]["session_token_usage"]["input_tokens"], 27)
            with SessionManager(cwd=engine.session_cwd) as reader:
                self.assertEqual(reader.load_session(engine.session_id)[0]["content"], "new")
            original = path.read_bytes()
            try:
                path.write_bytes(original + b" ")
                self.assertFalse(await engine._persist_checkpoint())
                self.assertEqual(path.read_bytes(), original + b" ")
            finally:
                path.write_bytes(original)

    async def test_concurrent_checkpoints_serialize_and_cancelled_waiter_never_publishes(self):
        async with self.engine() as engine:
            self.seed(engine)
            path = Path(engine.session_manager.last_save_path)
            revision = json.loads(path.read_bytes())["revision"]
            started, release = threading.Event(), threading.Event()

            def publish(target, content):
                if Path(target) == path:
                    started.set()
                    release.wait(4)
                return atomic_bytes(target, content)

            with patch("xuloom.core.storage.atomic_bytes", publish):
                first = asyncio.create_task(engine._persist_checkpoint())
                try:
                    self.assertTrue(await asyncio.to_thread(started.wait, 2))
                    cancelled = asyncio.create_task(engine._persist_checkpoint())
                    await asyncio.sleep(0)
                    cancelled.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await cancelled
                    engine.messages[0]["content"] = "latest"
                    second = asyncio.create_task(engine._persist_checkpoint())
                    await asyncio.sleep(0)
                    self.assertFalse(second.done())
                finally:
                    release.set()
                self.assertEqual(await asyncio.gather(first, second), [True, True])
            saved = json.loads(path.read_bytes())
            self.assertEqual(saved["revision"], revision + 2)
            self.assertEqual(saved["messages"][0]["content"], "latest")

    async def test_worker_failure_stops_before_request_and_does_not_advance_revision(self):
        async with self.engine() as engine:
            self.seed(engine)
            path = Path(engine.session_manager.last_save_path)
            old = path.read_bytes()
            with patch("xuloom.core.storage.atomic_bytes", side_effect=OSError("fixture disk full")):
                result = await engine.run("hold", sys_print_callback=lambda *_: None)
            self.assertEqual(result.reason, "persistence_error")
            self.assertFalse(result.persisted)
            self.assertEqual(self.adapter.requests, [])
            self.assertEqual(old, path.read_bytes())
            self.assertTrue(await engine._persist_checkpoint())
            self.assertEqual(json.loads(path.read_bytes())["revision"], json.loads(old)["revision"] + 1)

    async def test_input_during_final_publish_is_consumed_before_return(self):
        async with self.engine() as engine:
            self.seed(engine)
            self.adapter.script = [model_response(text="first"), model_response(text="second")]
            loop = asyncio.get_running_loop()
            accepted = []

            def publish(path, content):
                state = json.loads(content)
                final = state.get("metadata", {}).get("last_run_result") or {}
                if final.get("text") == "first" and not accepted:
                    accepted.append(True)
                    loop.call_soon_threadsafe(engine.queue_input, "steer before completion")
                return atomic_bytes(path, content)

            with patch("xuloom.core.storage.atomic_bytes", publish):
                result = await engine.run("initial", sys_print_callback=lambda *_: None)
            self.assertEqual(result.text, "second")
            self.assertFalse(engine.user_inbox)
            self.assertIn("steer before completion", str(self.adapter.requests[-1].messages))

    async def test_large_batch_receipts_precede_notification_and_remain_recoverable(self):
        from xuloom import ToolCall, tool

        @tool(read_only=True)
        async def lookup(i: int):
            """An independent read."""
            return str(i)

        self.adapter.script = [model_response(tool_calls=[
            ToolCall(f"t{i}", "lookup", {"i": i}) for i in range(30)]), model_response(text="done")]
        async with self.engine(extra_tools=(lookup,)) as engine:
            self.seed(engine)
            manager = engine.session_manager
            with patch.object(manager, "_version", wraps=manager._version) as reads:
                result = await engine.run("look up", sys_print_callback=lambda *_: None)
            self.assertTrue(result.ok)
            self.assertLess(reads.call_count, 25)
            with SessionManager(cwd=engine.session_cwd) as reader:
                activity = reader.load_session_state(engine.session_id)["metadata"]["tool_activity"]
            self.assertEqual({r["tool_use_id"] for r in activity["recent"]}, {f"t{i}" for i in range(30)})
            self.assertFalse(activity["in_progress"])

    async def test_fallback_estimator_is_exact_for_mixed_scripts(self):
        async with self.engine() as engine:
            estimator = engine.compactor
            estimator.local_tokenizer = estimator.token_encoder = None
            for text in ("", "abcd", "a\n\t", "中文", "x😀y字" * 2000, "éé é", "a" * 200001):
                ascii_count = sum(ord(char) < 128 for char in text)
                other_bytes = sum(len(char.encode("utf-8")) for char in text if ord(char) >= 128)
                self.assertEqual(estimator._estimate_text_tokens(text), (ascii_count + 3) // 4 + other_bytes)
