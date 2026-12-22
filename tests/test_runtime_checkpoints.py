"""Crash boundaries for user inputs, worker ownership and checkpoint publication."""
import asyncio
import json
import threading
from pathlib import Path
from unittest.mock import patch

from tests.test_model_adapters import AdapterFixture
from xuloom import ToolCall, model_response, tool
from xuloom.core.messages import create_user_message
from xuloom.core.run_result import PersistenceError
from xuloom.core.session import SessionManager
from xuloom.core.session_lock import SessionBusyError


def quiet(*args):
    pass


class RuntimeCheckpointTests(AdapterFixture):
    async def test_first_input_failure_stops_before_sampling(self):
        self.adapter.script = [model_response(text="should not run")]
        async with self.engine() as engine:
            with patch.object(engine, "persist_session_state", return_value=False):
                result = await engine.run("first", sys_print_callback=quiet)
            self.assertEqual(result.reason, "persistence_error")
            self.assertFalse(result.persisted)
            self.assertEqual(self.adapter.requests, [])

    async def test_second_input_visible_to_independent_reader_at_sampling(self):
        seen = []

        async def snapshot(request):
            with SessionManager(cwd=engine.session_cwd) as reader:
                seen.append(reader.load_session(engine.session_id))
            return model_response(text="two")

        self.adapter.script = [model_response(text="one"), snapshot]
        async with self.engine() as engine:
            self.assertTrue((await engine.run("first", sys_print_callback=quiet)).ok)
            self.assertTrue((await engine.run("second unique prompt", sys_print_callback=quiet)).ok)
        self.assertIn("second unique prompt", str(seen[0][-1]))

    async def test_followup_and_resume_fail_closed(self):
        self.adapter.script = [model_response(text="one")] * 3
        async with self.engine() as engine:
            await engine.run("first", sys_print_callback=quiet)
            with patch.object(engine, "persist_session_state", return_value=False):
                result = await engine.run("second", sys_print_callback=quiet)
                self.assertEqual(result.reason, "persistence_error")
                events = [event async for event in engine.submit_message("", resume=True, sys_print_callback=quiet)]
                self.assertEqual(events[-1]["result"]["reason"], "persistence_error")
            self.assertEqual(len(self.adapter.requests), 1)

    async def test_cancelled_worker_prevents_reuse_and_close_until_settled(self):
        started, release = threading.Event(), threading.Event()
        marker = self.root / "marker"

        @tool
        def slow_write():
            """Write a marker once released."""
            started.set()
            if release.wait(10):
                marker.write_text("done", encoding="utf-8")

        self.adapter.script = [model_response(tool_calls=[ToolCall("write", "slow_write", {})])]
        engine = self.engine(extra_tools=(slow_write,))
        task = asyncio.create_task(engine.run("write", sys_print_callback=quiet))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 5))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(engine.in_progress_tools["write"]["recovery_uncertain"])
            self.assertTrue(engine.has_active_turn())
            self.assertEqual((await engine.run("second", sys_print_callback=quiet)).reason, "session_busy")
            with patch.object(engine, "_sync_tool_close_timeout", 0.02, create=True):
                with self.assertRaisesRegex(RuntimeError, "synchronous tool"):
                    await engine.aclose()
            self.assertTrue(engine.session_manager.owns_writer(engine.session_id))
            with SessionManager(cwd=engine.session_cwd) as other:
                with self.assertRaises(SessionBusyError):
                    other.acquire_writer(engine.session_id)
            self.assertFalse(marker.exists())
        finally:
            release.set()
            await engine.aclose()
        self.assertTrue(marker.exists())
        with SessionManager(cwd=engine.session_cwd) as other:
            other.acquire_writer(engine.session_id)

    async def test_read_checkpoints_keep_both_barriers_and_yield(self):
        observed, notified, ticks = [], [], []

        @tool(read_only=True)
        async def lookup(index: int):
            """Return a number."""
            with SessionManager(cwd=engine.session_cwd) as reader:
                activity = reader.load_session_state(engine.session_id)["metadata"]["tool_activity"]
            observed.append(activity["in_progress"][str(index)]["phase"])
            asyncio.get_running_loop().call_soon(ticks.append, index)
            return str(index)

        def on_result(payload):
            with SessionManager(cwd=engine.session_cwd) as reader:
                activity = reader.load_session_state(engine.session_id)["metadata"]["tool_activity"]
            notified.append((payload["tool_use_id"] in {r["tool_use_id"] for r in activity["recent"]}, len(ticks)))

        async with self.engine(extra_tools=(lookup,)) as engine:
            engine.messages.append(create_user_message("look up"))
            engine.add_hook("AfterToolUse", on_result)
            calls = [{"id": str(i), "name": "lookup", "input": {"index": i}} for i in range(8)]
            with patch.object(engine, "persist_session_state", wraps=engine.persist_session_state) as save:
                results = await engine._execute_tool_batches(calls, quiet)
            self.assertEqual(observed, ["executing"] * 8)
            self.assertEqual([r["content"] for r in results], [str(i) for i in range(8)])
            self.assertEqual(notified, [(True, 8)] * 8)
            self.assertEqual(save.call_count, 2)

    async def test_read_batch_failure_does_not_publish_results(self):
        invoked, notified = [], []

        @tool(read_only=True)
        async def lookup(index: int):
            """Return the index."""
            invoked.append(index)
            return str(index)

        async with self.engine(extra_tools=(lookup,)) as engine:
            engine.messages.append(create_user_message("look up"))
            engine.add_hook("AfterToolUse", notified.append)
            calls = [{"id": str(i), "name": "lookup", "input": {"index": i}} for i in range(4)]
            for writes, expected in [([False], []), ([True, False], list(range(4)))]:
                with patch.object(engine, "persist_session_state", side_effect=writes):
                    with self.assertRaises(PersistenceError):
                        await engine._execute_tool_batches(calls, quiet)
                self.assertEqual(invoked, expected)
                self.assertFalse(notified)
                self.assertFalse(engine.in_progress_tools)
                self.assertFalse(engine.recent_tool_activity)
                self.assertFalse(engine.artifact_tracker.references)

    async def test_cancelled_receipt_waiter_does_not_cancel_its_sibling(self):
        @tool(read_only=True)
        async def lookup(index: int):
            """Cancel one waiter just before its receipt flush."""
            if index == 0:
                asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)
            return str(index)

        async with self.engine(extra_tools=(lookup,)) as engine:
            engine.messages.append(create_user_message("query"))
            calls = [{"id": str(i), "name": "lookup", "input": {"index": i}} for i in range(2)]
            first, second = await asyncio.gather(
                *(engine._execute_tool_wrapper(call, quiet) for call in calls), return_exceptions=True)
            self.assertIsInstance(first, asyncio.CancelledError)
            self.assertEqual(second["content"], "1")
            self.assertFalse(engine.in_progress_tools)
            self.assertEqual([r["tool_use_id"] for r in engine.recent_tool_activity], ["1"])

    async def test_stop_at_read_barrier_prevents_dispatch(self):
        invoked = []

        @tool(read_only=True)
        async def lookup():
            """Read after permission."""
            invoked.append(True)

        async with self.engine(extra_tools=(lookup,)) as engine:
            self.adapter.script = [model_response(tool_calls=[ToolCall("read", "lookup", {})])]
            save = engine.persist_session_state

            def stop_after_intent():
                ok = save()
                if "read" in engine.in_progress_tools:
                    engine.abort_event.set()
                return ok

            with patch.object(engine, "persist_session_state", side_effect=stop_after_intent):
                await engine.run("query", sys_print_callback=quiet)
            self.assertFalse(invoked)
            self.assertFalse(engine.in_progress_tools)

    async def test_ambiguous_publish_requires_an_exact_match(self):
        from xuloom.core.storage import atomic_bytes

        def write_then_error(path, content):
            atomic_bytes(path, content)
            raise OSError("error after replace")

        with SessionManager(session_dir=self.root / "sessions") as manager:
            self.assertTrue(manager.save_session_state("main", []))
            with patch("xuloom.core.storage.atomic_bytes", side_effect=OSError("disk full")):
                self.assertFalse(manager.save_session_state("main", []))
            with patch("xuloom.core.storage.atomic_bytes", side_effect=write_then_error):
                self.assertTrue(manager.save_session_state("main", []))
                self.assertTrue(manager.save_subagent_transcript("child", {"session_id": "main", "messages": []}))
            self.assertTrue(manager.save_session_state("main", []))
            self.assertEqual(json.loads(Path(manager.last_save_path).read_bytes())["revision"], 3)
            manager.check_subagent_current("child")

    async def test_save_does_not_depend_on_readback(self):
        with SessionManager(session_dir=self.root / "sessions") as manager:
            self.assertTrue(manager.save_session_state("case", []))
            version = manager._version
            reads = []

            def before_publish_only(path):
                reads.append(path)
                if len(reads) > 1:
                    raise OSError("read after publication")
                return version(path)

            messages = [{"role": "user", "content": "非 ASCII\n"}]
            with patch.object(manager, "_version", side_effect=before_publish_only):
                self.assertTrue(manager.save_session_state("case", messages), manager.last_save_error)
            self.assertTrue(manager.save_session_state("case", messages))
            path = Path(manager.last_save_path)
            self.assertEqual(json.loads(path.read_bytes())["revision"], 3)
            path.write_bytes(path.read_bytes() + b" ")
            self.assertFalse(manager.save_session_state("case", []))
            self.assertIn("changed", manager.last_save_error)
            self.assertEqual(manager.load_session("case"), messages)
