"""Reasoning capabilities come from model metadata; discovery never generates."""
import copy
import json
import unittest
from unittest.mock import patch

import httpx
from xuloom.core.model_catalog import discover_models, save_connection, public_config, select_reasoning
from xuloom.core.reasoning import request_options


class ReasoningDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def discover(self, rows, provider="openai"):
        cfg = {"model_connections": [{"id": "gateway", "provider": provider, "base_url": "https://gateway.invalid/v1",
                "api_key": "fixture-secret", "model": "Claude-Opus-5.5", "models": ["Claude-Opus-5.5"]}]}
        original = copy.deepcopy(cfg)
        async def respond(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/v1/models")
            return httpx.Response(200, json={"data": rows})
        factory = httpx.AsyncClient
        with patch("xuloom.core.network.model_http_client", side_effect=lambda **kw:
                   factory(transport=httpx.MockTransport(respond), timeout=kw["timeout"])):
            result = await discover_models(cfg, {"connectionId": "gateway"})
        self.assertEqual(cfg, original)
        self.assertNotIn("fixture-secret", json.dumps(result))
        return result

    async def test_xj_aliases_use_declared_wire_efforts_not_original_vendor_protocol(self):
        rows = [{"id": "Claude-Opus-5.5", "x_features": {"reasoning_efforts": ["low", "medium", "high", "xhigh", "max"], "reasoning_none": True}},
                {"id": "Mystical-GPT-6.2-Sol", "x_features": {"reasoning_efforts": ["max"], "reasoning_none": True}},
                {"id": "Cursor-Grok-4.7", "x_features": {"reasoning_efforts": ["low", "medium", "high", "xhigh"]}}]
        result = await self.discover(rows)
        profiles = result["modelReasoning"]
        self.assertEqual(profiles[rows[0]["id"]]["efforts"], ["none", "low", "medium", "high", "xhigh", "max"])
        self.assertEqual(profiles[rows[1]["id"]]["efforts"], ["none", "max"])
        self.assertNotIn("max", profiles[rows[2]["id"]]["efforts"])
        for profile in profiles.values():
            self.assertEqual(profile["adapter"], "openai")
            self.assertEqual(request_options(profile, "openai"), {}, "Auto detection must not choose an expensive effort")
        cfg = save_connection({}, {"connectionId": "gateway", "provider": "openai", "baseUrl": "https://gateway.invalid/v1",
                 "apiKey": "fixture", "model": rows[0]["id"], "models": result["models"], "modelReasoning": profiles})
        cfg = select_reasoning(cfg, {"connectionId": "gateway", "model": rows[0]["id"], "effort": "max"})
        profile = public_config(cfg)["modelReasoning"][rows[0]["id"]]
        self.assertEqual(request_options(profile, "openai"), {"reasoning_effort": "max"})

    async def test_unknown_malformed_and_nonchat_rows_do_not_invent_levels(self):
        rows = [{"id": "unknown", "supports_reasoning": True}, {"id": "bad", "x_features": {"reasoning_efforts": "high"}},
                {"id": "empty", "x_features": {"reasoning_efforts": []}},
                {"id": "future", "x_features": {"reasoning_efforts": ["unlimited"]}},
                {"id": "embed", "type": "embedding", "x_features": {"reasoning_efforts": ["high"]}}]
        self.assertEqual((await self.discover(rows))["modelReasoning"], {})
        result = await self.discover([{"id": "native", "x_features": {"reasoning_efforts": ["high"]}}], "anthropic")
        self.assertEqual(result["modelReasoning"], {}, "OpenAI metadata must not inject Anthropic thinking or output_config")

    async def test_generic_effort_declaration_is_deduplicated_and_bounded(self):
        result = await self.discover([{"id": "model", "reasoning_efforts": ["high", "low", "high"]}])
        self.assertEqual(result["modelReasoning"]["model"]["efforts"], ["low", "high"])
