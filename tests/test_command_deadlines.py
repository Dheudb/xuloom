"""Commands run until exit/cancellation unless a deadline was explicitly requested."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from xuloom.tools.command_tool import CommandInput, CommandTool
from xuloom.tools.bash_tool import BashTool, BashToolInput
from xuloom.utils.command_sessions import CommandSessions


class CommandDeadlineTests(unittest.IsolatedAsyncioTestCase):
    def test_schema_has_no_default_deadline_or_ten_minute_ceiling(self):
        self.assertIsNone(CommandInput().timeout_ms)
        self.assertEqual(CommandInput(timeout_ms=7200000).timeout_ms, 7200000)
        self.assertIsNone(CommandInput(timeout_ms=None).timeout_ms)
        self.assertEqual(BashToolInput(command='fixture', timeout=7200000).timeout, 7200000)
        for invalid in [0, -1, True, 1.5]:
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    CommandInput(timeout_ms=invalid)

    async def test_default_process_survives_poll_and_cancels_only_by_owner(self):
        with tempfile.TemporaryDirectory() as folder:
            manager = CommandSessions(Path(folder)/'logs')
            tool = CommandTool()
            tool.context = {'command_sessions': manager, 'agent_id': 'child', 'session_cwd': folder}
            observed = []
            original = asyncio.wait_for

            async def wait(awaitable, timeout):
                if getattr(getattr(awaitable, 'cr_code', None), 'co_name', '') == 'wait_exit':
                    observed.append(timeout)
                return await original(awaitable, timeout)

            try:
                with patch('xuloom.utils.command_sessions.asyncio.wait_for', side_effect=wait):
                    row = json.loads(await tool(argv=[sys.executable, '-c', 'import sys; sys.stdin.read()'], keep_stdin_open=True, wait_ms=10))
                    self.assertEqual(row['status'], 'running')
                    self.assertEqual(observed, [None])
                    self.assertEqual((await manager.poll(row['id'], 'child', 10))['status'], 'running')
                    with self.assertRaises(ValueError):
                        await manager.cancel(row['id'], 'another-child')
                    self.assertEqual((await manager.cancel(row['id'], 'child'))['status'], 'cancelled')
                    capabilities = json.loads(await tool(action='capabilities'))
                    self.assertIsNone(capabilities['max_timeout_ms'])
            finally:
                await manager.close()

    async def test_bash_default_is_unlimited_and_explicit_deadline_is_not_clamped(self):
        tool = BashTool()
        with tempfile.TemporaryDirectory() as folder:
            tool.context = {'session_cwd': folder}
            for timeout, expected in [(None, None), (7200000, 7200)]:
                process = SimpleNamespace(communicate=AsyncMock(return_value=(b'OK', b'')), returncode=0)
                observed = []
                original = asyncio.wait_for

                async def wait(awaitable, timeout):
                    observed.append(timeout)
                    return await original(awaitable, timeout)

                with patch('xuloom.tools.bash_tool.asyncio.create_subprocess_shell', AsyncMock(return_value=process)), patch('xuloom.tools.bash_tool.asyncio.wait_for', side_effect=wait):
                    result = await tool.execute(command='echo OK', timeout=timeout)
                self.assertEqual(observed, [expected])
                self.assertFalse(result.get('is_error'))
                self.assertIsNone(tool.validate_input(command='echo OK', timeout=7200000))

    async def test_explicit_deadline_still_terminates_the_owned_process(self):
        with tempfile.TemporaryDirectory() as folder:
            manager = CommandSessions(Path(folder)/'logs')
            try:
                identity = await manager.start(argv=[sys.executable, '-c', 'import time; time.sleep(30)'], cwd=folder, owner='owner', timeout_ms=40)
                row = await manager.poll(identity, 'owner', 5000)
                self.assertEqual(row['status'], 'timed_out')
                self.assertIsNotNone(row['exit_code'])
            finally:
                await manager.close()

    def test_windows_unlimited_wait_still_observes_exit_and_cancellation_handles(self):
        from xuloom.security.windows_sandbox import wait_for_owned_process
        kernel = Mock()
        kernel.WaitForMultipleObjects.return_value = 1
        self.assertEqual(wait_for_owned_process(kernel, 'handles', None), 1)
        kernel.WaitForMultipleObjects.assert_called_once_with(3, 'handles', False, 0xffffffff)

    def test_windows_long_explicit_deadline_is_chunked_without_dword_overflow(self):
        from xuloom.security.windows_sandbox import wait_for_owned_process
        kernel = Mock()
        kernel.WaitForMultipleObjects.side_effect = [258, 0]
        with patch('xuloom.security.windows_sandbox.time.monotonic', side_effect=[0, 0, 4294967.294]):
            self.assertEqual(wait_for_owned_process(kernel, 'handles', 4294968294), 0)
        self.assertEqual(kernel.WaitForMultipleObjects.call_count, 2)
        self.assertEqual(kernel.WaitForMultipleObjects.call_args_list[0].args[-1], 0xfffffffe)


if __name__ == '__main__':
    unittest.main()
