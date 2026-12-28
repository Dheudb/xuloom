"""The plugin operation slot must be claimed after asynchronous preparation."""
import asyncio
import unittest
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from xuloom.desktop.bridge import DesktopBridge, _PluginRpcContext
from xuloom.media.plugin import _control_rpc


class PluginOperationOwnershipTests(unittest.IsolatedAsyncioTestCase):
    async def test_malformed_controls_are_rejected_before_opening_files(self):
        from xuloom.maintenance.plugin import handler

        context = SimpleNamespace(require_idle=lambda: None, session_id="session")
        for action, field in (("backup", "output"), ("inspect", "archive"), ("diagnose", "output")):
            for params in ({}, {field: []}, {field: ""}):
                with self.subTest(action=action, params=params), self.assertRaises(ValueError):
                    await handler(action)(params, context)
        for params in ({"action": []}, {"action": "cancel"}, {"action": "status", "jobId": {}}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                await _control_rpc(params, context)

    async def test_two_prepared_controls_cannot_replace_the_current_operation(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        bridge = DesktopBridge(lambda _: None, folder.name)
        bridge.resume_id = 'session'
        bridge.turn_task = None
        bridge.attachment_upload = None
        bridge.engine = SimpleNamespace(session_id='session', tool_context={
            'subagent_tasks': SimpleNamespace(tasks={}),
            'command_sessions': SimpleNamespace(records={})}, has_active_turn=lambda: False)
        ready, release = asyncio.Event(), asyncio.Event()
        entered, workers = [], []

        async def engine(write=False):
            entered.append(write)
            if len(entered) == 2:
                ready.set()
            await release.wait()
            return bridge.engine

        async def control(*args):
            workers.append(asyncio.current_task())
            await asyncio.Event().wait()

        bridge.ensure_engine = engine
        with patch('xuloom.media.jobs.load', return_value={}), patch('xuloom.media.plugin._control', control):
            requests = [asyncio.create_task(_control_rpc({'action': 'status', 'jobId': str(i)},
                                                        _PluginRpcContext(bridge))) for i in range(2)]
            try:
                await asyncio.wait_for(ready.wait(), 2)
                release.set()
                results = await asyncio.gather(*requests, return_exceptions=True)
                await asyncio.sleep(0)
                self.assertEqual(sum(isinstance(item, ValueError) for item in results), 1)
                self.assertEqual(len(workers), 1)
                self.assertIs(bridge.turn_task, workers[0])
                self.assertTrue(bridge.busy())
            finally:
                for task in [*requests, *workers]:
                    task.cancel()
                await asyncio.gather(*requests, *workers, return_exceptions=True)
