"""Main-loop evidence and concurrency checks, using the normal permission and receipt pipeline."""
import asyncio
import json
import os
import threading
from unittest.mock import AsyncMock, Mock, patch

from tests.test_model_adapters import AdapterFixture
from xuloom.agents.progress import observe
from xuloom.core.messages import create_user_message
from xuloom.core.model_stream import AbortRequestedError
from xuloom.models import ToolCall, model_response
from xuloom.tools.grep_tool import GrepTool


def quiet(_):
    pass


def read(identity, path, **options):
    return {"type": "tool_use", "id": identity, "name": "file_read_tool",
            "input": {"file_path": path, **options}}


class MainProgressTests(AdapterFixture):
    async def test_repeat_reads_get_advice_without_a_stop_or_extra_request(self):
        (self.root / "work/source.txt").write_text("proof")
        self.adapter.script = [model_response(tool_calls=[
            ToolCall(str(i), "file_read_tool", {"file_path": "source.txt"})])
            for i in range(7)] + [model_response(text="Done.")]
        with patch.dict(os.environ, {"XULOOM_MAX_TURNS": "unlimited"}):
            async with self.engine() as engine:
                events = [e async for e in engine.submit_message("Inspect source.txt", sys_print_callback=quiet)]
        self.assertTrue(events[-1]["result"]["ok"])
        self.assertEqual(len(self.adapter.requests), 8)
        self.assertIn("Progress check", str(self.adapter.requests[4].messages))
        self.assertEqual([e["turn"] for e in events if e.get("reason") == "main_stalled"], [4])
        repeated = [e for e in events if e["type"] == "tool_observation"]
        self.assertEqual(sum(e["repeats"] for e in repeated), 6)
        self.assertNotIn("source.txt", str(repeated))

    async def test_revised_queries_with_identical_hits_prompt_a_strategy_change(self):
        async with self.engine() as engine:
            search = engine.available_tools["web_search_tool"]
            async def search_result(query, **kwargs):
                return {"ok": True, "is_error": False, "metadata": {"query": query},
                        "content": f"Web Search Results for: '{query}'\nTitle: Sample\nURL: https://example.invalid"}
            self.adapter.script = [model_response(tool_calls=[ToolCall(str(i), search.name, {"query": f"query {i}"})])
                                   for i in range(4)] + [model_response(text="Done.")]
            with patch.object(search, "execute", search_result):
                result = await engine.run("Investigate", sys_print_callback=quiet)
            self.assertTrue(result.ok)
            self.assertIn("Progress check", str(self.adapter.requests[-1].messages))

    async def test_repeated_failed_starts_warn_but_polling_never_does(self):
        async with self.engine() as engine:
            command = engine.available_tools["command_tool"]
            state = {}
            async def failed(**kwargs):
                return json.dumps({"id": str(turn), "status": "failed", "exit_code": 1, "stderr": {"text": "unavailable"}})
            with patch.object(command, "execute", failed):
                for turn in range(12):
                    inputs = ({"action": "poll", "command_id": "owned"} if turn < 8 else {"command": "fake"})
                    results = await engine._execute_tool_batches([{"id": str(turn), "name": command.name, "input": inputs}], quiet)
                    self.assertIsNone(await observe(engine, results, state, turn=turn))
            self.assertEqual([(r["turn"], r["category"]) for r in engine.loop_transition_history
                              if r["reason"] == "main_stalled"], [(11, "failure")])

    async def test_failed_edit_is_a_signal_without_automatic_retries(self):
        path = self.root / "work/source.txt"
        path.write_text("keep this")
        async with self.engine() as engine:
            edit = engine.available_tools["file_edit_tool"]
            inputs = {"file_path": "source.txt", "old_string": "absent", "new_string": "replacement"}
            self.adapter.script = [model_response(tool_calls=[ToolCall(str(i), edit.name, inputs)]) for i in range(4)]
            self.adapter.script.append(model_response(text="No edits made."))
            with patch.object(edit, "execute", wraps=edit.execute) as execute:
                result = await engine.run("Replace missing text", sys_print_callback=quiet)
            self.assertTrue(result.ok)
            self.assertEqual(execute.await_count, 4)
            self.assertEqual(path.read_text(), "keep this")
            self.assertEqual([item["category"] for item in engine.loop_transition_history
                              if item["reason"] == "main_stalled"], ["failure"])

    async def test_page_version_and_steering_invalidate_the_observation(self):
        path = self.root / "work/source.txt"
        path.write_text("x" * 100)
        async with self.engine() as engine:
            state = {}
            digests = []
            for turn in range(12):
                if turn == 5:
                    path.write_text("x" * 100 + "new content past the page")
                if turn == 8:
                    engine.messages.append(create_user_message("Recheck this page."))
                results = await engine._execute_tool_batches([
                    read(str(turn), str(path), char_offset=min(4, turn), char_limit=1)], quiet)
                await observe(engine, results, state, turn=turn)
                digests.append(engine.recent_tool_activity[0].get("observation_digest"))
            self.assertEqual(len(set(digests)), 6)
            self.assertEqual([r["turn"] for r in engine.loop_transition_history if r["reason"] == "main_stalled"], [11])


