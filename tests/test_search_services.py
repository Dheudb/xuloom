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
