"""Host termination regressions; real kill attempts run only in an isolated child."""
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests.test_model_adapters import AdapterFixture
from xuloom.models import ToolCall, model_response
from xuloom.tools.bash_tool import BashTool
from xuloom.utils.command_sessions import CommandSessions
from xuloom.utils.shell import reject_global_process_kill
from xuloom.utils.shell_tasks import ShellTaskManager


class HostProcessGuardTests(unittest.IsolatedAsyncioTestCase):
    def test_host_and_parent_pid_are_rejected_in_shells_and_argv(self):
        for pid in [os.getpid(), os.getppid()]:
            script = f'Stop-Process -Id {pid} -Force'
            encoded = base64.b64encode(script.encode('utf-16-le')).decode()
            for inputs in [
                {'command': script}, {'command': f'powershell -Command "{script}"'},
                {'argv': ['powershell.exe', '-NoProfile', '-Command', script]},
                {'argv': ['pwsh', '-EncodedCommand', encoded]},
                {'command': f'cmd /s /c "taskkill /F /PID {pid} /T"'},
                {'argv': ['taskkill.exe', '/PID', str(pid), '/F']},
                {'command': f'kill -TERM {pid}'},
                {'command': f'kill -9 987654321 {pid}'},
                {'command': f'Stop-Process -Id 987654321,{pid} -Force'},
            ]:
                with self.subTest(pid=pid, inputs=inputs), self.assertRaises(PermissionError):
                    reject_global_process_kill(**inputs)

    async def test_command_and_legacy_entries_do_not_launch_a_host_kill(self):
        with tempfile.TemporaryDirectory() as folder:
            command = f'powershell -Command "Stop-Process -Id {os.getpid()} -Force"'
            manager = CommandSessions(Path(folder)/'commands')
            tasks = ShellTaskManager(str(Path(folder)/'legacy'))
            tool = BashTool()
            tool.context = {'session_cwd': folder, 'agent_id': 'subagent-test', 'shell_task_manager': tasks}
            with patch('asyncio.create_subprocess_exec', AsyncMock(side_effect=AssertionError('must not launch'))), \
                    patch('asyncio.create_subprocess_shell', AsyncMock(side_effect=AssertionError('must not launch'))):
                with self.assertRaises(OSError):
                    await manager.start(command=command, cwd=folder, owner='subagent-test')
                for background in [False, True]:
                    with self.assertRaises(PermissionError):
                        await tool.execute(command=command, run_in_background=background)
                with self.assertRaises(PermissionError):
                    await tasks.start_task(command, cwd=folder)
            self.assertFalse(manager.records)
            self.assertFalse(tasks.tasks)

    def test_readonly_text_and_unrelated_explicit_pid_are_preserved(self):
        for command in [f'echo Stop-Process -Id {os.getpid()}',
                        f'rg "kill {os.getpid()}" .', 'Get-Process python',
                        'taskkill /PID 987654321 /F', 'kill -TERM 987654321']:
            reject_global_process_kill(command=command)

    def test_dynamic_targets_stdin_and_groups_are_checked(self):
        from xuloom.utils import process_guard
        for command in ['Stop-Process -Id $target -Force', 'kill -- -1', 'kill 0',
                        'powershell -Command "$target=123; Stop-Process -Id $target"']:
            with self.subTest(command=command), self.assertRaises(PermissionError):
                reject_global_process_kill(command=command)
        for argv in [['powershell', '-Command', '-'], ['pwsh', '-File', '-']]:
            with self.subTest(argv=argv), self.assertRaises(PermissionError):
                reject_global_process_kill(argv=argv, stdin=f'Stop-Process -Id {os.getpid()} -Force')
        with patch.object(process_guard, 'protected_process_ids', return_value={123, 234}), \
                patch.object(process_guard, '_protected_groups', return_value={91}):
            for command in ['kill -9 -- -91', 'kill -TERM 234']:
                with self.assertRaises(PermissionError):
                    reject_global_process_kill(command=command)

    def test_ancestry_lookup_failure_denies_only_termination(self):
        with patch('xuloom.utils.process_guard.protected_process_ids', side_effect=OSError('snapshot unavailable')):
            with self.assertRaisesRegex(PermissionError, 'Unable to verify'):
                reject_global_process_kill(command='taskkill /PID 987654321 /F')
            reject_global_process_kill(command='echo working')

    def test_live_windows_ancestry_and_linux_macos_branches(self):
        from xuloom.utils import process_guard
        actual = process_guard.protected_process_ids()
        self.assertTrue({os.getpid(), os.getppid()} <= actual)
        fake_os = SimpleNamespace(name='posix', getpid=lambda: 100, getppid=lambda: 50)
        with patch.object(process_guard, 'os', fake_os), patch.object(process_guard, 'Path') as path:
            path.return_value.exists.return_value = True
            path.return_value.read_text.side_effect = ['100 (name with ) spaces) S 50 rest', '50 (parent) S 1 rest']
            self.assertEqual(process_guard.protected_process_ids(), {100, 50, 1})
        with patch.object(process_guard, 'os', fake_os), patch.object(process_guard, 'Path') as path, \
                patch.object(process_guard.subprocess, 'run', return_value=SimpleNamespace(stdout='100 50\n50 1\n1 0\n')) as run:
            path.return_value.exists.return_value = False
            self.assertEqual(process_guard.protected_process_ids(), {100, 50, 1})
            self.assertEqual(run.call_args.args[0], ['ps', '-axo', 'pid=,ppid='])

    def test_real_isolated_worker_survives_and_can_still_run_commands(self):
        # If the guard regresses, only this disposable child can be terminated.
        program = '''
import asyncio,os,tempfile,sys
sys.path.insert(0,sys.argv[1])
from pathlib import Path
from xuloom.utils.command_sessions import CommandSessions,CommandStartError
async def main():
 with tempfile.TemporaryDirectory() as folder:
  manager=CommandSessions(Path(folder)/'commands')
  command=('powershell -Command "Stop-Process -Id %d -Force"' if os.name=='nt' else 'kill -9 %d') % os.getpid()
  try:
   await manager.start(command=command,cwd=folder,owner='subagent-fixture')
  except CommandStartError as error:
   assert error.code=='protected_process_target'
  else:raise AssertionError('Host termination was not blocked')
  assert not manager.records
  identity=await manager.start(argv=[sys.executable,'-c',"print('OWNED_OK')"],cwd=folder,owner='subagent-fixture')
  state=await manager.poll(identity,'subagent-fixture',None)
  assert state['status']=='completed'
  assert 'OWNED_OK' in manager.read(identity,'subagent-fixture')['text']
  await manager.close()
  print('ISOLATED_WORKER_SURVIVED')
asyncio.run(main())
'''
        env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[1])}
        source = str(Path(__import__('xuloom').__file__).resolve().parent.parent)
        result = subprocess.run([sys.executable, '-X', 'utf8', '-c', program, source], capture_output=True,
                                text=True, encoding='utf8', env=env, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr[-1800:])
        self.assertIn('ISOLATED_WORKER_SURVIVED', result.stdout)


