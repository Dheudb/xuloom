import asyncio
import json
import unittest
from unittest.mock import patch

import httpx
from xuloom.tools import search_services as services
from xuloom.tools.web_tool import WebSearchTool, WebFetchTool


class SearchServicesTests(unittest.IsolatedAsyncioTestCase):
    def config(self, provider="jina"):
        return services.save({}, {"selected": provider, "provider": provider, "apiKey": "search-fixture-key"})

    def settings(self, name="jina"):
        with patch("xuloom.core.config.load_config", return_value=self.config(name)):
            return services.resolve({"profile": {"backend": "builtin"}, "api_key": "chat-fixture-key"})

    async def call(self, name, body, *, url=None, status=200, headers=None):
        seen = []
        def handle(request):
            seen.append(request)
            return httpx.Response(status, json=body, headers=headers)
        with patch("xuloom.core.network.model_http_client", side_effect=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(handle), follow_redirects=False)):
            result = await services.execute(self.settings(name), "test query", 3, url=url)
        return result, seen

    async def test_providers_normalize_sources_and_use_own_credentials(self):
        for name, body in [("jina", {"data": [{"url": "https://example.org", "title": "Paper", "content": "Evidence"}]}),
                           ("brave", {"web": {"results": [{"url": "https://example.org", "title": "Paper", "description": "Evidence"}]}}),
                           ("tavily", {"results": [{"url": "https://example.org", "title": "Paper", "content": "Evidence"}]})]:
            result, seen = await self.call(name, body)
            self.assertTrue(result["ok"], result)
            self.assertIn("Evidence", result["content"])
            self.assertEqual(result["metadata"]["sources"][0]["url"], "https://example.org")
            self.assertNotIn("chat-fixture-key", str(seen[0].headers))
            self.assertEqual(seen[0].headers["x-subscription-token" if name == "brave" else "authorization"], "search-fixture-key" if name == "brave" else "Bearer search-fixture-key")

    async def test_reader_uses_original_source_and_markdown(self):
        result, seen = await self.call("jina", {"data": {"content": "# Original article", "title": "Article"}}, url="https://example.org/article")
        self.assertTrue(result["ok"])
        self.assertEqual(result["metadata"]["sources"][0]["url"], "https://example.org/article")
        self.assertEqual(seen[0].url.host, "r.jina.ai")
        self.assertIn("/https://example.org/article", seen[0].url.path)

    async def test_tool_dispatch_uses_service_without_ddgs_or_model(self):
        for tool, args in [(WebSearchTool(), {"query": "topic"}), (WebFetchTool(), {"url": "https://example.org"})]:
            tool.context = {"native_search_options": lambda: {"profile": {"backend": "builtin"}}}
            with patch("xuloom.core.config.load_config", return_value=self.config()), patch.object(services, "execute", return_value={"ok": True}) as execute, patch("xuloom.tools.web_tool.DDGS") as ddgs:
                self.assertTrue((await tool.execute(**args))["ok"])
                execute.assert_awaited_once()
                ddgs.assert_not_called()

    def test_explicit_native_search_is_preserved(self):
        with patch("xuloom.core.config.load_config", return_value=self.config()):
            self.assertIsNone(services.resolve({"profile": {"backend": "openai"}}))
        with patch("xuloom.core.config.load_config", return_value={"web_search_default": "follow"}):
            self.assertIsNone(services.resolve({"profile": {"backend": "builtin"}}))

    def test_public_settings_preserve_blank_key_and_validate_endpoint(self):
        cfg = self.config()
        cfg = services.save(cfg, {"provider": "jina", "apiKey": "", "baseUrl": "https://gateway.example/search"})
        self.assertNotIn("search-fixture-key", json.dumps(services.public(cfg)))
        self.assertEqual(cfg["web_services"]["jina"]["api_key"], "search-fixture-key")
        for value in ["https://user:key@host", "https://host?key=secret", "file:///tmp/search"]:
            with self.assertRaises(ValueError): services.save(cfg, {"provider": "jina", "baseUrl": value})

    async def test_refusals_never_redirect_or_silently_fallback(self):
        for status in [302, 401, 403, 429]:
            result, seen = await self.call("jina", {}, status=status, headers={"Location": "https://other.example", "Retry-After": "60"})
            self.assertFalse(result["ok"])
            self.assertEqual(len(seen), 1)
            self.assertEqual(result["metadata"]["http_status"], status)
            self.assertNotIn("search-fixture-key", json.dumps(result))

    async def test_transient_status_has_bounded_retry(self):
        result, seen = await self.call("jina", {}, status=503, headers={"Retry-After": "0"})
        self.assertFalse(result["ok"])
        self.assertEqual(len(seen), 2)

    async def test_cancellation_propagates(self):
        entered = asyncio.Event()
        async def hold(request):
            entered.set()
            await asyncio.Event().wait()
        with patch("xuloom.core.network.model_http_client", side_effect=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(hold))):
            task = asyncio.create_task(services.execute(self.settings(), "query", 3))
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError): await task

    async def test_missing_key_never_makes_request(self):
        settings = self.settings(); settings["api_key"] = ""
        with patch("xuloom.core.network.model_http_client") as client:
            self.assertFalse((await services.execute(settings, "query", 3))["ok"])
            client.assert_not_called()

    def test_tls_eof_switches_routes_but_certificate_failure_does_not(self):
        from xuloom.tools.web_network import route_failure, network_error
        self.assertTrue(route_failure(RuntimeError("tls handshake eof")))
        self.assertTrue(network_error(RuntimeError("tls handshake eof"), {})["retryable"])
        self.assertFalse(route_failure(RuntimeError("certificate verify failed: unknown issuer")))

    def test_search_key_uses_os_protection(self):
        from xuloom.security.credentials import transform
        from pathlib import Path
        with patch("xuloom.security.credentials.protection_mode", return_value="windows-dpapi"), patch("xuloom.security.credentials.native", side_effect=lambda data, entropy, **kw: data):
            cfg = transform(self.config(), Path("fixture/config.json"), protect=True)
        self.assertIsInstance(cfg["web_services"]["jina"]["api_key"], dict)

    async def test_cli_service_configuration_without_model_connection(self):
        from xuloom.cli import parser, dispatch
        async def emit(event): pass
        with patch.dict("os.environ", {"FIXTURE_SEARCH_KEY": "fixture-key"}), patch("xuloom.core.config.update_config", side_effect=lambda fn: fn({})):
            result = await dispatch(parser().parse_args(["search-config", "--service", "jina", "--key-env", "FIXTURE_SEARCH_KEY"]), emit)
        self.assertTrue(result["ok"])
        self.assertTrue(result["search"]["services"]["jina"]["hasKey"])
        self.assertNotIn("fixture-key", json.dumps(result))

    async def test_custom_json_service_has_its_own_key_endpoint_and_protocol(self):
        cfg = services.save(self.config(), {'selected': 'custom', 'provider': 'custom', 'protocol': 'json',
            'baseUrl': 'https://search.example/api', 'apiKey': 'custom-fixture'})
        self.assertEqual(cfg['web_services']['jina']['api_key'], 'search-fixture-key')
        with patch('xuloom.core.config.load_config', return_value=cfg):
            settings = services.resolve({'profile': {'backend': 'builtin'}})
        seen = []
        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={'results': [{'title': 'Paper', 'url': 'https://example.org/paper', 'snippet': 'Evidence'}]})
        with patch('xuloom.core.network.model_http_client', side_effect=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(handler))):
            result = await services.execute(settings, 'test query', 3)
        self.assertTrue(result['ok'])
        self.assertEqual(seen[0].url.host, 'search.example')
        self.assertEqual(seen[0].url.params['q'], 'test query')
        self.assertEqual(seen[0].headers['authorization'], 'Bearer custom-fixture')
        self.assertEqual(result['metadata']['backend'], 'custom')
        self.assertNotIn('custom-fixture', json.dumps(services.public(cfg)))

    def test_explicit_service_choice_wins_over_the_general_default(self):
        cfg = services.save(self.config(), {'provider': 'brave', 'apiKey': 'brave-fixture'})
        with patch('xuloom.core.config.load_config', return_value=cfg):
            selected = services.resolve({'profile': {'backend': 'service', 'service': 'brave'}})
            self.assertEqual(selected['provider'], 'brave')
            self.assertIsNone(services.resolve({'profile': {'backend': 'builtin', 'service': 'builtin'}}))

    def test_selecting_search_changes_only_the_chosen_connection(self):
        cfg = {**self.config(), 'model_connections': [
            {'id': 'a', 'provider': 'openai', 'model': 'm', 'models': ['m'], 'api_key': 'fixture', 'native_search': {'backend': 'deepseek'}},
            {'id': 'b', 'provider': 'openai', 'model': 'm', 'models': ['m'], 'api_key': 'fixture', 'native_search': {'backend': 'openai'}}]}
        changed = services.choose(cfg, 'custom', connection_id='a', settings={'provider': 'custom', 'protocol': 'jina', 'baseUrl': 'https://proxy.example/search', 'apiKey': 'fixture-custom'})
        self.assertEqual(changed['web_search_default'], 'jina')
        self.assertEqual(changed['model_connections'][0]['native_search']['service'], 'custom')
        self.assertEqual(changed['model_connections'][1]['native_search']['backend'], 'openai')
        self.assertEqual(services.public(changed, 'a')['choice'], 'custom')

    def test_custom_protocol_and_url_validation_do_not_replace_a_previous_service(self):
        cfg = self.config()
        for settings in ({'protocol': 'unknown', 'baseUrl': 'https://example.org'}, {'protocol': 'json', 'baseUrl': ''}):
            with self.assertRaises(ValueError): services.save(cfg, {'provider': 'custom', **settings})
        self.assertNotIn('custom', cfg['web_services'])

    async def test_desktop_read_is_readonly_and_choice_saves_atomically(self):
        from types import SimpleNamespace as NS
        from unittest.mock import Mock
        from xuloom.desktop.bridge_protocol_rpc import dispatch_protocol_rpc
        cfg = {**self.config(), 'model_connections': [{'id': 'a', 'provider': 'openai', 'model': 'm', 'models': ['m'], 'api_key': 'fixture', 'native_search': {'backend': 'deepseek'}}]}
        bridge = NS(require_idle=Mock(), engine=None, resume_id=None)
        with patch('xuloom.core.config.load_config', return_value=cfg), patch('xuloom.core.config.update_config', side_effect=lambda fn: fn(cfg)) as update:
            _, result = await dispatch_protocol_rpc(bridge, 'config.webSearch', {'connectionId': 'a', 'session': 'fixture'})
            update.assert_not_called()
            self.assertEqual(result['choice'], 'deepseek')
            _, result = await dispatch_protocol_rpc(bridge, 'config.webSearch', {'connectionId': 'a', 'choice': 'jina'})
            self.assertEqual(update.call_count, 1)
            self.assertEqual(result['choice'], 'jina')

    async def test_custom_json_can_use_a_public_endpoint_without_a_key(self):
        cfg = services.save({}, {'selected': 'custom', 'provider': 'custom', 'protocol': 'json', 'baseUrl': 'https://search.example/api'})
        with patch('xuloom.core.config.load_config', return_value=cfg):
            settings = services.resolve({'profile': {'backend': 'builtin'}})
        seen = []
        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={'results': []})
        with patch('xuloom.core.network.model_http_client', side_effect=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(handler))):
            result = await services.execute(settings, 'test', 3)
        self.assertTrue(result['ok'])
        self.assertNotIn('authorization', seen[0].headers)

    def test_unconfigured_legacy_search_does_not_create_a_model_connection(self):
        public = services.public({'model_provider': 'openai'}, 'legacy-openai')
        self.assertIsNone(public['connectionId'])
        self.assertEqual(public['nativeSearch']['backend'], 'builtin')
        cfg = services.choose({}, 'builtin', connection_id=public['connectionId'])
        self.assertNotIn('model_connections', cfg)

    def test_switching_services_preserves_native_overrides(self):
        cfg = {'model_connections': [{'id': 'a', 'provider': 'openai', 'model': 'm', 'models': ['m'],
            'native_search': {'backend': 'deepseek', 'model': 'search-m', 'baseUrl': 'https://search.example'}}]}
        changed = services.choose(cfg, 'jina', connection_id='a')
        restored = services.choose(changed, 'deepseek', connection_id='a')
        self.assertEqual(restored['model_connections'][0]['native_search'], cfg['model_connections'][0]['native_search'])

    async def test_custom_compatible_formats_keep_their_request_contracts(self):
        for protocol, body in [('jina', {'data': [{'title': 'A', 'url': 'https://example.org', 'content': 'body'}]}),
                               ('brave', {'web': {'results': [{'title': 'A', 'url': 'https://example.org', 'description': 'body'}]}}),
                               ('tavily', {'results': [{'title': 'A', 'url': 'https://example.org', 'content': 'body'}]})]:
            seen = []
            def handler(request):
                seen.append(request)
                return httpx.Response(200, json=body)
            settings = {'provider': 'custom', 'protocol': protocol, 'api_key': 'fixture',
                        'base_url': 'https://custom.example/search', 'reader_url': '', 'network_mode': 'direct'}
            with patch('xuloom.core.network.model_http_client', side_effect=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(handler))):
                result = await services.execute(settings, 'query', 3)
            self.assertTrue(result['ok'])
            self.assertEqual(result['metadata']['backend'], 'custom')
            self.assertEqual(len(result['metadata']['sources']), 1)
            if protocol == 'tavily':
                self.assertEqual(seen[0].method, 'POST')
                self.assertEqual(json.loads(seen[0].content)['query'], 'query')
            else:
                self.assertEqual(seen[0].url.params['q'], 'query')
            if protocol == 'brave':
                self.assertEqual(seen[0].headers['X-Subscription-Token'], 'fixture')
                self.assertNotIn('authorization', seen[0].headers)

    async def test_desktop_search_save_refreshes_runtime_and_checks_idle(self):
        from types import SimpleNamespace as NS
        from unittest.mock import Mock
        from xuloom.desktop.bridge_protocol_rpc import dispatch_protocol_rpc
        cfg = {**self.config(), 'model_connections': [{'id': 'a', 'provider': 'openai', 'model': 'm', 'models': ['m']}]}
        engine = NS(tool_context={}, _model_contract=None, _sync_model_runtime_context=Mock())
        bridge = NS(require_idle=Mock(), engine=engine, resume_id='chat', config=lambda: {'connectionId': 'a'})
        with patch('xuloom.core.config.update_config', side_effect=lambda fn: fn(cfg)) as update:
            await dispatch_protocol_rpc(bridge, 'config.webSearch', {'connectionId': 'a', 'choice': 'jina'})
            engine._sync_model_runtime_context.assert_called_once()
            bridge.require_idle.assert_called_once()
            bridge.require_idle.side_effect = ValueError('running')
            with self.assertRaisesRegex(ValueError, 'running'):
                await dispatch_protocol_rpc(bridge, 'config.webSearch', {'connectionId': 'a', 'choice': 'builtin'})
            self.assertEqual(update.call_count, 1)

    async def test_desktop_can_edit_other_connection_without_switching_session_model(self):
        from types import SimpleNamespace as NS
        from unittest.mock import Mock
        from xuloom.desktop.bridge_protocol_rpc import dispatch_protocol_rpc
        cfg = {**self.config(), 'active_model_connection': 'a', 'model_connections': [
            {'id': 'a', 'provider': 'openai', 'model': 'm', 'models': ['m'], 'native_search': {'backend': 'service', 'service': 'jina'}},
            {'id': 'b', 'provider': 'openai', 'model': 'n', 'models': ['n'], 'native_search': {'backend': 'builtin'}}]}
        bridge = NS(require_idle=Mock(), engine=None, resume_id='session-a', config=lambda: {'connectionId': 'a'})
        with patch('xuloom.core.config.update_config', side_effect=lambda fn: fn(cfg)) as update:
            _, result = await dispatch_protocol_rpc(bridge, 'config.webSearch', {'connectionId': 'b', 'choice': 'builtin'})
        self.assertEqual(result['connectionId'], 'b')
        self.assertEqual(result['choice'], 'builtin')
        saved = update.call_args.args[0](cfg)
        self.assertEqual(saved['active_model_connection'], 'a')
        self.assertEqual(saved['model_connections'][0], cfg['model_connections'][0])
        self.assertEqual(saved['model_connections'][1]['native_search']['service'], 'builtin')

    def test_removed_search_target_never_becomes_the_global_default(self):
        cfg = {'model_connections': [], 'web_search_default': 'jina'}
        with self.assertRaisesRegex(ValueError, '已移除'):
            services.public(cfg, 'removed')
        with self.assertRaises(ValueError):
            services.choose(cfg, 'builtin', connection_id='removed')
        self.assertEqual(cfg['web_search_default'], 'jina')
