"""Offline process supervision and ownership regressions."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from xuloom.utils.command_sessions import CommandSessions


class ProcessSupervisionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cwd = Path(temp.name)
        self.events = []
        self.manager = CommandSessions(self.cwd / 'logs', self.events.append)
        self.manager.SAMPLE_SECONDS = .05
        self.addAsyncCleanup(self.manager.close)

    async def start(self, program, owner='local', **options):
        # The workloads only use the standard library. Loading unrelated site
        # hooks can exhaust a subsecond quiet interval before the workload starts.
        return await self.manager.start(argv=[getattr(sys, '_base_executable', sys.executable), '-I', '-S', '-u', '-c', program],
                                        cwd=self.cwd, owner=owner, **options)

    async def wait(self, identity, owner='local'):
        return await asyncio.wait_for(self.manager.poll(identity, owner, None), 5)

    @unittest.skipUnless(os.name == 'nt' or sys.platform.startswith('linux'), 'Job or procfs accounting')
    async def test_quiet_foreground_wait_yields_once_but_does_not_kill_or_replay(self):
        # Only this test simulates a 250 ms activity review. A nonterminal
        # review is not the exit receipt used by failure and metrics tests.
        self.manager.REVIEW_SECONDS = .25
        ident = await self.start("from pathlib import Path; import time; Path('one').open('a').write('x'); time.sleep(30)")
        result = await self.wait(ident)
        self.assertEqual(result['status'], 'running')
        self.assertEqual(result['wait_interrupted'], 'activity_review')
        self.assertEqual(result['activity']['progress'], 'unknown')
        self.assertGreaterEqual(result['activity']['cpu_ms'], 0)
        self.assertGreaterEqual(result['activity']['io_write_bytes'], 0)
        # A quiet review can precede Python startup on a loaded Windows host.
        # Check the process's own marker independently, without polling the
        # command a second time or changing the 250 ms review threshold.
        async def written():
            marker = self.cwd / 'one'
            while not marker.exists() or not marker.stat().st_size:
                await asyncio.sleep(.01)
            return marker.read_text()
        self.assertEqual(await asyncio.wait_for(written(), 5), 'x')
        self.assertTrue(self.manager.has_active())
        self.assertNotIn('activity_review', str(await self.manager.poll(ident, 'local', 40)))
        self.assertNotIn("Path('one')", json.dumps(self.events))
        self.assertEqual((await self.manager.cancel(ident, 'local'))['status'], 'cancelled')

    async def test_abnormal_root_yields_while_descendants_stay_owned(self):
        ident = await self.start("import subprocess,sys;print('LOG');"
            "subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']);sys.exit(7)")
        result = await self.wait(ident)
        self.assertEqual(result['root_exit_code'], 7)
        self.assertEqual(result['status'], 'running')
        self.assertEqual(result['activity']['review'], 'root_failed_with_children')
        self.assertIn('LOG', self.manager.read(ident, 'local')['text'])
        self.assertTrue(self.manager.has_active())
        self.assertEqual((await self.manager.cancel(ident, 'local'))['status'], 'cancelled')

    async def test_deadline_preserves_logs_and_only_stops_owned_tree(self):
        survivor = await self.start('import time;time.sleep(30)', owner='sibling')
        ident = await self.start("import subprocess,sys;print('BEFORE');"
            "subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'])", timeout_ms=1100)
        result = await self.wait(ident)
        self.assertEqual(result['status'], 'timed_out')
        self.assertEqual(result['timeout_ms'], 1100)
        self.assertFalse(self.manager.has_active('local'))
        self.assertEqual((await self.manager.poll(survivor, 'sibling'))['status'], 'running')
        restored = CommandSessions(self.manager.root)
        restored.restore()
        self.assertIn('BEFORE', restored.read(ident, 'local')['text'])
        self.assertFalse(restored.has_active())
        next_id = await self.start("print('NEXT')")
        self.assertEqual((await self.wait(next_id))['status'], 'completed')

    async def test_short_exit_is_not_reported_as_timeout_by_a_polling_interval(self):
        output, errors = asyncio.StreamReader(), asyncio.StreamReader()
        output.feed_eof()
        errors.feed_eof()
        process = SimpleNamespace(returncode=None, stdout=output, stderr=errors, stdin=SimpleNamespace(close=Mock()))
        exited = asyncio.Event()

        def finish():
            process.returncode = 0
            exited.set()

        async def wait():
            await exited.wait()
            return process.returncode

        process.wait = wait
        with patch("xuloom.utils.command_sessions.spawn_owned", return_value=process):
            ident = await self.start("fixture", timeout_ms=35)
            asyncio.get_running_loop().call_later(.003, finish)
            result = await self.wait(ident)
        self.assertEqual(result["status"], "completed")

    async def test_repeated_failures_are_scoped_and_never_replayed(self):
        program = "open('runs', 'a').write('x');raise SystemExit(3)"
        for owner, stdin, count in [('local', '', 1), ('other', '', 1), ('local', 'different', 1), ('local', '', 2)]:
            ident = await self.start(program, owner, stdin=stdin)
            result = await self.wait(ident, owner)
            self.assertEqual(result['status'], 'failed')
            self.assertEqual(result['same_failure_count'], count)
            self.assertEqual('recovery_hint' in result, count > 1)
        self.assertEqual(self.cwd.joinpath('runs').read_text(), 'xxxx')

    async def test_output_limit_preserves_the_bounded_prefix_with_an_explicit_gap(self):
        self.manager.OUTPUT_LIMIT = 125
        ident = await self.start("print('important'+('x'*9999))")
        result = await self.wait(ident)
        self.assertEqual(result['status'], 'output_limit')
        self.assertFalse(result['output_complete'])
        self.assertEqual(self.manager.read(ident, 'local')['text'], 'important' + 'x' * 116)

    async def test_metrics_count_terminal_commands_once_without_restore_poll_or_cancellation(self):
        for _ in range(2):
            ident = await self.start("raise SystemExit(4)")
            await self.wait(ident)
            await self.wait(ident)
        survivor = await self.start("import time;time.sleep(30)", owner="other")
        await self.manager.cancel(survivor, "other")
        totals = self.manager.counters("local")
        self.assertEqual(totals["command_starts"], 2)
        self.assertEqual(totals["command_completions"], 2)
        self.assertEqual(totals["command_failures"], 2)
        self.assertEqual(totals["command_repeated_failures"], 1)
        self.assertGreater(totals["command_duration_ms"], 0)
        self.assertEqual(self.manager.counters("other")["command_cancelled"], 1)
        self.assertEqual(self.manager.counters("other")["command_failures"], 0)
        restored = CommandSessions(self.manager.root)
        restored.restore()
        self.assertFalse(any(restored.counters("local").values()))
        self.assertEqual(restored.restored_owners, {"local", "other"})
        self.assertFalse(self.manager.restored_owners)

    @unittest.skipUnless(os.name == 'nt' or sys.platform.startswith('linux'), 'Job or procfs accounting')
    async def test_silent_computation_and_file_writes_are_activity(self):
        self.manager.REVIEW_SECONDS = .45
        for line in ("while time.monotonic() < end: pass",
                     "while time.monotonic() < end: log.write(b'x'*4096); log.flush(); time.sleep(.06)"):
            ident = await self.start("import time;log=open('work','wb');end=time.monotonic()+1.2\n" + line)
            result = await self.wait(ident)
            self.assertEqual(result['status'], 'completed')
            self.assertEqual(result['activity']['live_processes'], 0)
            self.assertEqual(result['activity']['output_bytes'], 0)
            self.assertGreater(result['activity']['cpu_ms'] if 'pass' in line else result['activity']['io_write_bytes'], 0)

    async def test_unconfirmed_cleanup_is_bounded_and_reported(self):
        from xuloom.utils.owned_process import stop_tree
        self.manager.STOP_TIMEOUT = .2

        async def delayed_confirmation(process):
            await stop_tree(process)
            await asyncio.sleep(3)

        with patch('xuloom.utils.command_sessions.stop_tree', delayed_confirmation):
            ident = await self.start("import time;print('READY');time.sleep(30)", timeout_ms=600)
            result = await asyncio.wait_for(self.wait(ident), 2)
        self.assertEqual(result['status'], 'timed_out')
        self.assertIn('cleanup_error', result)
        self.assertIn('READY', self.manager.read(ident, 'local')['text'])

    @unittest.skipUnless(os.name == "nt", "Windows job accounting")
    def test_cycle_sampling_closes_handles_and_rejects_reused_pid(self):
        import ctypes
        from ctypes import wintypes
        from xuloom.utils.owned_process import WindowsJob
        job = WindowsJob.__new__(WindowsJob)
        job.C, job.W, job.api, job.handle = ctypes, wintypes, Mock(), 42
        def ids(handle, kind, data, size, unused):
            self.assertEqual(kind, 3)
            data.raw = (1).to_bytes(4, "little") * 2 + (79).to_bytes(size - 8, "little")
            return True
        job.api.QueryInformationJobObject.side_effect = ids
        job.api.OpenProcess.return_value = 15
        self.assertIsNone(job.live_cycles(1))
        job.api.QueryProcessCycleTime.assert_not_called()
        job.api.CloseHandle.assert_called_once_with(15)
        self.assertIsNone(job.live_cycles(65))
        job.api.OpenProcess.assert_called_once_with(0x1000, False, 79)
        job.handle = None

    def test_linux_counter_scope_and_zombies(self):
        from xuloom.utils.owned_process import linux_activity
        for pid, group, state in [(11, 10, 'R'), (12, 10, 'Z'), (13, 13, 'S')]:
            directory = self.cwd / str(pid)
            directory.mkdir()
            fields = [state, '1', str(group), str(group)] + ['0'] * 7 + ['10', '20']
            (directory / 'stat').write_text(f'{pid} (embedded ) name) ' + ' '.join(fields))
            (directory / 'io').write_text('read_bytes: 25\nwrite_bytes: 55\n')
        with patch.object(os, 'sysconf', return_value=100, create=True):
            self.assertEqual(linux_activity(10, self.cwd), {'cpu_ms': 300, 'io_write_bytes': 55, 'live_processes': 1})