class HostProcessEngineTests(AdapterFixture):
    async def test_denial_is_a_receipt_and_parent_can_continue(self):
        self.adapter.script = [model_response(tool_calls=[ToolCall('kill-host', 'command_tool', {
            'command': f'powershell -Command "Stop-Process -Id {os.getpid()} -Force"'})]),
            model_response(tool_calls=[ToolCall('save-once', 'file_write_tool', {'file_path': 'saved.txt', 'content': 'kept'})]),
            model_response(text='Host survived and saved the result.')]
        async with self.engine() as engine:
            # Never allow a defective guard to kill the test runner.
            with patch('asyncio.create_subprocess_shell', AsyncMock(side_effect=AssertionError('must not launch'))):
                result = await engine.run('Inspect an unsafe process target.', sys_print_callback=lambda _: None)
        self.assertTrue(result.ok)
        blocks = [b for m in self.adapter.requests[1].messages for b in m.get('content', [])
                  if isinstance(b, dict) and b.get('type') == 'tool_result']
        self.assertTrue(blocks[-1]['is_error'])
        receipt = json.loads(blocks[-1]['content'])
        self.assertFalse(receipt['executed'])
        self.assertEqual(receipt['error']['code'], 'protected_process_target')
        self.assertEqual((self.root/'work/saved.txt').read_text(), 'kept')

    async def test_real_delegated_child_cannot_terminate_shared_host(self):
        self.adapter.script = [model_response(tool_calls=[ToolCall('delegate', 'agent_tool', {
            'prompt': 'Inspect the local worker fixture and save its outcome.', 'request_id': 'host-guard-child',
            'run_in_background': False})]),
            model_response(tool_calls=[ToolCall('child-kill', 'command_tool', {
                'command': f'powershell -Command "Stop-Process -Id {os.getpid()} -Force"'})]),
            model_response(tool_calls=[ToolCall('child-save', 'file_write_tool', {'file_path': 'child.txt', 'content': 'survived'})]),
            model_response(text='Protected target rejected, local result saved.'),
            model_response(text='Child finished; host still running.')]
        async with self.engine(collaboration_mode='auto') as engine:
            engine.activate_tools(['agent_tool'])
            with patch('asyncio.create_subprocess_shell', AsyncMock(side_effect=AssertionError('must not launch'))):
                result = await engine.run('Run the local child fixture.', sys_print_callback=lambda _: None)
            self.assertTrue(result.ok, result.to_dict())
            self.assertEqual(len(engine.subagent_registry), 1)
            self.assertEqual(engine.subagent_registry[0]['status'], 'completed')
        self.assertEqual((self.root/'work/child.txt').read_text(), 'survived')
        blocked = [b for request in self.adapter.requests for m in request.messages for b in m.get('content', [])
                   if isinstance(b, dict) and b.get('type') == 'tool_result' and b.get('tool_use_id') == 'child-kill']
        self.assertTrue(blocked)
        self.assertTrue(blocked[0]['is_error'])
        self.assertEqual(json.loads(blocked[0]['content'])['error']['code'], 'protected_process_target')


if __name__ == '__main__':
    unittest.main()
