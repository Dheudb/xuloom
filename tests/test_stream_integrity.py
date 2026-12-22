"""Native fragments and adapter receipts share one model-facing identity."""
import asyncio
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
from contextlib import asynccontextmanager

try:
    import tests.test_tool_recovery as recovery
    from tests.test_model_adapters import AdapterFixture
except ImportError:
    from tests import test_tool_recovery as recovery
    from tests.test_model_adapters import AdapterFixture

from xuloom.models import ToolCall, model_response, to_openai_tools
from xuloom.protocols.dsml import ToolProtocolError, decode_tool_text, parse_tool_arguments
from xuloom.protocols.stream_watch import StreamInterrupted


class StreamIntegrityTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = recovery.RecoveryTests.asyncSetUp
    asyncTearDown = recovery.RecoveryTests.asyncTearDown

    async def stream(self, pieces):
        async def chunks():
            for index, identity, name, fragment in pieces:
                delta = NS(tool_calls=[NS(index=index, id=identity, function=NS(name=name, arguments=fragment))])
                yield NS(choices=[NS(delta=delta, finish_reason=None)], usage=None)
            yield NS(choices=[NS(delta=NS(), finish_reason="tool_calls")], usage=NS())
        self.engine.client.chat.completions.create = AsyncMock(return_value=chunks())
        result, entries, _ = await self.engine._receive_model_response(
            system_prompt="", api_messages=[], tools_schema=[], turn_count=1, model_name="fixture",
            max_tokens=128, sys_print_callback=lambda _: None, event_callback=self.events.append)
        receipts = await asyncio.gather(*(entry["task"] for entry in entries))
        self.assertEqual([b.id for b in result.content], [r["tool_use_id"] for r in receipts])
        return result.content

    async def test_interleaved_function_name_is_complete_at_dispatch_and_in_history(self):
        blocks = await self.stream([(0, "first", "rec", ""),
                                    (1, "second", "record_tool", '{"value":"B"}'),
                                    (0, None, "ord_", '{"value":'), (0, None, "tool", '"A"}')])
        self.assertEqual(self.tool.calls, ["A", "B"])
        self.assertEqual([b.name for b in blocks], ["record_tool", "record_tool"])
        self.assertEqual([(e["tool_use_id"], e["tool_name"]) for e in self.events if e["type"] == "tool_scheduled"],
                         [("first", "record_tool"), ("second", "record_tool")])

    async def test_duplicate_id_cannot_dispatch_twice(self):
        with self.assertRaises(ToolProtocolError):
            await self.stream([(0, "same", "record_tool", "{}"), (1, "same", "record_tool", "{}")])
        self.assertEqual(self.tool.calls, [])

    async def test_deltas_cannot_rewrite_an_already_dispatched_call(self):
        with self.assertRaises(StreamInterrupted):
            await self.stream([(0, "a", "record_tool", '{"value":"first"}'), (1, "b", "record_tool", "{}"),
                               (0, "changed", "_other", "{}")])
        self.assertNotIn("DANGEROUS_DEFAULT", self.tool.calls)
        self.assertLessEqual(len(self.tool.calls), 1)

    async def test_cancellation_of_read_siblings_stops_at_next_serial_barrier(self):
        # A failed process poll can cancel its own batch, never a future batch.
        pieces = [(0, "poll", "command_tool", '{"action":"poll","command_id":"unknown"}'),
                  (1, "barrier", "record_tool", '{"value":"barrier"}'),
                  (2, "read", "record_tool", '{"value":"after"}')]
        with patch.object(self.engine, "_is_concurrency_safe", side_effect=lambda name, args: args.get("value") != "barrier"):
            await self.stream(pieces)
        self.assertEqual(self.tool.calls, ["barrier", "after"])

    async def test_responses_invalid_json_keeps_good_calls_and_usage(self):
        from xuloom.context.responses import receive
        class Stream:
            async def __aiter__(self):
                calls = [{"type": "function_call", "name": "record_tool", "arguments": args, "call_id": identity}
                         for identity, args in [("good", '{"value":"safe"}'), ("bad", '{"value":')]]
                yield {"type": "response.completed", "response": {"status": "completed", "output": calls,
                       "usage": {"input_tokens": 13, "output_tokens": 4}}}
            async def close(self):
                pass
        create = AsyncMock(return_value=Stream())
        with patch.object(self.engine.client.responses, "create", create):
            response, _, _ = await receive(self.engine, system_prompt="", api_messages=[], tools_schema=[], turn_count=1,
                model_name="fixture", max_tokens=128, event_callback=self.events.append)
        self.assertEqual(response.usage.input_tokens, 13)
        self.assertEqual([block.id for block in response.content], ["good", "bad"])
        self.assertEqual(response.content[0].input, {"value": "safe"})
        self.assertTrue(response.content[1]._argument_error)
        receipts = await self.engine._execute_tool_batches(response.content, sys_print_callback=lambda _: None)
        self.assertEqual([row["is_error"] for row in receipts], [False, True])
        self.assertEqual(self.tool.calls, ["safe"])

    async def test_legacy_dsml_cannot_expand_a_request_that_omitted_its_tool(self):
        async def chunks():
            text = recovery.dsml("file_path", "sample.txt").replace("record_tool", "file_read_tool")
            yield NS(choices=[NS(delta=NS(content=text), finish_reason="stop")], usage=NS())

        self.engine.client.chat.completions.create = AsyncMock(return_value=chunks())
        with self.assertRaises(ToolProtocolError):
            await self.engine._receive_model_response(system_prompt="", api_messages=[], tools_schema=[], turn_count=1,
                model_name="fixture", max_tokens=128, sys_print_callback=lambda _: None, event_callback=self.events.append)
        self.assertFalse(any(e["type"] == "tool_scheduled" for e in self.events))

    async def test_duplicate_replayed_ids_are_rejected_before_scheduling(self):
        from xuloom.utils.vcr import VCRReplayResponse
        call = {"type": "tool_use", "name": "record_tool", "id": "same", "input": {}}
        replay = VCRReplayResponse({"content": [call, call], "stop_reason": "tool_use"})
        with self.assertRaises(ToolProtocolError):
            await self.engine._replay_vcr_response_events(replay, turn_count=1, event_callback=self.events.append)
        self.assertFalse(any(e["type"] == "tool_scheduled" for e in self.events))

    async def test_dsml_legacy_name_keeps_validated_input_and_single_receipt(self):
        (self.root / "sample.txt").write_text("TEST_CONTENT")
        self.fixture([recovery.dsml("file_path", "sample.txt").replace("record_tool", "file_read_tool"), "DONE"])
        self.assertEqual(await self.run_task(), "DONE")
        self.assertIn("TEST_CONTENT", str(self.requests[1]["messages"]))
        scheduled = [e for e in self.events if e["type"] == "tool_scheduled"]
        self.assertEqual(len(scheduled), 1)
        self.assertEqual(scheduled[0]["tool_name"], "file_read_tool")

    async def anthropic(self, stream, fallback=None):
        messages = NS(stream=stream, create=AsyncMock(return_value=fallback))
        with patch.object(self.engine, "model_provider", "anthropic"), patch.object(
                self.engine, "client", NS(messages=messages)), patch.object(self.engine, "network_mode", "direct"):
            return await self.engine._receive_model_response(system_prompt="", api_messages=[], tools_schema=[],
                turn_count=1, model_name="fixture", max_tokens=128, sys_print_callback=lambda _: None,
                event_callback=self.events.append)

    async def test_anthropic_partial_sdk_object_is_not_a_complete_argument(self):
        # The SDK provides a best-effort parsed object even for partial JSON.
        block = NS(type="tool_use", id="partial", name="record_tool", input={})
        final = NS(content=[block], stop_reason="tool_use", usage=NS())

        async def events():
            yield NS(type="content_block_delta", index=0, delta=NS(type="input_json_delta", partial_json='{"value":'))
            yield NS(type="content_block_stop", index=0, content_block=block)
            yield NS(type="message_stop")

        class Stream:
            current_message_snapshot = final
            get_final_message = AsyncMock(return_value=final)
            __anext__ = events().__anext__

        @asynccontextmanager
        async def stream(**kwargs):
            yield Stream()

        response, entries, _ = await self.anthropic(stream)
        receipt = await entries[0]["task"]
        self.assertEqual(self.tool.calls, [])
        self.assertTrue(receipt["is_error"])
        self.assertTrue(response.content[0]._argument_error)
        self.assertEqual(response.content[0]._raw_arguments, '{"value":')

    async def test_anthropic_non_streaming_retry_rejects_duplicate_ids(self):
        @asynccontextmanager
        async def stream(**kwargs):
            raise ConnectionError("fixture transport unavailable")
            yield

        call = NS(type="tool_use", id="a", name="record_tool", input={})
        with self.assertRaises(ToolProtocolError):
            await self.anthropic(stream, NS(content=[call, call], stop_reason="tool_use", usage=NS()))
        self.assertFalse(any(e["type"] == "tool_scheduled" for e in self.events))

    async def test_anthropic_eof_without_terminal_marker_retains_text(self):
        async def events():
            yield NS(type="content_block_delta", index=0, delta=NS(type="text_delta", text="partial"))

        class Stream:
            get_final_message = AsyncMock(return_value=NS(content=[], stop_reason=None))
            __anext__ = events().__anext__

        @asynccontextmanager
        async def stream(**kwargs):
            yield Stream()

        with self.assertRaises(StreamInterrupted) as raised:
            await self.anthropic(stream)
        self.assertEqual(raised.exception.partial_text, "partial")
        self.assertFalse(any(e["type"] == "model_retry" for e in self.events))

    fixture = recovery.RecoveryTests.fixture
    run_task = recovery.RecoveryTests.run_task


