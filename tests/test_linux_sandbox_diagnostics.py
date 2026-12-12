import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from xuloom.security import execution
from xuloom.security.execution import ExecutionSandbox, SandboxUnavailable


class LinuxDiagnosticTests(unittest.TestCase):
    def setUp(self):
        # Mock probe results must never enter the process-wide cache used by real launches.
        cache = patch('xuloom.security.linux_sandbox._CACHE', {})
        cache.start()
        self.addCleanup(cache.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.policy = ExecutionSandbox(Path(self.temp.name))

    def test_status_distinguishes_installed_from_usable_and_does_not_change_mode(self):
        with patch.object(execution, 'detect_backend', return_value='linux-bwrap'), \
             patch('subprocess.run', return_value=SimpleNamespace(returncode=1, stdout=b'', stderr=b'bwrap: Creating new namespace failed: Operation not permitted')):
            result = self.policy.status(probe=True, refresh=True)
        self.assertFalse(result['available'])
        self.assertTrue(result['probe']['checked'])
        self.assertEqual(result['mode'], 'host')
        self.assertIn('namespace', result['probe']['reason'])
        self.assertEqual(result['network_policy']['model_requests'], 'host-configured')
        self.assertEqual(result['network_policy']['workspace_commands'], 'blocked')

    def test_success_and_explicit_refresh_use_real_launch_not_just_which(self):
        with patch.object(execution, 'detect_backend', return_value='linux-bwrap'), \
             patch('subprocess.run', return_value=SimpleNamespace(returncode=0, stdout=b'XULOOM_SANDBOX_READY', stderr=b'')) as run:
            result = self.policy.status(probe=True, refresh=True)
            self.assertTrue(result['available'])
            self.assertTrue(result['probe']['ok'])
            self.policy.status(probe=True)
            self.assertEqual(run.call_count, 1)
            self.policy.status(probe=True, refresh=True)
            self.assertEqual(run.call_count, 2)
            options=run.call_args.kwargs
            self.assertLessEqual(options['timeout'], 8)
            self.assertNotIn('OPENAI_API_KEY', options['env'])

    def test_timeout_is_actionable_and_never_claims_available(self):
        with patch.object(execution, 'detect_backend', return_value='linux-bwrap'), \
             patch('subprocess.run', side_effect=subprocess.TimeoutExpired('bwrap', 5)):
            result = self.policy.status(probe=True, refresh=True)
        self.assertFalse(result['available'])
        self.assertEqual(result['probe']['reason'], 'probe_timeout')

    def test_missing_dependency_is_not_a_kernel_failure(self):
        with patch.object(execution, 'detect_backend', return_value=None), patch.object(execution.sys, 'platform', 'linux'):
            result = self.policy.status(probe=True, refresh=True)
        self.assertEqual(result['probe']['reason'], 'missing_dependency')
        self.assertFalse(result['available'])

    def test_plain_status_does_not_launch_a_probe_on_startup(self):
        with patch.object(execution, 'detect_backend', return_value='linux-bwrap'), patch('subprocess.run') as run:
            self.policy.status()
        run.assert_not_called()

    def test_denied_probe_blocks_workspace_selection_before_persistence(self):
        with patch.object(execution, 'detect_backend', return_value='linux-bwrap'), \
             patch('subprocess.run', return_value=SimpleNamespace(returncode=1, stdout=b'', stderr=b'Operation not permitted')):
            self.policy.status(probe=True, refresh=True)
            self.policy.mode='workspace'
            with self.assertRaises(SandboxUnavailable):
                self.policy.prepare(command='echo should-not-execute')


class SandboxCheckCliTests(unittest.IsolatedAsyncioTestCase):
    async def test_cli_diagnostic_uses_probe_without_opening_a_model(self):
        from xuloom.cli import dispatch, parser
        state = {'available': False, 'mode': 'host', 'probe': {'reason': 'namespace_unavailable'}}
        with patch.object(ExecutionSandbox, 'status', return_value=state) as status, \
             patch('xuloom.cli.open_engine', side_effect=AssertionError('No model engine should open')):
            result = await dispatch(parser().parse_args(['sandbox-check', '--json']), lambda _: None)
        self.assertFalse(result['ok'])
        self.assertEqual(result['reason'], 'blocked')
        self.assertEqual(result['mode'], 'host')
        status.assert_called_once_with(probe=True, refresh=True)