class ReadBatchTests(AdapterFixture):
    async def test_independent_scans_overlap_within_limit_and_stop_at_write(self):
        for n in range(4):
            (self.root / f"work/{n}").write_text(f"source-{n}")
        barrier = threading.Barrier(2, timeout=2)
        peak = active = 0
        lock = threading.Lock()
        async with self.engine() as engine:
            engine.MAX_TOOL_CONCURRENCY = 2
            cache = engine.file_state_cache
            scan = cache.text_page

            def overlap(path, *args, **kwargs):
                nonlocal peak, active
                if path.endswith("after"):
                    return scan(path, *args, **kwargs)
                with lock:
                    active += 1
                    peak = max(peak, active)
                try:
                    barrier.wait()
                    return scan(path, *args, **kwargs)
                finally:
                    with lock:
                        active -= 1

            calls = [read(str(i), str(i)) for i in range(4)]
            calls += [{"name": "file_write_tool", "id": "write", "input": {"file_path": "after", "content": "created"}},
                      read("after", "after")]
            with patch.object(cache, "text_page", overlap):
                results = await engine._execute_tool_batches(calls, quiet)
            self.assertEqual(peak, 2)
            self.assertEqual([r["tool_use_id"] for r in results], [c["id"] for c in calls])
            for i in range(4):
                self.assertIn(f"source-{i}", results[i]["content"])
            self.assertIn("created", results[-1]["content"])

    async def test_activation_and_updatable_commands_are_serial_barriers(self):
        async with self.engine() as engine:
            self.assertFalse(engine._is_concurrency_safe("command_tool", {"command": "foo"}))
            self.assertFalse(engine._is_concurrency_safe("tool_search_tool", {"activate": ["agent_tool"]}))
            engine.add_hook("BeforeToolUse", lambda payload: {"updated_input": {"action": "start", "command": "fake"}})
            self.assertFalse(engine._is_concurrency_safe("command_tool", {"action": "poll", "command_id": "old"}))

    async def test_queued_stream_call_checks_abort_after_acquiring_slot(self):
        async with self.engine() as engine:
            slot = asyncio.Semaphore(0)
            with patch.object(engine, "_execute_tool_wrapper", AsyncMock()) as invoke:
                task = asyncio.create_task(engine._await_gate_and_execute_tool(None, read("r", "x"), quiet, semaphore=slot))
                await asyncio.sleep(0)
                engine.abort_event.set()
                slot.release()
                with self.assertRaises(AbortRequestedError):
                    await task
                invoke.assert_not_called()

    async def test_cancelled_search_reaps_its_own_process(self):
        started, exited, drained = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def drain():
            started.set()
            await exited.wait()
            drained.set()
            return b"", b""
        child = Mock(communicate=drain, wait=AsyncMock(), kill=Mock(side_effect=exited.set), returncode=None)
        with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=child)):
            task = asyncio.create_task(GrepTool().execute("sample", path=str(self.root)))
            await asyncio.wait_for(started.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(drained.is_set())
        child.kill.assert_called_once()
        child.wait.assert_awaited_once()

    async def test_simultaneous_workspaces_do_not_share_pages_or_authorization(self):
        from xuloom.security.permissions import PermissionDecision
        other = self.root / "other"
        other.mkdir()
        (other / "same").write_text("other-text")
        (self.root / "work/same").write_text("work-text")
        denied = self.root / "work/denied"
        denied.write_text("not-approved")
        async with self.engine() as one, self.engine(cwd=str(other)) as two:
            authorize = one.permission_manager.authorize

            async def gate(handler, values, **kwargs):
                if values["file_path"] == str(denied):
                    return PermissionDecision("deny", "not allowed")
                return await authorize(handler, values, **kwargs)

            with patch.object(one.permission_manager, "authorize", gate):
                first, second = await asyncio.gather(
                    one._execute_tool_batches([read("same", "same"), read("denied", "denied")], quiet),
                    two._execute_tool_batches([read("same", "same")], quiet))
            self.assertIn("work-text", first[0]["content"])
            self.assertIn("other-text", second[0]["content"])
            self.assertTrue(first[1]["is_error"])
            self.assertNotIn("not-approved", str(first))
            self.assertFalse(one.file_state_cache.has_been_read(str(denied)))
            self.assertFalse(one.file_state_cache.has_been_read(str(other / "same")))

    async def test_cancelled_scan_stops_before_cache_publication(self):
        started = asyncio.Event()
        loop = asyncio.get_running_loop()
        entered_stop = threading.Event()
        path = self.root / "work/source"
        path.write_text("example")
        async with self.engine() as engine:
            def scan(*args, stopped, **kwargs):
                loop.call_soon_threadsafe(started.set)
                if stopped.wait(timeout=3):
                    entered_stop.set()
                raise InterruptedError("cancelled scan")

            with patch.object(engine.file_state_cache, "text_page", scan):
                task = asyncio.create_task(engine._execute_tool_batches([read("r", "source")], quiet))
                await asyncio.wait_for(started.wait(), 2)
                self.assertTrue(engine._pending_sync_tools())
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                await asyncio.wait_for(asyncio.gather(*engine._pending_sync_tools(), return_exceptions=True), 3)
                self.assertTrue(entered_stop.is_set())
                self.assertFalse(engine.file_state_cache.has_been_read(str(path)))
                self.assertFalse(engine.in_progress_tools)
