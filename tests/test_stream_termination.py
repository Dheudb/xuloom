"""Cross-transport guarantees for interrupted streams and recorded tool calls."""
import asyncio
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

try:
    import tests.test_tool_recovery as recovery
    from tests.test_model_adapters import AdapterFixture
except ImportError:
    from tests import test_tool_recovery as recovery
    from tests.test_model_adapters import AdapterFixture

from xuloom.context.responses import receive
from xuloom.models import model_response
from xuloom.protocols.dsml import ToolProtocolError
from xuloom.protocols.stream_watch import StreamInterrupted
from xuloom.testing.models import response_from_record
from xuloom.utils.vcr import VCRReplayResponse


class AdapterInterruptions(AdapterFixture):
    async def test_partial_answer_prevents_fallback(self):
        class Busy(Exception):
            status_code = 503

        async def disconnect(request):
            await request.emit_text("first ")
            await request.emit_text("fragment")
            raise Busy("connection lost")

        self.adapter.script = [disconnect, model_response(text="unwanted fallback")]
        async with self.engine(fallback_model="backup") as engine:
            result = await engine.run("hi", sys_print_callback=lambda _: None)
            self.assertEqual(len(self.adapter.requests), 1)
            self.assertEqual(result.reason, "stream_interrupted")
            self.assertIn("first fragment", str(engine.messages))

    async def test_mismatched_adapter_termination_cannot_schedule(self):
        call = NS(type="tool_use", id="call", name="Write", input={})
        self.adapter.script = [NS(content=[call], stop_reason="end_turn"), NS(content=[], stop_reason="tool_use")]
        events = []
        async with self.engine() as engine:
            for _ in range(2):
                with self.assertRaises(ToolProtocolError):
                    await engine._receive_adapter_response(self.adapter, system_prompt="", api_messages=[], tools_schema=[],
                        turn_count=1, model_name="m", max_tokens=128, event_callback=events.append)
        self.assertFalse(any(e["type"] == "tool_scheduled" for e in events))


class TerminalReceipts(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = recovery.RecoveryTests.asyncSetUp
    asyncTearDown = recovery.RecoveryTests.asyncTearDown

    async def responses(self, *events, close_error=False):
        class Stream:
            async def __aiter__(self):
                for event in events:
                    if isinstance(event, Exception):
                        raise event
                    yield event

            async def close(self):
                if close_error:
                    raise ConnectionError("cleanup")

        with patch.object(self.engine.client.responses, "create", AsyncMock(return_value=Stream())):
            return await receive(self.engine, system_prompt="", api_messages=[], tools_schema=[],
                turn_count=1, model_name="fixture", max_tokens=128, event_callback=self.events.append)

    async def test_partial_native_content_survives_transport_failure(self):
        delta = {"type": "response.output_text.delta", "delta": "partial"}
        for suffix in ([], [ConnectionError("network")], [{"type": "response.incomplete"}], [{"type": "response.failed"}]):
            with self.subTest(suffix=suffix):
                with self.assertRaises(StreamInterrupted) as interrupted:
                    await self.responses(delta, *suffix)
                self.assertEqual(interrupted.exception.partial_text, "partial")
                self.assertIsNone(self.engine.active_stream)

    async def test_incomplete_native_receipt_preserves_unsent_text_but_never_runs_tools(self):
        output = [dict(type="message", role="assistant", content=[{"type": "output_text", "text": "retained"}]),
                  dict(type="function_call", name="record_tool", call_id="f", arguments="{}")]
        with self.assertRaises(StreamInterrupted) as interrupted:
            await self.responses({"type": "response.incomplete", "response": {"status": "incomplete", "output": output}})
        self.assertEqual(interrupted.exception.partial_text, "retained")
        self.assertFalse(any(e["type"] == "tool_scheduled" for e in self.events))

    async def test_unconfirmed_native_call_is_not_executable(self):
        call = dict(type="function_call", name="record_tool", call_id="f", arguments="{}")
        done = {"type": "response.output_item.done", "item": call}
        for changed in (dict(call, status="incomplete"), dict(call, arguments='{"value":"changed"}')):
            with self.subTest(changed=changed), self.assertRaises(StreamInterrupted):
                await self.responses(done, {"type": "response.completed", "response": {"status": "completed", "output": [changed]}})
        self.assertFalse(any(e["type"] == "tool_scheduled" for e in self.events))

    async def test_cleanup_failure_cannot_discard_completed_native_answer(self):
        output = [dict(type="message", role="assistant", content=[{"type": "output_text", "text": "ok"}])]
        result, _, _ = await self.responses({"type": "response.completed", "response": {"status": "completed", "output": output}},
                                             close_error=True)
        self.assertEqual(result.content[0].text, "ok")

    async def chat(self, pieces, finish):
        async def chunks():
            for index, identity, name, arguments in pieces:
                delta = NS(tool_calls=[NS(index=index, id=identity, function=NS(name=name, arguments=arguments))])
                yield NS(choices=[NS(delta=delta, finish_reason=None)], usage=None)
            yield NS(choices=[NS(delta=NS(), finish_reason=finish)], usage=NS())
        self.engine.client.chat.completions.create = AsyncMock(return_value=chunks())
        _, entries, _ = await self.engine._receive_model_response(system_prompt="", api_messages=[], tools_schema=[],
            turn_count=1, model_name="fixture", max_tokens=128, event_callback=self.events.append, sys_print_callback=lambda _: None)
        return await asyncio.gather(*(e["task"] for e in entries))

    async def test_ambiguous_name_prefix_does_not_commit_early(self):
        other = recovery.RecordTool()
        other.name = "record_tool_extra"
        self.engine.available_tools[other.name] = other
        receipts = await self.chat([(0, "a", "record_tool", '{"value":"A"}'), (1, "b", "record_tool", '{"value":"B"}'),
                                    (0, None, "_extra", "")], "tool_calls")
        self.assertEqual([r["tool_use_id"] for r in receipts], ["a", "b"])
        self.assertEqual(other.calls, ["A"])
        self.assertEqual(self.tool.calls, ["B"])

    async def test_filtered_or_truncated_native_calls_are_not_dispatched(self):
        for reason in ("content_filter", "length"):
            with self.subTest(reason=reason), self.assertRaises(StreamInterrupted):
                await self.chat([(0, "a", "record_tool", "{}")], reason)
        self.assertEqual(self.tool.calls, [])

    async def test_missing_replay_arguments_cannot_turn_into_default_arguments(self):
        record = {"content": [{"type": "tool_use", "name": "record_tool", "id": "x"}], "stop_reason": "tool_use"}
        with self.assertRaises(ToolProtocolError):
            await self.engine._replay_vcr_response_events(VCRReplayResponse(record), turn_count=1, event_callback=self.events.append)
        with self.assertRaises(ToolProtocolError):
            response_from_record(record)

    async def test_replay_preserves_rejection_and_successful_sibling(self):
        first = dict(type="tool_use", name="record_tool", id="good", input={"value": "ok"})
        second = dict(first, id="bad", input={}, _argument_error="invalid JSON", _raw_arguments='{"value":')
        record = dict(content=[first, second], stop_reason="tool_use")
        for replay in (response_from_record(record), VCRReplayResponse(record)):
            self.tool.calls.clear()
            receipts = await self.engine._execute_tool_batches(replay.content, sys_print_callback=lambda _: None)
            self.assertEqual([r["is_error"] for r in receipts], [False, True])
            self.assertEqual(self.tool.calls, ["ok"])
