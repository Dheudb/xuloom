"""Offline integration regressions found during the five-pass framework review."""
import asyncio
import json
import sys
import unittest
from unittest.mock import AsyncMock, patch

from tests.test_model_adapters import AdapterFixture
from xuloom.models import ToolCall, model_response
from xuloom.utils.command_sessions import CommandSessions
from xuloom.agents.tasks import SubagentTasks


class ExecutionCancellationTests(AdapterFixture):
    async def test_cancelled_run_and_event_consumer_stop_owned_commands(self):
        for streamed in (False, True):
            with self.subTest(streamed=streamed):
                self.adapter.script = [model_response(tool_calls=[ToolCall('long-command', 'command_tool', {
                    'argv': [sys.executable, '-c', 'import time; time.sleep(30)']})])]
                async with self.engine() as engine:
                    manager = engine.tool_context['command_sessions']
                    async def run():
                        if streamed:
                            async for _ in engine.submit_message('Run owned work.', sys_print_callback=lambda _: None):
                                pass
                        else:
                            await engine.run('Run owned work.', sys_print_callback=lambda _: None)
                    task = asyncio.create_task(run())
                    async def started():
                        while not manager.has_active():
                            if task.done():
                                await task
                                self.fail('Run ended before starting its command')
                            await asyncio.sleep(.01)
                    try:
                        await asyncio.wait_for(started(), 5)
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await asyncio.wait_for(task, 5)
                        self.assertFalse(manager.has_active(), 'Cancelled caller left an owned process alive')
                        self.assertEqual(engine.last_run_result['reason'], 'cancelled')
                    finally:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                        await manager.close()


class CommandRestoreTests(AdapterFixture):
    async def test_corrupt_command_receipt_does_not_block_valid_session_history(self):
        async with self.engine() as engine:
            engine.require_writer()
            self.assertTrue(engine.persist_session_state())
            sid = engine.session_id
            root = engine.tool_context['command_sessions'].root
            root.mkdir(parents=True, exist_ok=True)
            good = 'cmd-' + 'a' * 32
            receipt = {'id': good, 'owner': engine.agent_id, 'status': 'completed',
                       'started_at': 1, 'finished_at': 2, 'exit_code': 0}
            (root / (good + '.json')).write_text(json.dumps(receipt))
            (root / (good + '.stdout')).write_text('saved output')
            for suffix, bad in [('b', []), ('c', {**receipt, 'id': 'cmd-' + 'c' * 32, 'started_at': 'bad'})]:
                (root / ('cmd-' + suffix * 32 + '.json')).write_text(json.dumps(bad))
            self.assertTrue(engine.load_session(sid))
            restored = engine.tool_context['command_sessions']
            self.assertEqual(set(restored.records), {good})
            self.assertEqual(restored.read(good, engine.agent_id)['text'], 'saved output')
            self.assertTrue((root / ('cmd-' + 'b' * 32 + '.json')).exists())

    async def test_restored_receipt_cannot_reconstitute_process_or_monitor_handles(self):
        root = self.root / 'receipts'
        root.mkdir()
        identity = 'cmd-' + 'd' * 32
        (root / (identity + '.json')).write_text(json.dumps({
            'id': identity, 'owner': 'saved-owner', 'status': 'running', 'started_at': 1,
            'process': {'pid': 12345}, 'monitor': {'done': False}, 'input_lock': 'not-a-lock',
            'sandbox_launch': 'not-a-launch'}))
        manager = CommandSessions(root)
        manager.restore()
        self.assertEqual(manager.records[identity]['status'], 'interrupted')
        for field in ('process', 'monitor', 'input_lock', 'sandbox_launch'):
            self.assertNotIn(field, manager.records[identity])
        with patch('xuloom.utils.command_sessions.stop_tree', new_callable=AsyncMock) as stop:
            self.assertFalse(manager.has_active())
            await manager.cancel(identity, 'saved-owner')
            stop.assert_not_awaited()


class EarlyWorkerCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_batch_rejects_pending_receipt_before_launching_any_worker(self):
        workers, release = SubagentTasks(), asyncio.Event()
        async def worker():
            return {}
        async def save(receipt):
            await release.wait()
        workers.launch('old', worker(), save)
        cancelled = asyncio.create_task(workers.cancel('old'))
        workers.tasks['old'].cancel()
        try:
            while not workers._finalizers:
                await asyncio.sleep(0)
            with self.assertRaisesRegex(ValueError, 'receipt'):
                workers.launch_batch({'new': worker(), 'old': worker()})
            self.assertNotIn('new', workers.tasks)
        finally:
            release.set()
            await cancelled
            await workers.close()

    async def test_immediate_cancel_and_close_await_async_receipt_callback(self):
        for action in ('cancel', 'close'):
            with self.subTest(action=action):
                workers, notified, invoked = SubagentTasks(), [], []
                async def worker():
                    invoked.append(True)
                async def save(receipt):
                    await asyncio.sleep(0)
                    notified.append(receipt['agent_id'])
                workers.launch('queued', worker(), save)
                if action == 'cancel':
                    await workers.cancel('queued')
                else:
                    await workers.close()
                self.assertEqual(invoked, [])
                self.assertEqual(notified, ['queued'])
                self.assertFalse(workers.pending)

    async def test_immediate_cancel_cannot_hide_receipt_save_failure(self):
        workers = SubagentTasks()
        async def worker():
            self.fail('Worker must not start')
        async def save(receipt):
            raise OSError('receipt disk unavailable')
        workers.launch('queued', worker(), save)
        with self.assertRaisesRegex(OSError, 'receipt disk unavailable'):
            await workers.cancel('queued')


class ContextRecoveryTests(AdapterFixture):
    async def test_continuous_overflow_still_stops_after_recovery_stages(self):
        self.adapter.script = [ValueError('maximum context length exceeded') for _ in range(4)]
        async with self.engine() as engine:
            async def compact(*args, force=False, **kwargs):
                return force
            with patch.object(engine, '_apply_layered_compaction_if_needed', side_effect=compact):
                result = await engine.run('Inspect local data.', sys_print_callback=lambda _: None)
            self.assertFalse(result.ok)
            self.assertEqual(result.reason, 'api_error')
            self.assertEqual(len(self.adapter.requests), 4)

    async def test_independent_context_overflows_get_fresh_recovery_after_success(self):
        overflow = lambda: ValueError('maximum context length exceeded')
        self.adapter.script = [overflow(), overflow(), overflow(),
            model_response(tool_calls=[ToolCall('saved', 'file_write_tool', {'file_path': 'a.txt', 'content': 'once'})]),
            overflow(), model_response(text='done')]
        async with self.engine() as engine:
            async def compact(*args, force=False, **kwargs):
                return force
            with patch.object(engine, '_apply_layered_compaction_if_needed', side_effect=compact):
                result = await engine.run('Write a.txt.', sys_print_callback=lambda _: None)
            self.assertTrue(result.ok, result)
            self.assertEqual(len(self.adapter.requests), 6)
            self.assertEqual((self.root / 'work/a.txt').read_text(), 'once')


class PdfCursorContractTests(AdapterFixture):
    async def test_selected_pdf_pages_accept_their_own_returned_text_cursor(self):
        try:
            import pymupdf
        except ImportError:
            self.skipTest('needs the pdf extra')
        from xuloom.tools.file_read_tool import FileReadTool
        path = self.root / 'work/long.pdf'
        with pymupdf.open() as doc:
            doc.new_page().insert_text((30, 30), 'UNSELECTED_PAGE')
            doc.new_page(height=30000).insert_text((30, 30), '\n'.join(f'L{i}' for i in range(2100)), fontsize=8)
            doc.save(path)
        tool = FileReadTool()
        first = await tool.execute(str(path), pages='2', pdf_mode='text')
        self.assertIn('next offset=2001', first)
        second = await tool.execute(str(path), pages='2', offset=2001, pdf_mode='text')
        self.assertIsInstance(second, str)
        self.assertIn('2001: L1999', second)
        self.assertIn('End of PDF text', second)
        self.assertNotIn('UNSELECTED_PAGE', second)
