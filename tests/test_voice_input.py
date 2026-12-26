"""Voice input stays outside the model loop and uses bounded local fake transports."""
import asyncio
import base64
import json
import os
import uuid
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

import httpx

from xuloom.voice_input.gate import VoiceGate, _GATES, before_tool, close
from xuloom.voice_input.plugin import _begin, _end, _transcribe, register
from xuloom.voice_input.transcribe import decode_audio, endpoint, local_url, transcribe


def wav_bytes():
    value = bytearray(44)
    value[:4] = b"RIFF"
    value[8:12] = b"WAVE"
    return bytes(value)


def engine(provider="openai", network="direct"):
    return SimpleNamespace(
        model_provider=provider,
        api_base_url="http://model.test/v1",
        client=SimpleNamespace(base_url="http://model.test/v1"),
        tool_context={"model_client_options": lambda: {"api_key": "fixture-key", "network_mode": network}},
    )


class VoiceGateTests(IsolatedAsyncioTestCase):
    async def test_only_the_current_recording_can_release_a_waiter(self):
        current = VoiceGate()
        first, stale = str(uuid.uuid4()), str(uuid.uuid4())
        current.begin(first, asyncio.Event())
        waiting = asyncio.create_task(current.wait())
        await asyncio.sleep(0)
        self.assertFalse(waiting.done())
        self.assertTrue(current.end(stale)["holding"])
        self.assertFalse(waiting.done())
        self.assertFalse(current.end(first)["holding"])
        await asyncio.wait_for(waiting, 1)

    async def test_an_old_waiter_cannot_release_a_new_recording(self):
        current = VoiceGate()
        first, second = str(uuid.uuid4()), str(uuid.uuid4())
        stopped_first, stopped_second = asyncio.Event(), asyncio.Event()
        current.begin(first, stopped_first)
        waiting = asyncio.create_task(current.wait())
        await asyncio.sleep(0)
        current.end(first)
        current.begin(second, stopped_second)
        stopped_first.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        self.assertEqual(current.identity, second)
        self.assertFalse(waiting.done())
        current.end(str(uuid.uuid4()))
        self.assertEqual(current.identity, second)
        current.end(second)
        await asyncio.wait_for(waiting, 1)

    async def test_transcription_can_renew_only_its_own_recording(self):
        now = [20.0]
        current = VoiceGate(clock=lambda: now[0])
        first, stale = str(uuid.uuid4()), str(uuid.uuid4())
        current.begin(first, asyncio.Event())
        now[0] = 50.0
        self.assertEqual(current.deadline, 80.0)
        current.renew(stale)
        self.assertEqual(current.deadline, 80.0)
        self.assertTrue(current.renew(first)["holding"])
        self.assertEqual(current.deadline, 110.0)
        now[0] = 60.0
        current.begin(stale, asyncio.Event())
        current.renew(first)
        self.assertEqual(current.deadline, 120.0)
        self.assertEqual(current.identity, stale)
        current.end(stale)

    async def test_timeout_and_abort_both_release_tool_dispatch(self):
        timed = VoiceGate(timeout=0)
        timed.begin(str(uuid.uuid4()), asyncio.Event())
        await asyncio.wait_for(timed.wait(), 1)
        self.assertIsNone(timed.identity)

        stopped = asyncio.Event()
        aborted = VoiceGate()
        aborted.begin(str(uuid.uuid4()), stopped)
        waiting = asyncio.create_task(aborted.wait())
        await asyncio.sleep(0)
        stopped.set()
        await asyncio.wait_for(waiting, 1)
        self.assertIsNone(aborted.identity)

    async def test_expiry_detaches_even_if_no_tool_waits(self):
        owner = Mock()
        current = VoiceGate(timeout=0)
        current.begin(str(uuid.uuid4()), asyncio.Event())
        current.attach(owner)
        await asyncio.wait_for(current.released.wait(), 1)
        owner.remove_hook.assert_called_once_with(owner.add_hook.return_value)
        self.assertIsNone(current.owner)

    async def test_invalid_identity_is_rejected(self):
        current = VoiceGate()
        for value in (None, "", "not-a-uuid", 42):
            with self.assertRaisesRegex(ValueError, "Invalid voice input ID"):
                current.begin(value, asyncio.Event())

    async def test_session_close_releases_and_removes_the_gate(self):
        session = "voice-close-" + uuid.uuid4().hex
        current = VoiceGate()
        _GATES[session] = current
        identity = str(uuid.uuid4())
        current.begin(identity, asyncio.Event())
        waiting = asyncio.create_task(before_tool({"session_id": session}))
        await asyncio.sleep(0)
        close({"session_id": session})
        await asyncio.wait_for(waiting, 1)
        self.assertNotIn(session, _GATES)


class VoiceAudioTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.environment = patch.dict(os.environ, {}, clear=False)
        self.environment.start()
        for name in ("XULOOM_VOICE_BACKEND", "XULOOM_VOICE_LOCAL_URL", "XULOOM_VOICE_MODEL"):
            os.environ.pop(name, None)

    def tearDown(self):
        self.environment.stop()

    def test_audio_validation_is_bounded(self):
        encoded = base64.b64encode(wav_bytes()).decode()
        self.assertEqual(decode_audio(encoded), wav_bytes())
        for value in (None, 42, "", "not base64", base64.b64encode(b"not-wave").decode()):
            with self.assertRaises(ValueError):
                decode_audio(value)
        with self.assertRaisesRegex(ValueError, "大小限制"):
            decode_audio("A" * 4_000_004)

    def test_local_url_must_stay_on_unauthenticated_loopback_http(self):
        for value in ("https://127.0.0.1:8178/inference", "http://example.test/inference",
                      "http://key@127.0.0.1:8178/inference", "http://127.0.0.1:8178/inference?key=secret"):
            os.environ["XULOOM_VOICE_LOCAL_URL"] = value
            with self.assertRaises(ValueError):
                local_url()
        os.environ["XULOOM_VOICE_LOCAL_URL"] = "http://localhost:8178/inference"
        self.assertEqual(local_url(), "http://localhost:8178/inference")

    def test_auto_backend_and_invalid_selection(self):
        self.assertEqual(endpoint(engine("anthropic"))[0], "local")
        self.assertEqual(endpoint(engine("openai"))[0], "provider")
        os.environ["XULOOM_VOICE_BACKEND"] = "invalid"
        with self.assertRaisesRegex(ValueError, "auto、provider 或 local"):
            endpoint(engine())

    async def transcribe_with(self, owner, handler, audio=None, lang="zh"):
        clients = []

        real_client = httpx.AsyncClient

        def factory(**kwargs):
            client = real_client(transport=httpx.MockTransport(handler), **kwargs)
            clients.append(client)
            return client

        with patch("xuloom.voice_input.transcribe.httpx.AsyncClient", side_effect=factory):
            text = await transcribe(owner, audio or wav_bytes(), lang=lang)
        return text, clients

    async def test_provider_request_uses_current_connection_and_multipart_wav(self):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(200, json={"text": "  最终指令  "})

        text, clients = await self.transcribe_with(engine(), respond)
        self.assertEqual(text, "最终指令")
        request = requests[0]
        self.assertEqual(str(request.url), "http://model.test/v1/audio/transcriptions")
        self.assertEqual(request.headers["Authorization"], "Bearer fixture-key")
        self.assertIn("multipart/form-data", request.headers["Content-Type"])
        body = request.content
        self.assertIn(b'name="model"', body)
        self.assertIn(b"whisper-1", body)
        self.assertIn(b'name="language"', body)
        self.assertIn(b"zh", body)
        self.assertIn(b"RIFF", body)
        self.assertIn(b"WAVE", body)
        self.assertFalse(clients[0].follow_redirects)
        self.assertFalse(clients[0].trust_env)

    async def test_anthropic_auto_uses_loopback_without_model_key_or_proxy(self):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(200, content=json.dumps({"text": "local"}).encode())

        text, clients = await self.transcribe_with(engine("anthropic", network="system"), respond, lang="en")
        self.assertEqual(text, "local")
        self.assertEqual(str(requests[0].url), "http://127.0.0.1:8178/inference")
        self.assertNotIn("Authorization", requests[0].headers)
        self.assertNotIn(b'name="model"', requests[0].content)
        self.assertFalse(clients[0].trust_env)

    async def test_http_error_does_not_echo_service_secrets(self):
        def respond(request):
            return httpx.Response(401, text="provider-secret-response")

        with self.assertRaises(ValueError) as raised:
            await self.transcribe_with(engine(), respond)
        self.assertIn("HTTP 401", str(raised.exception))
        self.assertNotIn("provider-secret-response", str(raised.exception))

    async def test_redirect_is_not_followed(self):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(302, headers={"Location": "http://other.test/audio"}, text="redirect-secret")

        with self.assertRaises(ValueError):
            await self.transcribe_with(engine(), respond)
        self.assertEqual(len(requests), 1)

    async def test_invalid_json_and_blank_markers_are_safe(self):
        with self.assertRaisesRegex(ValueError, "有效 JSON"):
            await self.transcribe_with(engine(), lambda request: httpx.Response(200, text="not-json"))
        text, _ = await self.transcribe_with(engine(), lambda request: httpx.Response(200, json={"text": "[BLANK_AUDIO]"}))
        self.assertEqual(text, "")

    async def test_rpc_and_tool_hook_share_the_session_gate(self):
        session = "voice-rpc-" + uuid.uuid4().hex
        identity = str(uuid.uuid4())
        owner = SimpleNamespace(session_id=session, abort_event=asyncio.Event(), add_hook=Mock(), remove_hook=Mock())
        context = SimpleNamespace(engine=lambda: asyncio.sleep(0, result=owner))
        self.assertEqual((await _begin({"id": identity}, context))["holding"], True)
        waiting = asyncio.create_task(before_tool({"session_id": session}))
        await asyncio.sleep(0)
        self.assertFalse(waiting.done())
        owner.add_hook.assert_called_once_with("BeforeToolUse", before_tool)
        self.assertEqual((await _end({"id": identity}, context))["holding"], False)
        owner.remove_hook.assert_called_once_with(owner.add_hook.return_value)
        await asyncio.wait_for(waiting, 1)

        with patch("xuloom.voice_input.plugin.transcribe", new=AsyncMock(return_value="voice text")) as recognize:
            result = await _transcribe({"audio": base64.b64encode(wav_bytes()).decode(), "language": "zh"}, context)
        self.assertEqual(result, {"text": "voice text"})
        recognize.assert_awaited_once()
        close({"session_id": session})

    async def test_transcribe_renews_the_current_gate_before_network_io(self):
        session = "voice-renew-" + uuid.uuid4().hex
        identity = str(uuid.uuid4())
        owner = SimpleNamespace(session_id=session, abort_event=asyncio.Event())
        context = SimpleNamespace(engine=lambda: asyncio.sleep(0, result=owner))
        current = _GATES.setdefault(session, VoiceGate())
        current.begin(identity, owner.abort_event)
        current.deadline -= 30
        previous = current.deadline

        async def recognize(*_args, **_kwargs):
            self.assertEqual(current.identity, identity)
            self.assertGreater(current.deadline, previous + 25)
            return "voice text"

        with patch("xuloom.voice_input.plugin.transcribe", new=recognize):
            result = await _transcribe({"id": identity, "audio": base64.b64encode(wav_bytes()).decode()}, context)
        self.assertEqual(result, {"text": "voice text"})
        close({"session_id": session})

    async def test_plugin_uses_public_registration_surface(self):
        from xuloom.plugins import PluginAPI
        api = PluginAPI("voice-input")
        register(api)
        self.assertEqual({event for event, *_ in api.hooks}, {"SessionEnd"})
        self.assertEqual(set(api.rpc_methods), {"voice.begin", "voice.end", "voice.transcribe"})
