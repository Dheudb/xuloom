"""Production command/file boundaries, using only disposable local fixtures."""
import asyncio
import codecs
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from xuloom.context.file_state_cache import FileStateCache
from xuloom.features.incremental_write_queue import IncrementalWriteQueue
from xuloom.tools.file_edit_tool import FileEditTool
from xuloom.tools.file_read_tool import FileReadTool
from xuloom.tools.file_write_tool import FileWriteTool
from xuloom.utils.command_sessions import CommandSessions
from xuloom.utils.shell import reject_global_process_kill, shell_argv


class FileConsistencyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.context = {'session_cwd': str(self.root), 'file_state_cache': FileStateCache(),
                        'incremental_write_queue': IncrementalWriteQueue(self.root/'locks')}
        self.read, self.write, self.edit = FileReadTool(), FileWriteTool(), FileEditTool()
        for tool in (self.read, self.write, self.edit):
            tool.context = self.context

    async def asyncTearDown(self):
        self.temp.cleanup()

    async def test_character_page_records_version_and_allows_edit(self):
        path = self.root/'long.txt'
        path.write_text('prefix'+'x'*140000, encoding='utf8')
        result = await self.read(file_path=str(path), char_offset=0, char_limit=6)
        self.assertTrue(result['ok'])
        result = await self.edit(file_path=str(path), old_string='prefix', new_string='changed')
        self.assertTrue(result['ok'], result)

    async def test_character_page_does_not_authorize_stale_overwrite(self):
        path = self.root/'long.txt'
        path.write_text('original', encoding='utf8')
        await self.read(file_path=str(path), char_offset=0, char_limit=4)
        path.write_text('external edit', encoding='utf8')
        result = await self.write(file_path=str(path), content='agent overwrite')
        self.assertFalse(result['ok'])
        self.assertIn('changed', result['content'].lower())
        self.assertEqual(path.read_text(), 'external edit')

    @unittest.skipUnless(os.name == 'nt', 'Windows case-insensitive paths')
    async def test_case_alias_reuses_read_receipt_and_still_checks_version(self):
        path = self.root/'CaseName.txt'
        path.write_text('observed', encoding='utf8')
        await self.read(file_path=str(path))
        result = await self.write(file_path=str(self.root/'casename.txt'), content='next')
        self.assertTrue(result['ok'], result)
        self.assertEqual(len(self.context['file_state_cache'].entries), 1)

    async def test_revision_preparation_cannot_adopt_an_unobserved_external_edit(self):
        from xuloom.features import file_revisions
        original = file_revisions.prepare_revision
        for operation in ('write', 'edit'):
            path = self.root/f'{operation}.txt'
            path.write_text('observed original', encoding='utf8')
            await self.read(file_path=str(path))
            def race(context, target, content):
                Path(target).write_text('external user edit', encoding='utf8')
                return original(context, target, content)
            with patch.object(file_revisions, 'prepare_revision', side_effect=race):
                result = await (self.write(file_path=str(path), content='replacement') if operation == 'write'
                                else self.edit(file_path=str(path), old_string='original', new_string='replacement'))
            self.assertFalse(result['ok'], result)
            self.assertEqual(path.read_text(), 'external user edit')

    async def test_prepublication_check_retains_external_write(self):
        from xuloom.core import storage
        path = self.root/'late.txt'
        path.write_text('observed', encoding='utf8')
        await self.read(file_path=str(path))
        fsync = storage.os.fsync
        def race(fd):
            fsync(fd)
            path.write_text('external late edit', encoding='utf8')
        with patch.object(storage.os, 'fsync', side_effect=race):
            result = await self.write(file_path=str(path), content='replacement')
        self.assertFalse(result['ok'], result)
        self.assertEqual(path.read_text(), 'external late edit')

    async def test_undo_rechecks_after_copying_original_bytes(self):
        from xuloom.core import storage
        from xuloom.features.file_revisions import restore_revision
        path = self.root/'undo.txt'
        path.write_text('original', encoding='utf8')
        self.context['session_id'] = 'fixture'
        with patch.dict(os.environ, {'XULOOM_DATA_DIR': str(self.root/'data')}):
            await self.read(file_path=str(path))
            result = await self.write(file_path=str(path), content='agent change')
            self.assertTrue(result['ok'], result)
            fsync = storage.os.fsync
            def race(fd):
                fsync(fd)
                path.write_text('external late edit', encoding='utf8')
            with patch.object(storage.os, 'fsync', side_effect=race), self.assertRaisesRegex(ValueError, 'changed'):
                await restore_revision(self.context, result['metadata']['revision_id'])
            self.assertEqual(path.read_text(), 'external late edit')

    async def test_edit_preserves_bom_and_untouched_mixed_line_endings(self):
        path = self.root/'mixed.txt'
        path.write_bytes(codecs.BOM_UTF8+b'first\r\nsecond\nthird\r\n')
        await self.read(file_path=str(path))
        result = await self.edit(file_path=str(path), old_string='second', new_string='SECOND')
        self.assertTrue(result['ok'], result)
        self.assertEqual(path.read_bytes(), codecs.BOM_UTF8+b'first\r\nSECOND\nthird\r\n')

    async def test_symlink_retarget_does_not_reuse_previous_read_permission(self):
        left, right, link = self.root/'left.txt', self.root/'right.txt', self.root/'alias.txt'
        left.write_text('left', encoding='utf8')
        right.write_text('right', encoding='utf8')
        try:
            link.symlink_to(left)
        except OSError as error:
            self.skipTest(f'Symlink creation unavailable: {error}')
        await self.read(file_path=str(link))
        link.unlink()
        link.symlink_to(right)
        result = await self.write(file_path=str(link), content='replacement')
        self.assertFalse(result['ok'], result)
        self.assertEqual(right.read_text(), 'right')

    async def test_restored_cache_keys_are_canonical(self):
        path = self.root/'Observed.txt'
        path.write_text('observed', encoding='utf8')
        await self.read(file_path=str(path))
        cache = FileStateCache()
        state = self.context['file_state_cache'].export_state()
        cache.load_state({'entries': {str(path): next(iter(state['entries'].values()))}})
        self.assertTrue(cache.has_been_read(str(path)))
        self.assertEqual(set(cache.entries), {os.path.normcase(os.path.realpath(path))})


