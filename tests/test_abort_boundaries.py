"""Stop cleanup owns the engine until all owned work has settled."""
import asyncio
from unittest.mock import patch

from tests.test_model_adapters import AdapterFixture
from xuloom.core.session_lock import SessionBusyError
from xuloom.models import model_response


class AbortBoundaryTests(AdapterFixture):
    async def test_stop_cleanup_blocks_collaboration_mode_switch(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def close_workers():
            entered.set()
            await release.wait()

        async with self.engine() as engine:
            before = engine.collaboration_mode
            run = engine.tool_context['collaboration_run']
            with patch.object(engine.tool_context['subagent_tasks'], 'close', side_effect=close_workers):
                stop = asyncio.create_task(engine.request_abort())
                try:
                    await asyncio.wait_for(entered.wait(), 3)
                    with self.assertRaises(ValueError):
                        engine.set_collaboration_mode('auto')
                    self.assertEqual(engine.collaboration_mode, before)
                    self.assertIs(engine.tool_context['collaboration_run'], run)
                finally:
                    release.set()
                    await stop
            engine.set_collaboration_mode('auto')
            self.assertEqual(engine.collaboration_mode, 'auto')

    async def test_stop_cleanup_blocks_new_turn(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def close_workers():
            entered.set()
            await release.wait()
        self.adapter.script = [model_response(text="must wait")]
        async with self.engine() as engine:
            with patch.object(engine.tool_context["subagent_tasks"], "close", side_effect=close_workers):
                stop = asyncio.create_task(engine.request_abort())
                try:
                    await asyncio.wait_for(entered.wait(), 3)
                    result = await engine.run("next task", sys_print_callback=lambda _: None)
                    self.assertEqual(result.reason, "session_busy")
                    self.assertEqual(self.adapter.requests, [])
                finally:
                    release.set()
                    await stop
            self.assertEqual((await engine.run("next task", sys_print_callback=lambda _: None)).text, "must wait")

    async def test_stop_cleanup_blocks_session_switch(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def close_workers():
            entered.set()
            await release.wait()
        async with self.engine() as engine:
            source = engine.session_id
            self.assertTrue(engine.session_manager.save_session_state("target", [], {}))
            with patch.object(engine.tool_context["subagent_tasks"], "close", side_effect=close_workers):
                stop = asyncio.create_task(engine.request_abort())
                try:
                    await asyncio.wait_for(entered.wait(), 3)
                    with self.assertRaises(SessionBusyError):
                        engine.load_session("target")
                    self.assertEqual(engine.session_id, source)
                finally:
                    release.set()
                    await stop
            self.assertTrue(engine.load_session("target"))

    async def test_cancelled_stop_waiter_does_not_cancel_shared_cleanup(self):
        entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def close_workers():
            entered.set()
            await release.wait()
            finished.set()
        async with self.engine() as engine:
            with patch.object(engine.tool_context["subagent_tasks"], "close", side_effect=close_workers) as close:
                first = asyncio.create_task(engine.request_abort())
                second = None
                try:
                    await asyncio.wait_for(entered.wait(), 3)
                    first.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await first
                    self.assertTrue(engine.has_active_turn(), "Stop cleanup lost its owner")
                    second = asyncio.create_task(engine.request_abort())
                    await asyncio.sleep(0)
                    self.assertEqual(close.await_count, 1)
                    release.set()
                    await second
                    self.assertTrue(finished.is_set())
                    self.assertFalse(engine.has_active_turn())
                finally:
                    release.set()
                    if second is not None:
                        await asyncio.gather(second, return_exceptions=True)
                    await engine.request_abort()

    async def test_tool_authorized_during_stop_cannot_write(self):
        from xuloom.models import ToolCall
        from xuloom.security.permissions import PermissionDecision
        approving, release_approval = asyncio.Event(), asyncio.Event()
        stopping, release_stop = asyncio.Event(), asyncio.Event()
        async def approve(*args, **kwargs):
            approving.set()
            await release_approval.wait()
            return PermissionDecision("allow", "Fixture approval")
        async def close_workers():
            stopping.set()
            await release_stop.wait()
        self.adapter.script = [model_response(tool_calls=[ToolCall("late-write", "file_write_tool", {
            "file_path": "must-not-write.txt", "content": "side effect after stop"})])]
        async with self.engine() as engine:
            with patch.object(engine.permission_manager, "authorize", side_effect=approve), patch.object(
                    engine.tool_context["subagent_tasks"], "close", side_effect=close_workers):
                run = asyncio.create_task(engine.run("write", sys_print_callback=lambda _: None))
                stop = None
                try:
                    await asyncio.wait_for(approving.wait(), 3)
                    stop = asyncio.create_task(engine.request_abort())
                    await asyncio.wait_for(stopping.wait(), 3)
                    release_approval.set()
                    await asyncio.wait_for(run, 3)
                    self.assertFalse((self.root / "work" / "must-not-write.txt").exists())
                finally:
                    release_approval.set()
                    release_stop.set()
                    if stop is not None:
                        await asyncio.gather(stop, return_exceptions=True)
                    if not run.done():
                        run.cancel()
                    await asyncio.gather(run, return_exceptions=True)

    async def test_failed_stop_keeps_owner_busy_until_cleanup_retry_succeeds(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        backend = SimpleNamespace(close=AsyncMock(side_effect=[OSError("backend stop failed"), None]))
        async with self.engine() as engine:
            self.assertTrue(engine.session_manager.save_session_state("target", [], {}))
            engine.tool_context["subagent_tasks"].backends["owned-backend"] = backend
            with self.assertRaisesRegex(OSError, "backend stop failed"):
                await engine.request_abort()
            self.assertIn("owned-backend", engine.tool_context["subagent_tasks"].backends)
            self.assertTrue(engine.has_active_turn(), "Unsettled cleanup lost ownership")
            with self.assertRaises(SessionBusyError):
                engine.load_session("target")
            self.assertEqual((await engine.run("new task", sys_print_callback=lambda _: None)).reason, "session_busy")
            await engine.request_abort()
            self.assertFalse(engine.has_active_turn())
            self.assertNotIn("owned-backend", engine.tool_context["subagent_tasks"].backends)
            self.assertTrue(engine.load_session("target"))

    async def test_desktop_stop_reports_cleanup_failure_and_can_retry(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from xuloom.desktop.bridge import DesktopBridge
        events = []
        entered, release = asyncio.Event(), asyncio.Event()
        async def fail_close():
            entered.set()
            await release.wait()
            raise OSError("backend stop failed")
        backend = SimpleNamespace(close=AsyncMock(side_effect=fail_close))
        async with self.engine() as engine:
            bridge = DesktopBridge(events.append, self.root)
            bridge.engine = engine
            engine.tool_context["subagent_tasks"].backends["owned-backend"] = backend
            stop = asyncio.create_task(bridge.dispatch("stop", {}))
            try:
                await asyncio.wait_for(entered.wait(), 3)
                self.assertTrue(bridge.busy(), "Desktop lost the cleanup owner")
                self.assertEqual(events[-1]["status"], "running")
            finally:
                release.set()
                result = await asyncio.gather(stop, return_exceptions=True)
                backend.close.side_effect = None
            self.assertIsInstance(result[0], OSError)
            self.assertTrue(bridge.busy())
            self.assertEqual(events[-1]["status"], "failed")
            with self.assertRaisesRegex(ValueError, "Wait for running"):
                bridge.require_idle()
            backend.close.side_effect = None
            await bridge.dispatch("stop", {})
            self.assertFalse(bridge.busy())
            self.assertEqual([e["status"] for e in events if e["type"] == "stop_state"],
                             ["running", "failed", "running", "completed"])

    async def test_cancelled_main_turn_is_a_successful_stop_not_failed_cleanup(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        entered = asyncio.Event()
        async def run_loop(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()
        async with self.engine() as engine:
            with patch.object(engine, "_run_loop", side_effect=run_loop):
                run = asyncio.create_task(engine.run("task", sys_print_callback=lambda _: None))
                await entered.wait()
                engine.active_stream = SimpleNamespace(close=AsyncMock(
                    side_effect=lambda: asyncio.get_running_loop().call_soon(run.cancel)))
                try:
                    self.assertTrue(await engine.request_abort())
                    self.assertFalse(engine.has_active_turn())
                    self.assertTrue(run.cancelled())
                finally:
                    run.cancel()
                    await asyncio.gather(run, return_exceptions=True)
                    engine.active_stream = None
                    await engine.request_abort()