class AdapterIdentityTests(AdapterFixture):
    async def test_duplicate_adapter_ids_rejected_before_effects(self):
        calls = [ToolCall("same", "file_write_tool", {"file_path": name, "content": "bad"}) for name in ("a", "b")]
        self.adapter.script = [model_response(tool_calls=calls), model_response(text="done")]
        async with self.engine() as engine:
            result = await engine.run("test", sys_print_callback=lambda _: None)
        self.assertTrue(result.ok)
        self.assertFalse(any((self.root / "work" / name).exists() for name in ("a", "b")))
        self.assertIn("unique", str(self.adapter.requests[1].messages))

    def test_custom_adapter_non_object_is_never_coerced_to_empty_arguments(self):
        for malformed in ([], 0, False, "", [("value", "ignored")]):
            with self.subTest(malformed=malformed), self.assertRaises(ValueError):
                model_response(tool_calls=[ToolCall("one", "record_tool", malformed)])

    def test_strict_schema_is_opt_in_and_does_not_rewrite_optional_or_custom_fields(self):
        schema = {"type": "object", "properties": {"data": {"type": "string"}}, "required": ["data"]}
        tools = [{"name": "required", "input_schema": schema}, {"name": "optional", "input_schema": {**schema, "required": []}},
                 {"name": "open", "input_schema": {**schema, "additionalProperties": True}}]
        self.assertNotIn("strict", to_openai_tools(tools)[0]["function"])
        required, optional, custom = [item["function"] for item in to_openai_tools(tools, strict=True)]
        self.assertTrue(required["strict"])
        self.assertFalse(required["parameters"]["additionalProperties"])
        self.assertNotIn("additionalProperties", schema)
        self.assertFalse(optional.get("strict"))
        self.assertFalse(custom.get("strict"))

    def test_plain_stream_does_not_rescan_all_prior_output_per_chunk(self):
        from xuloom.protocols import dsml
        gate = dsml.ToolTextFilter()
        with patch.object(dsml, "marker_position", wraps=dsml.marker_position) as checked:
            streamed = "".join(gate.feed("x" * 256) for _ in range(200))
        self.assertEqual(streamed, gate.text)
        self.assertLessEqual(sum(len(call.args[0]) for call in checked.call_args_list), len(streamed) * 2)

    def test_invalid_json_does_not_silently_coerce_or_drop_values(self):
        with self.assertRaises(ToolProtocolError):
            parse_tool_arguments('{"count": 1e309}')
        nested = recovery.dsml("value", '{"name":1,"name":2}').replace('string="true"', 'string="false"')
        with self.assertRaises(ToolProtocolError):
            decode_tool_text(nested, [{"function": {"name": "record_tool", "parameters": {"properties": {"value": {}}}}}])
