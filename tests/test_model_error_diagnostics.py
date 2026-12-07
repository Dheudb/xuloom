import importlib
import json
import unittest
from unittest.mock import patch

from tests.test_model_adapters import AdapterFixture


def api_error(body, status=200, request_id="req-fixture"):
    import anthropic
    import httpx2
    response = httpx2.Response(status, request=httpx2.Request("POST", "https://private.invalid"),
                               headers={"request-id": request_id})
    return anthropic.APIStatusError("private response body", response=response, body=body)


class DiagnosticTests(unittest.TestCase):
    def test_stream_error_is_classified_without_exposing_body(self):
        from xuloom.core.network import model_error_diagnostic, model_error_message
        error = api_error({"error": {"type": "overloaded_error", "message": "private prompt"}})
        info = model_error_diagnostic(error)
        self.assertEqual(info["category"], "service")
        self.assertEqual(info["http_status"], 200)
        self.assertTrue(info["stream_error"])
        self.assertTrue(info["retryable"])
        self.assertEqual(info["request_id"], "req-fixture")
        self.assertIn("流式", model_error_message(error))
        self.assertIn("HTTP 200", model_error_message(error))
        for secret in ("private response body", "private prompt", "private.invalid"):
            self.assertNotIn(secret, json.dumps(info) + model_error_message(error))

    def test_known_quota_and_unknown_codes_are_not_transient(self):
        from xuloom.core.network import model_error_diagnostic
        for code in ("insufficient_quota", "unknown_future_error"):
            info = model_error_diagnostic(api_error({"error": {"code": code}}))
            self.assertFalse(info["retryable"])
            self.assertEqual(info["provider_code"], code)
        info = model_error_diagnostic(api_error({"base_resp": {"status_code": 1008, "status_msg": "private"}}))
        self.assertEqual(info["provider_code"], "1008")
        self.assertFalse(info["retryable"])

    def test_http_413_and_secret_shaped_identifiers_are_preserved_safely(self):
        from xuloom.core.network import model_error_diagnostic, model_error_message
        error = api_error({"error": {"code": "sk-private-value"}}, 413, "https://private.invalid/key")
        info = model_error_diagnostic(error)
        self.assertEqual(info["category"], "request")
        self.assertIn("HTTP 413", model_error_message(error))
        self.assertNotIn("provider_code", info)
        self.assertNotIn("request_id", info)


class ReceiptTests(AdapterFixture):
    async def test_failure_diagnostic_survives_receipt_and_turn_history(self):
        from xuloom.desktop.turns import TurnRecorder
        self.adapter.script = [api_error({"error": {"type": "overloaded_error"}})]
        recorder = TurnRecorder()
        async with self.engine() as engine:
            async def event(value):
                recorder.accept(value)
            result = None
            async for value in engine.submit_message("fixture", sys_print_callback=lambda *_: None):
                await event(value)
                if value.get("type") == "final":
                    result = value["result"]
            self.assertIsNotNone(result)
            self.assertEqual(result["reason"], "api_error")
            self.assertEqual(result["diagnostic"]["request_id"], "req-fixture")
            saved = engine.session_manager.load_session_state(engine.session_id)
            self.assertEqual(saved["metadata"]["last_run_result"]["diagnostic"]["http_status"], 200)
            self.assertTrue(any(s.get("notice", {}).get("reason") == "model_error" for s in recorder.record["steps"]))

    async def test_real_sdk_stream_error_retries_only_before_output(self):
        for error_type, partial, expected in (("overloaded_error", False, 2), ("rate_limit_error", False, 2),
                                               ("invalid_request_error", False, 1), ("overloaded_error", True, 1)):
            with self.subTest(error_type=error_type, partial=partial):
                attempts = []
                async with self.engine(model_provider="anthropic", api_base_url="https://fixture.invalid", network_mode="auto") as engine:
                    library = importlib.import_module(engine.client._client._transport.direct.__class__.__module__.split('.')[0])
                    async def send(transport, request):
                        body = json.loads(request.content)
                        attempts.append(body)
                        if len(attempts) == 1:
                            start = {"type":"message_start","message":{"id":"msg-fixture","type":"message","role":"assistant","content":[],"model":"m","stop_reason":None,"stop_sequence":None,"usage":{"input_tokens":1,"output_tokens":0}}}
                            frames = "event: message_start\ndata: " + json.dumps(start) + "\n\n"
                            if partial:
                                frames += 'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
                                frames += 'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"partial"}}\n\n'
                            frames += "event: error\ndata: " + json.dumps({"type":"error","error":{"type":error_type,"message":"private"}}) + "\n\n"
                            return library.Response(200, headers={"content-type":"text/event-stream","request-id":"req-stream"}, content=frames.encode())
                        return library.Response(200,json={"id":"msg-done","type":"message","role":"assistant","content":[{"type":"text","text":"done"}],"model":"m","stop_reason":"end_turn","stop_sequence":None,"usage":{"input_tokens":1,"output_tokens":1}})
                    with patch.object(library.AsyncHTTPTransport, "handle_async_request", send):
                        result = await engine.run("fixture", sys_print_callback=lambda *_: None)
                    self.assertEqual(len(attempts), expected)
                    self.assertEqual(result.ok, expected == 2)
                    if partial:
                        self.assertEqual(result.to_dict()["diagnostic"]["http_status"], 200)
                        self.assertEqual(result.reason, "stream_interrupted")


if __name__ == "__main__":
    unittest.main()
