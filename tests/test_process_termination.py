"""Name-based host process cleanup must never launch from agent tools."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from xuloom.tools.bash_tool import BashTool
from xuloom.utils.command_sessions import CommandSessions
from xuloom.utils.shell_tasks import ShellTaskManager


class ProcessTerminationTests(unittest.IsolatedAsyncioTestCase):
    async def test_unscoped_kills_rejected_before_any_launch(self):
        variants = [
            {'command': 'taskkill /F /IM python.exe'},
            {'argv': ['taskkill.exe', '/F', '/IM', 'python.exe']},
            {'argv': ['cmd.exe', '/c', 'taskkill /F /IM python.exe']},
            {'command': 'powershell -Command "Get-Process python | Stop-Process -Force"'},
            {'command': 'Stop-Process -Name python -Force'},
            {'command': 'pkill -f python'},
            {'command': 'killall python'},
            {'command': 'taskkill /FI "PID gt 0" /F'},
        ]
        with tempfile.TemporaryDirectory() as folder:
            manager = CommandSessions(Path(folder) / 'commands')
            for inputs in variants:
                with self.subTest(inputs=inputs), patch('asyncio.create_subprocess_exec', AsyncMock(side_effect=AssertionError('must not launch'))), patch('asyncio.create_subprocess_shell', AsyncMock(side_effect=AssertionError('must not launch'))):
                    with self.assertRaisesRegex(PermissionError, 'command_id'):
                        await manager.start(**inputs, cwd=folder, owner='subagent-fixture')
            self.assertFalse(manager.records)

    async def test_legacy_foreground_and_background_cannot_bypass_guard(self):
        with tempfile.TemporaryDirectory() as folder:
            tasks = ShellTaskManager(str(Path(folder) / 'tasks'))
            tool = BashTool()
            tool.context = {'session_cwd': folder, 'agent_id': 'subagent-fixture', 'shell_task_manager': tasks}
            with patch('asyncio.create_subprocess_shell', AsyncMock(side_effect=AssertionError('must not launch'))):
                for background in [False, True]:
                    with self.assertRaisesRegex(PermissionError, 'command_id'):
                        await tool.execute(command='taskkill /F /IM python.exe', run_in_background=background)
                with self.assertRaisesRegex(PermissionError, 'command_id'):
                    await tasks.start_task('killall python', cwd=folder)
            self.assertFalse(tasks.tasks)

    def test_reading_command_names_and_specific_pid_are_not_batch_kills(self):
        from xuloom.utils.shell import reject_global_process_kill
        for command in ['rg -n "pkill|killall" docs', 'echo taskkill /IM python.exe', 'taskkill /PID 12345 /T /F', 'Stop-Process -Id 12345']:
            reject_global_process_kill(command=command)

    async def test_normal_commands_and_owned_cancel_still_work(self):
        import sys
        with tempfile.TemporaryDirectory() as folder:
            manager = CommandSessions(Path(folder) / 'commands')
            try:
                identity = await manager.start(argv=[sys.executable, '-c', 'import time; time.sleep(30)'], cwd=folder, owner='owner')
                with self.assertRaises(ValueError):
                    await manager.cancel(identity, 'another-agent')
                row = await manager.cancel(identity, 'owner')
                self.assertEqual(row['status'], 'cancelled')
            finally:
                await manager.close()


if __name__ == '__main__':
    unittest.main()
