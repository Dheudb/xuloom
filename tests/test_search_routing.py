"""Search policy and both CLI scopes, entirely offline."""
import copy
import unittest
from unittest.mock import patch

from xuloom.tools.search_routing import native_backend, resolve_profile
from xuloom.tools.search_services import choose, public


def catalog():
    return {'active_model_connection': 'a', 'model_connections': [
        {'id': name, 'name': name, 'provider': 'openai', 'model': 'fixture', 'models': ['fixture'], 'base_url': 'https://gateway.invalid/v1'}
        for name in ('a', 'b')]}


class SearchRoutingTests(unittest.IsolatedAsyncioTestCase):
    def test_first_install_and_global_default_are_shared_without_pinning_connections(self):
        cfg = catalog()
        self.assertEqual(public(cfg, 'a')['choice'], 'auto')
        self.assertEqual(public(cfg, 'a')['effective'], 'builtin')
        changed = choose(cfg, 'brave', settings={'provider': 'brave', 'apiKey': 'fixture-key'})
        for name in ('a', 'b'):
            self.assertEqual(public(changed, name)['choice'], 'auto')
            self.assertEqual(public(changed, name)['effective'], 'brave')
        self.assertEqual(changed['model_connections'], cfg['model_connections'])
        self.assertNotIn('fixture-key', str(public(changed)))

    def test_explicit_overrides_win_and_reset_to_auto_restores_inheritance(self):
        cfg = choose(catalog(), 'brave')
        cfg = choose(cfg, 'jina', connection_id='a')
        cfg = choose(cfg, 'tavily')
        self.assertEqual(public(cfg, 'a')['effective'], 'jina')
        self.assertEqual(public(cfg, 'b')['effective'], 'tavily')
        cfg = choose(cfg, 'auto', connection_id='a')
        self.assertEqual(public(cfg, 'a')['choice'], 'auto')
        self.assertEqual(public(cfg, 'a')['effective'], 'tavily')

    def test_native_detection_requires_official_endpoint_protocol_and_supported_model(self):
        cases = [('openai', 'gpt-6.2-astra', 'https://api.openai.com/v1', 'openai'),
                 ('openai', 'deepseek-flash', 'https://api.deepseek.com/v1', 'deepseek'),
                 ('anthropic', 'deepseek-flash', 'https://api.deepseek.com/anthropic', 'deepseek'),
                 ('anthropic', 'claude-sonnet-5-5', 'https://api.anthropic.com', 'anthropic'),
                 ('openai', 'qwen3.8-max', 'https://dashscope.aliyuncs.com/compatible-mode/v1', 'qwen'),
                 ('openai', 'qwen4-max', 'https://workspace.cn-beijing.maas.aliyuncs.com/compatible-mode/v1', 'qwen'),
                 ('openai', 'qwen3.8-max', 'https://gateway.invalid/compatible-mode/v1', None),
                 ('openai', 'qwen-plus-character', 'https://dashscope.aliyuncs.com/compatible-mode/v1', None),
                 ('openai', 'qwen-plus-2025-01-25', 'https://dashscope.aliyuncs.com/compatible-mode/v1', None),
                 ('openai', 'unknown', 'https://api.openai.com/v1', None),
                 ('openai', 'gpt-6-sol', 'https://api.openai.com.evil.invalid/v1', None),
                 ('openai', 'gpt-6-sol', 'http://api.openai.com/v1', None),
                 ('openai', 'gpt-6-sol', 'https://api.openai.com:9999/v1', None),
                 ('openai', 'gpt-6-sol', 'https://api.openai.com/gateway/v1', None),
                 ('anthropic', 'gpt-6-sol', 'https://api.openai.com/v1', None)]
        for provider, model, base, expected in cases:
            with self.subTest(model=model, base=base):
                self.assertEqual(native_backend(provider, model, base), expected)

    def test_native_beats_global_but_manual_override_beats_native(self):
        cfg = {'web_search_default': 'brave'}
        for profile in (None, {'backend': 'auto'}, {'backend': 'builtin'}):
            self.assertEqual(resolve_profile(cfg, profile, 'openai', 'gpt-6-sol', 'https://api.openai.com/v1')['backend'], 'openai')
        for choice in ('jina', 'builtin'):
            profile = {'backend': 'builtin' if choice == 'builtin' else 'service', 'service': choice}
            self.assertEqual(resolve_profile(cfg, profile, 'openai', 'gpt-6-sol', 'https://api.openai.com/v1')['service'], choice)

    async def test_noninteractive_cli_has_distinct_global_and_connection_scopes(self):
        from xuloom.cli import parser, dispatch
        cfg = catalog()
        def update(fn):
            nonlocal cfg
            cfg = fn(copy.deepcopy(cfg))
            return cfg
        async def emit(value): pass
        with patch('xuloom.core.config.update_config', side_effect=update), patch('xuloom.core.config.load_config', side_effect=lambda **_: copy.deepcopy(cfg)):
            result = await dispatch(parser().parse_args(['search-config', '--default', '--service', 'brave']), emit)
            self.assertEqual(result['search']['selected'], 'brave')
            result = await dispatch(parser().parse_args(['search-config', '--connection', 'a', '--service', 'jina']), emit)
            self.assertEqual(result['search']['choice'], 'jina')
            self.assertEqual(public(cfg, 'b')['effective'], 'brave')
            result = await dispatch(parser().parse_args(['search-config', '--connection', 'a', '--backend', 'auto']), emit)
            self.assertEqual(result['effective'], 'brave')
            result = await dispatch(parser().parse_args(['search-config', '--default']), emit)
            self.assertEqual(result['search']['choice'], 'brave')
            self.assertEqual(cfg['active_model_connection'], 'a')
            with self.assertRaises(ValueError):
                await dispatch(parser().parse_args(['search-config', '--default', '--connection', 'a']), emit)

    def test_worker_binding_freezes_effective_global_search_and_retains_legacy_contract(self):
        from xuloom.agents.connections import resolve_connection
        cfg = catalog()
        cfg['model_connections'][0]['api_key'] = 'fixture'
        cfg['web_search_default'] = 'brave'
        with patch('xuloom.agents.connections.load_config', side_effect=lambda **_: cfg):
            binding, _ = resolve_connection('a')
            self.assertEqual(binding['contract']['search']['service'], 'brave')
            cfg['web_search_default'] = 'jina'
            with self.assertRaisesRegex(ValueError, 'changed'):
                resolve_connection('a', frozen=binding)
            legacy = copy.deepcopy(binding)
            legacy['contract'].pop('search')
            self.assertEqual(resolve_connection('a', frozen=legacy)[0], legacy)

    def test_legacy_service_with_free_global_default_has_a_usable_builtin_route(self):
        self.assertEqual(resolve_profile({}, {'backend': 'service'}, 'openai', 'fixture', 'https://fixture.invalid/v1'),
                         {'backend': 'builtin', 'model': '', 'baseUrl': '', 'service': 'builtin'})
        self.assertIsNone(native_backend('openai', 'gpt-6-sol', 'https://api.openai.com:bad/v1'))

    def test_free_worker_can_resume_its_new_frozen_contract(self):
        from xuloom.agents.connections import resolve_connection
        cfg = catalog()
        cfg['model_connections'][0]['api_key'] = 'fixture'
        with patch('xuloom.agents.connections.load_config', side_effect=lambda **_: cfg):
            binding, _ = resolve_connection('a')
            self.assertEqual(binding['contract']['search']['service'], 'builtin')
            self.assertEqual(resolve_connection('a', frozen=binding)[0], binding)
        cfg['model_connections'][0]['native_search'] = {'backend': 'service'}
        self.assertEqual(public(cfg, 'a')['choice'], 'auto')

    def test_duplicate_upstream_connections_use_the_explicit_connection_id(self):
        from xuloom.tools.native_search import configured
        cfg = catalog()
        for row, service in zip(cfg['model_connections'], ['jina', 'brave']):
            row.update(api_key='same-fixture', native_search={'backend': 'service', 'service': service})
        with patch('xuloom.core.config.load_config', return_value=cfg):
            result = configured('openai', 'fixture', 'https://gateway.invalid/v1', 'same-fixture', connection_id='b')
            self.assertEqual(result['service'], 'brave')
            result = configured('openai', 'fixture', 'https://gateway.invalid/v1', 'same-fixture', connection_id='removed')
            self.assertNotIn('service', result, 'a missing identity must never borrow another connection override')