class ProcessConsistencyTests(unittest.IsolatedAsyncioTestCase):
    def test_implicit_shell_stdin_is_checked(self):
        for argv in [['powershell', '-NoProfile', '-NonInteractive'], ['pwsh'], ['bash'], ['sh', '-s']]:
            with self.subTest(argv=argv), self.assertRaises(PermissionError):
                reject_global_process_kill(argv=argv, stdin=f'kill -9 {os.getpid()}\n')
        reject_global_process_kill(argv=[sys.executable, '-'], stdin=f'print("kill -9 {os.getpid()}")')
        with self.assertRaises(PermissionError):
            reject_global_process_kill(command='powershell -NoProfile', stdin=f'Stop-Process -Id {os.getpid()}\n')
        with self.assertRaises(PermissionError):
            reject_global_process_kill(argv=['zsh', '-lc', f'kill -9 {os.getpid()}'])

    def test_shell_arguments_preserve_literal_multiline_program(self):
        import base64
        script = 'echo "中文"\nWrite-Output \'literal $HOME\''
        for executable in ('powershell.exe', 'pwsh'):
            argv = shell_argv(script, executable)
            self.assertEqual(base64.b64decode(argv[-1]).decode('utf-16-le'), script)
            self.assertIn('-NoProfile', argv)
        self.assertEqual(shell_argv(script, '/bin/bash'), ['/bin/bash', '-c', script])
        self.assertEqual(shell_argv('echo ok', 'cmd.exe'), ['cmd.exe', '/d', '/s', '/c', 'echo ok'])

    def test_macos_process_group_ignores_zombies(self):
        from xuloom.utils import owned_process
        process = SimpleNamespace(returncode=0, _xuloom_group=123)
        with patch.object(owned_process.sys, 'platform', 'darwin'), patch.object(owned_process.subprocess, 'run') as run:
            run.return_value = SimpleNamespace(stdout='123 Z\n321 S\n')
            self.assertFalse(owned_process.tree_active(process))
            run.return_value = SimpleNamespace(stdout='123 S\n321 Z\n')
            self.assertTrue(owned_process.tree_active(process))
            self.assertEqual(run.call_args.args[0], ['ps', '-axo', 'pgid=,stat='])

    async def test_non_shell_stdin_is_literal_data(self):
        with tempfile.TemporaryDirectory() as temporary:
            manager = CommandSessions(Path(temporary)/'commands')
            try:
                text = f'Stop-Process -Id {os.getpid()}\n'
                identity = await manager.start(argv=[sys.executable, '-c', 'import sys;print(sys.stdin.read(),end="")'],
                    cwd=temporary, owner='fixture', keep_stdin_open=True)
                await manager.write(identity, 'fixture', text, eof=True)
                self.assertEqual((await manager.poll(identity, 'fixture', 5000))['status'], 'completed')
                self.assertEqual(manager.read(identity, 'fixture')['text'].replace('\r\n', '\n'), text)
            finally:
                await manager.close()

    @unittest.skipUnless(os.name == 'nt', 'Windows application-directory executable search')
    async def test_bundled_python_does_not_require_global_path(self):
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {'PATH': ''}):
            manager = CommandSessions(Path(temporary)/'commands')
            try:
                identity = await manager.start(argv=['python.exe', '-c', 'print("BUNDLED_PYTHON")'], cwd=temporary, owner='fixture')
                self.assertEqual((await manager.poll(identity, 'fixture', 5000))['status'], 'completed')
                self.assertIn('BUNDLED_PYTHON', manager.read(identity, 'fixture')['text'])
            finally:
                await manager.close()

    async def test_immediate_cancel_cannot_race_before_job_attachment(self):
        with tempfile.TemporaryDirectory() as temporary:
            manager = CommandSessions(Path(temporary)/'commands')
            try:
                for _ in range(3):
                    identity = await manager.start(argv=[sys.executable, '-c', 'import time;time.sleep(30)'],
                        cwd=temporary, owner='fixture')
                    result = await asyncio.wait_for(manager.cancel(identity, 'fixture'), 5)
                    self.assertEqual(result['status'], 'cancelled')
                self.assertFalse(manager.has_active())
            finally:
                await manager.close()

    async def test_later_shell_stdin_is_checked_across_writes(self):
        with tempfile.TemporaryDirectory() as temporary:
            manager = CommandSessions(Path(temporary)/'commands')
            argv = ['powershell', '-NoProfile', '-Command', '-'] if os.name == 'nt' else ['/bin/sh', '-s']
            try:
                identity = await manager.start(argv=argv, cwd=temporary, owner='fixture', keep_stdin_open=True)
                await manager.write(identity, 'fixture', 'Stop-Pro' if os.name == 'nt' else 'ki')
                text = f'cess -Id {os.getpid()} -Force\n' if os.name == 'nt' else f'll -9 {os.getpid()}\n'
                # Never deliver a dangerous regression to a real shell.
                stream = manager.records[identity]['process'].stdin
                with patch.object(stream, 'write') as write, self.assertRaises(PermissionError):
                    await manager.write(identity, 'fixture', text)
                write.assert_not_called()
            finally:
                await manager.close()

    async def test_descendants_keep_command_owned_after_root_exit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manager = CommandSessions(root/'commands')
            marker = root/'late.txt'
            child = f'import time;from pathlib import Path;time.sleep(3);Path({str(marker)!r}).write_text("leaked")'
            code = ('import subprocess,sys;subprocess.Popen([sys.executable,"-c",'+repr(child)+'], '
                    'stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)')
            try:
                identity = await manager.start(argv=[getattr(sys, '_base_executable', sys.executable), '-c', code], cwd=temporary, owner='fixture')
                await asyncio.sleep(.6)
                self.assertTrue(manager.has_active(), 'Root exit must not lose the live descendant')
                self.assertEqual((await manager.poll(identity, 'fixture'))['status'], 'running')
                await manager.close()
                self.assertFalse(manager.has_active())
                await asyncio.sleep(3)
                self.assertFalse(marker.exists(), 'Owned descendant survived cancellation')
            finally:
                await manager.close()


if __name__ == '__main__':
    unittest.main()
