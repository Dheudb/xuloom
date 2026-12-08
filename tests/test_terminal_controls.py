"""Interactive controls share saved settings without generating model requests."""
import copy
from contextlib import nullcontext
from io import StringIO
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch
import unittest

from rich.console import Console
from tests import test_agent_lifecycle as lifecycle
from xuloom.core.config import load_config, update_config
from xuloom.core.reasoning import normalize_profile


class TerminalControlTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from xuloom.core.config import CONFIG_FILE
        import hashlib
        self.user_path = CONFIG_FILE
        self.user_digest = hashlib.sha256(CONFIG_FILE.read_bytes()).hexdigest() if CONFIG_FILE.exists() else None
        await lifecycle.LifecycleTests.asyncSetUp(self)

    async def asyncTearDown(self):
        import hashlib
        await lifecycle.LifecycleTests.asyncTearDown(self)
        actual = hashlib.sha256(self.user_path.read_bytes()).hexdigest() if self.user_path.exists() else None
        self.assertEqual(self.user_digest, actual, 'The real user configuration must remain byte-identical')
    make_engine = lifecycle.LifecycleTests.make_engine

    def setup_controls(self):
        local_config = self.root / 'controls-config'
        local_config.mkdir(exist_ok=True)
        target = patch('xuloom.core.config.CONFIG_FILE', local_config / 'config.json')
        target.start()
        self.addCleanup(target.stop)
        self.output = StringIO()
        self.console = Console(file=self.output)
        self.tui = NS(choose_menu=Mock(), suspend_streaming=nullcontext)
        self.engine.config = self.engine.config.replace(model_connection_id='a')
        self.engine.model_selection = {'connectionId': 'a', 'model': 'fixture-model'}
        self.engine.reasoning_profile = normalize_profile({'adapter': 'qwen', 'efforts': ['low', 'high']}, 'openai')
        update_config(lambda _: {'active_model_connection': 'a', 'model_connections': [
            {'id': 'a', 'name': 'Fixture API', 'provider': 'openai', 'model': 'fixture-model', 'models': ['fixture-model'],
             'base_url': 'https://fixture.invalid/v1', 'api_key': 'fixture', 'native_search': {'backend': 'deepseek'},
             'model_reasoning': {'fixture-model': copy.deepcopy(self.engine.reasoning_profile)}}],
            'web_search_default': 'jina', 'web_services': {'jina': {'api_key': 'search-fixture'}}})
        self.engine.switch_model_runtime(provider='openai', model='fixture-model', api_base_url='https://fixture.invalid/v1', api_key='fixture', persist=False)
        self.engine.reasoning_profile = normalize_profile({'adapter': 'qwen', 'efforts': ['low', 'high']}, 'openai')

    async def test_thinking_menu_only_offers_supported_values_and_checkpoints_choice(self):
        from xuloom.terminal_model_controls import thinking_command
        self.setup_controls()
        self.tui.choose_menu.return_value = 'effort:high'
        await thinking_command(self.engine, '/thinking', self.tui, self.console)
        choices = self.tui.choose_menu.call_args.kwargs['options']
        self.assertNotIn('effort:max', [o['value'] for o in choices])
        self.assertEqual(self.engine.reasoning_profile['effort'], 'high')
        self.assertEqual(self.engine.model_selection['reasoning']['a']['fixture-model']['effort'], 'high')
        await thinking_command(self.engine, '/thinking disabled', self.tui, self.console)
        state = self.engine.session_manager.load_session_state(self.engine.session_id)
        self.assertEqual(state['metadata']['thinking']['profile']['thinking'], 'disabled')

    async def test_failed_thinking_checkpoint_restores_runtime_and_selection(self):
        from xuloom.terminal_model_controls import thinking_command
        self.setup_controls()
        before = copy.deepcopy((self.engine.reasoning_profile, self.engine.model_selection, self.engine.messages))
        with patch.object(self.engine, 'persist_session_state', return_value=False):
            with self.assertRaises(OSError):
                await thinking_command(self.engine, '/thinking disabled', self.tui, self.console)
        self.assertEqual(before, (self.engine.reasoning_profile, self.engine.model_selection, self.engine.messages))
        self.assertIs(self.engine.tool_context['messages'], self.engine.messages)

    async def test_search_switch_updates_the_live_route_and_preserves_native_settings(self):
        from xuloom.terminal_model_controls import search_command
        self.setup_controls()
        await search_command(self.engine, '/search jina', self.tui, self.console)
        self.assertEqual(self.engine.tool_context['native_search_options']()['profile']['service'], 'jina')
        self.assertEqual(load_config()['web_search_default'], 'jina')
        await search_command(self.engine, '/search deepseek', self.tui, self.console)
        self.assertEqual(self.engine.tool_context['native_search_options']()['profile']['backend'], 'deepseek')
        self.assertEqual(load_config()['web_search_default'], 'jina')
        self.assertNotIn('search-fixture', self.output.getvalue())

    async def test_search_status_and_cancel_are_readonly(self):
        from xuloom.terminal_model_controls import search_command
        self.setup_controls()
        before = load_config()
        await search_command(self.engine, '/search status', self.tui, self.console)
        self.assertIn('DeepSeek', self.output.getvalue())
        self.tui.choose_menu.return_value = ''
        await search_command(self.engine, '/search', self.tui, self.console)
        self.assertEqual(before, load_config())

    async def test_search_key_prompt_is_masked_and_blank_key_does_not_change_config(self):
        from xuloom.terminal_model_controls import search_command
        self.setup_controls()
        self.console.input = Mock(return_value='')
        before = load_config()
        with self.assertRaises(ValueError):
            await search_command(self.engine, '/search brave', self.tui, self.console)
        self.console.input.assert_called_once()
        self.assertTrue(self.console.input.call_args.kwargs['password'])
        self.assertEqual(before, load_config())

    async def test_supported_menu_does_not_guess_thinking_capabilities(self):
        from xuloom.terminal_model_controls import thinking_command
        self.setup_controls()
        self.engine.reasoning_profile = None
        await thinking_command(self.engine, '/thinking', self.tui, self.console)
        self.tui.choose_menu.assert_not_called()
        self.assertIn('未声明', self.output.getvalue())

    async def test_custom_search_menu_pins_the_connection_without_changing_other_defaults(self):
        from xuloom.terminal_model_controls import search_command
        self.setup_controls()
        self.console.input = Mock(side_effect=['https://custom.example/search', ''])
        self.tui.choose_menu.return_value = 'json'
        await search_command(self.engine, '/search custom', self.tui, self.console)
        cfg = load_config()
        self.assertEqual(cfg['web_search_default'], 'jina')
        self.assertEqual(cfg['web_services']['custom']['protocol'], 'json')
        self.assertEqual(self.engine.tool_context['native_search_options']()['profile']['service'], 'custom')
        self.assertTrue(self.console.input.call_args.kwargs['password'])

    async def test_search_global_default_and_connection_auto_share_the_live_route(self):
        from xuloom.terminal_model_controls import search_command
        self.setup_controls()
        await search_command(self.engine, '/search auto', self.tui, self.console)
        self.assertEqual(self.engine.tool_context['native_search_options']()['profile']['service'], 'jina')
        self.console.input = Mock(return_value='brave-fixture')
        await search_command(self.engine, '/search default brave', self.tui, self.console)
        self.assertEqual(self.engine.tool_context['native_search_options']()['profile']['service'], 'brave')
        self.assertEqual(load_config()['model_connections'][0]['native_search']['backend'], 'auto')
        await search_command(self.engine, '/search builtin', self.tui, self.console)
        await search_command(self.engine, '/search default jina', self.tui, self.console)
        self.assertEqual(self.engine.tool_context['native_search_options']()['profile']['service'], 'builtin')
        self.assertEqual(load_config()['active_model_connection'], 'a')

    async def test_search_menu_can_edit_global_defaults_and_cancel_without_changes(self):
        from xuloom.terminal_model_controls import search_command
        self.setup_controls()
        self.tui.choose_menu.side_effect = ['default', 'builtin']
        await search_command(self.engine, '/search', self.tui, self.console)
        self.assertEqual(load_config()['web_search_default'], 'builtin')
        self.assertEqual(self.engine.tool_context['native_search_options']()['profile']['backend'], 'deepseek')
        self.assertEqual(self.tui.choose_menu.call_args_list[1].kwargs['default_value'], 'jina')

    async def test_actual_terminal_switches_models_thinking_effort_and_search_without_requests(self):
        import asyncio
        import json
        import os
        from pathlib import Path
        import subprocess
        import sys
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.setup_controls()
        requests = []
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                requests.append(self.path)
                self.send_response(500)
                self.end_headers()
            do_GET = do_POST
            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def change(cfg):
            row = cfg['model_connections'][0]
            row['base_url'] = f'http://127.0.0.1:{server.server_port}/v1'
            row['models'] = ['fixture-model', 'other-model']
            row['model_reasoning']['other-model'] = {'adapter': 'openai', 'efforts': ['none', 'low', 'high']}
            return cfg
        update_config(change)
        env = {k: v for k, v in os.environ.items() if not k.startswith(('XULOOM_', 'OPENAI_', 'ANTHROPIC_', 'GIT_CONFIG_'))}
        env.update(XULOOM_CONFIG_DIR=str(self.root / 'controls-config'), XULOOM_DATA_DIR=str(self.root / 'terminal-data'),
            HOME=str(self.root / 'home'), USERPROFILE=str(self.root / 'home'), PYTHONIOENCODING='utf-8',
            PYTHONPATH=str(Path(__file__).resolve().parents[1]))
        try:
            isolation = ['-I', '-B'] if os.environ.get('XULOOM_TEST_INSTALLED_CLI') == '1' else []
            process = await asyncio.to_thread(subprocess.run, [sys.executable, *isolation, '-X', 'utf8', '-m', 'xuloom'],
                cwd=self.root, env=env, input='/model\n1\n2\n/thinking disabled\n/effort high\n/model use 1\n/thinking disabled\n/effort high\n/model use 2\n/model use 1\n/thinking status\n/search deepseek\n/search status\n/search jina\n/search status\n/quit\n',
                text=True, encoding='utf-8', capture_output=True, timeout=45)
            self.assertEqual(process.returncode, 0, process.stderr[-2000:])
            self.assertIn('Model switched to other-model.', process.stdout)
            self.assertIn('Thinking / 思考: disabled', process.stdout)
            self.assertIn('Effort / 强度: high', process.stdout)
            self.assertIn('DeepSeek', process.stdout)
            self.assertIn('Jina', process.stdout)
            self.assertNotIn('search-fixture', process.stdout)
            states = list((self.root / 'terminal-data/history').glob('*/sessions/*.json'))
            state = json.loads(states[-1].read_text(encoding='utf-8'))
            self.assertEqual(state['metadata']['thinking']['profile']['thinking'], 'disabled')
            self.assertEqual(state['metadata']['thinking']['profile']['effort'], 'high')
            self.assertEqual(requests, [], 'Local settings must never call a provider')
        finally:
            server.shutdown()
            server.server_close()
