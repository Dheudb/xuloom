"""Cross-transport guarantees for interrupted streams and recorded tool calls."""
import asyncio
import json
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
    async def test_adapter_receipt_supplies_only_the_missing_suffix(self):
        async def finish(request):
            await request.emit_text("first")
            return model_response(text="first and last")

        self.adapter.script = [finish]
        async with self.engine() as engine:
            events = [e async for e in engine.submit_message("reply", sys_print_callback=lambda _: None)]
            self.assertEqual([e["text"] for e in events if e["type"] == "text_delta"], ["first", " and last"])
            self.assertEqual(events[-1]["text"], "first and last")

    async def test_changed_or_invalid_adapter_receipt_never_erases_the_stream_or_runs_calls(self):
        from xuloom.models import ToolCall
        write = ToolCall("id", "Write", {"file_path":"unsafe.txt", "content":"unexpected"})
        for receipt in (object(), model_response(text="changed", tool_calls=[write]),
                        model_response(text="prefix", stop_reason="tool_use")):
            async def invalid(request):
                await request.emit_text("prefix")
                return receipt

            self.adapter.script = [invalid, model_response(text="unwanted new request")]
            self.adapter.requests.clear()
            with self.subTest(receipt=receipt):
                async with self.engine() as engine:
                    result = await engine.run("reply", sys_print_callback=lambda _: None)
                    self.assertEqual(result.reason, "stream_interrupted")
                    self.assertEqual(len(self.adapter.requests), 1)
                    self.assertIn("prefix", str(engine.messages))
                    self.assertFalse((self.root/"work"/"unsafe.txt").exists())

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



class TextResumeTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = recovery.RecoveryTests.asyncSetUp
    asyncTearDown = recovery.RecoveryTests.asyncTearDown

    async def simulate(self, batches):
        async def create(**request):
            self.requests.append(request)
            if len(self.requests) > len(batches):
                raise AssertionError("Unexpected model replay")

            async def stream():
                for row in batches[len(self.requests)-1]:
                    if isinstance(row, Exception):
                        raise row
                    delta, finish = row
                    yield NS(choices=[NS(delta=delta, finish_reason=finish)], usage=None)
            return stream()

        def accept(event):
            self.events.append(event)
            self.recorder.accept(event)

        self.engine.client.chat.completions.create = create
        return await self.engine._run_loop("write text", sys_print_callback=lambda *_: None, event_callback=accept)

    @staticmethod
    def operation():
        fn = NS(name="record_tool", arguments='{"value":"unexpected"}')
        return NS(tool_calls=[NS(index=0, id="id", function=fn)])

    async def test_socket_reset_continues_once_from_the_saved_prefix_without_tools(self):
        from xuloom.desktop.turns import conversation_history
        first = "第一句。\n第二"
        batches = [[(NS(content=first), None), ConnectionResetError("socket")],
                   [(NS(content="句。"), "stop")]]
        result = await self.simulate(batches)
        expected = first+"句。"
        self.assertTrue(result.ok, result)
        self.assertEqual(result.text, expected)
        self.assertEqual(len(self.requests), 2)
        self.assertNotIn("tools", self.requests[1])
        self.assertIn("tools", self.requests[0])
        self.assertEqual(self.requests[1]["model"], self.requests[0]["model"])
        self.assertEqual(json.dumps(self.requests[1]["messages"], ensure_ascii=False).count("第二"), 1)
        self.assertEqual("".join(e["text"] for e in self.events if e["type"]=="text_delta"), expected)
        self.assertIn(expected, [self.recorder.record["pendingText"], self.recorder.record["answer"]])
        self.assertTrue(self.engine.load_session(self.engine.session_id))
        self.assertEqual([m["text"] for m in conversation_history(self.engine.messages)], ["write text", expected])

    async def test_second_disconnect_stops_without_replay_or_model_fallback(self):
        self.engine.fallback_model = "no-fallback"
        result = await self.simulate([[(NS(content=t), None), ConnectionResetError("socket")] for t in ["abc", "def"]])
        self.assertEqual(result.reason, "stream_interrupted")
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.recorder.record["pendingText"], "abcdef")
        self.assertFalse(self.tool.calls)

    async def test_resume_cannot_schedule_native_or_text_calls(self):
        for delta, finish in ((self.operation(), "tool_calls"), (NS(content=recovery.dsml()), "stop")):
            self.requests.clear()
            self.events.clear()
            with self.subTest(finish=finish):
                result = await self.simulate([[(NS(content="part"), None), ConnectionResetError("socket")],
                                              [(delta, finish)]])
                self.assertEqual(len(self.requests), 2)
                self.assertEqual(result.reason, "stream_interrupted")
                self.assertFalse(self.tool.calls)
                self.assertFalse(any(e["type"] == "tool_scheduled" for e in self.events))

    async def test_partial_tool_filter_or_pending_marker_does_not_enable_text_recovery(self):
        for delta in (self.operation(), NS(content=recovery.dsml()[:8]), NS(refusal="refusal")):
            self.requests.clear()
            result = await self.simulate([[(NS(content="previous\n"), None), (delta, None),
                                           ConnectionResetError("socket")]])
            self.assertEqual(len(self.requests), 1)
            self.assertEqual(result.reason, "stream_interrupted")
            self.assertFalse(self.tool.calls)

    async def test_resume_rejects_empty_output_and_preserves_first_draft(self):
        result = await self.simulate([[(NS(content="part"), None), ConnectionResetError("socket")],
                                      [(NS(content=""), "stop")]])
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(result.reason, "stream_interrupted")
        self.assertIn("part", str(self.engine.messages))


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

    async def test_length_limited_responses_continue_with_receipt_text_and_usage(self):
        for prefix in ("", "first "):
            self.events.clear()
            output = [dict(type="message", role="assistant", status="incomplete",
                           content=[dict(type="output_text", text="first part")])]
            events = [{"type": "response.output_text.delta", "delta": prefix}] if prefix else []
            response, entries, _ = await self.responses(*events, {"type": "response.incomplete",
                "response": {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
                             "output": output, "usage": {"input_tokens": 23, "output_tokens": 12}}})
            self.assertEqual(response.stop_reason, "max_tokens")
            self.assertEqual(response.content[0].text, "first part")
            self.assertEqual(response.usage.output_tokens, 12)
            self.assertFalse(entries)
            self.assertEqual("".join(e["text"] for e in self.events if e["type"] == "text_delta"), "first part")
            self.assertFalse(getattr(response, "responses_output", None))

    async def test_incomplete_responses_tool_requires_small_step_recovery_not_dispatch(self):
        call = dict(type="function_call", call_id="x", name="record_tool", arguments='{"value":"clipped')
        for reason in ("max_output_tokens", "content_filter"):
            with self.assertRaises(StreamInterrupted) as stopped:
                await self.responses({"type": "response.incomplete", "response": {"status": "incomplete",
                    "incomplete_details": {"reason": reason}, "output": [call], "usage": {"output_tokens": 41}}})
            self.assertEqual(stopped.exception.retry_truncated, reason == "max_output_tokens")
            self.assertEqual(stopped.exception.usage.output_tokens, 41)
            self.assertFalse(any(e["type"] == "tool_scheduled" for e in self.events))

    async def test_responses_receipt_must_not_silently_replace_a_longer_stream(self):
        for item in ("visible", "changed"):
            with self.assertRaises(StreamInterrupted) as stopped:
                await self.responses({"type": "response.output_text.delta", "delta": "visible text"},
                    {"type": "response.completed", "response": {"status": "completed", "output": [
                     dict(type="message", role="assistant", content=[dict(type="output_text", text=item)])]}})
            self.assertEqual(stopped.exception.partial_text, "visible text")
            self.assertFalse(any(e["type"] == "tool_scheduled" for e in self.events))

    async def test_responses_delivers_missing_terminal_suffix_once(self):
        await self.responses({"type": "response.output_text.delta", "delta": "abc"},
            {"type": "response.completed", "response": {"status": "completed", "output": [
                dict(type="message", role="assistant", content=[dict(type="output_text", text="abcdef")])]}})
        self.assertEqual("".join(e["text"] for e in self.events if e["type"] == "text_delta"), "abcdef")

    async def test_partial_tool_identity_and_arguments_survive_until_final_verification(self):
        call = dict(type="function_call", id="item", call_id="c", name="record_tool", arguments='{"value":"a"}')
        added = dict(type="response.output_item.added", output_index=0, item=dict(call, arguments="", status="in_progress"))
        delta = dict(type="response.function_call_arguments.delta", output_index=0, item_id="item", delta='{"value":"a')
        done = dict(type="response.function_call_arguments.done", output_index=0, item_id="item", arguments=call["arguments"])
        message = dict(type="message", role="assistant", content=[dict(type="output_text", text="answer")])
        for receipt in (message, dict(call, call_id="different"), dict(call, id="different"),
                        dict(call, name="Write"), dict(call, arguments='{"value":"abridged"}')):
            with self.subTest(receipt=receipt), self.assertRaises(StreamInterrupted):
                await self.responses(added, delta, done, {"type": "response.completed",
                    "response": {"status": "completed", "output": [receipt]}})
        with self.assertRaises(StreamInterrupted):
            await self.responses(delta, {"type": "response.completed", "response": {"status": "completed",
                "output": [dict(call, arguments='{"value":"b"}')]}})
        self.assertFalse(any(e["type"] == "tool_scheduled" for e in self.events))
        result, _, _ = await self.responses(added, delta, done, {"type": "response.completed",
            "response": {"status": "completed", "output": [call]}})
        self.assertEqual(result.content[0].input, {"value": "a"})

    async def test_block_end_fills_missing_text_once_even_if_the_final_receipt_is_lost(self):
        for events in ([], [dict(type="response.output_text.delta", delta="ab", output_index=1, content_index=0)]):
            self.events.clear()
            with self.assertRaises(StreamInterrupted) as fail:
                await self.responses(*events, dict(type="response.output_text.done", output_index=1,
                    content_index=0, text="abcd"), dict(type="response.output_text.done", output_index=1,
                    content_index=1, text="ef"))
            self.assertEqual(fail.exception.partial_text, "abcdef")
            self.assertEqual("".join(e["text"] for e in self.events if e["type"] == "text_delta"), "abcdef")

    async def test_malformed_receipts_cannot_erase_visible_text_or_authorize_a_write(self):
        call = dict(type="function_call", call_id="c", name="record_tool", arguments="{}")
        message = dict(type="message", role="assistant", content=[dict(type="output_text", text="part")])
        for output in ([], [None], [dict(message, content=[])], [dict(message, status="incomplete"), call],
                       [dict(message, content=None), call],
                       [dict(message, content=[dict(type="refusal", refusal="part")]), call]):
            with self.subTest(output=output):
                with self.assertRaises(StreamInterrupted) as stop:
                    await self.responses(dict(type="response.output_text.delta", delta="part"),
                        dict(type="response.completed", response=dict(status="completed", output=output)))
                self.assertEqual(stop.exception.partial_text, "part")
        self.assertFalse(any(e["type"] == "tool_scheduled" for e in self.events))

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

    async def test_nested_text_receipts_survive_disconnect_without_duplicate_deltas(self):
        first = dict(type="output_text", text="开头🌏")
        last = dict(type="output_text", text="结尾")
        message = dict(type="message", role="assistant", id="m", content=[first, last])
        delta = dict(type="response.output_text.delta", delta="开")
        part = dict(type="response.content_part.done", part=first, item_id="m", output_index=1, content_index=0)
        item = dict(type="response.output_item.done", item=message, output_index=1)
        for events, expected in [
            ([part], "开头🌏"), ([delta, part], "开头🌏"), ([item], "开头🌏结尾"),
            ([delta, item], "开头🌏结尾"), ([delta, part, item, item], "开头🌏结尾"),
        ]:
            with self.subTest(events=events):
                self.events.clear()
                with self.assertRaises(StreamInterrupted) as stop:
                    await self.responses(*events, ConnectionResetError("disconnected"))
                self.assertEqual(stop.exception.partial_text, expected)
                self.assertEqual("".join(e["text"] for e in self.events if e["type"] == "text_delta"), expected)
                self.assertIsNone(self.engine.active_stream)

    async def test_nested_refusal_or_contradiction_never_releases_a_tool(self):
        call = dict(type="function_call", name="record_tool", call_id="f", arguments='{"value":"x"}')
        refusal = dict(type="refusal", refusal="declined")
        block = dict(type="output_text", text="declined")
        message = dict(type="message", role="assistant", content=[block])
        receipt = dict(type="response.completed", response=dict(status="completed", output=[message, call]))
        for event in [
            dict(type="response.content_part.done", part=refusal, output_index=0, content_index=0),
            dict(type="response.output_item.done", item=dict(message, content=[refusal]), output_index=0),
            dict(type="response.output_item.done", item=dict(message, content=[dict(block, text="changed")]), output_index=0),
            dict(type="response.output_item.done", item=dict(message, role="user"), output_index=0),
            dict(type="response.content_part.done", part=None, output_index=0, content_index=0),
        ]:
            self.events.clear()
            with self.subTest(event=event):
                with self.assertRaises(StreamInterrupted):
                    await self.responses(event, receipt)
                self.assertFalse(any(e["type"] == "tool_scheduled" for e in self.events))

    async def test_invalid_final_usage_is_checked_before_scheduling_any_call(self):
        call = dict(type="function_call", name="record_tool", call_id="f", arguments='{"value":"x"}')
        msg = dict(type="message", role="assistant", content=[dict(type="output_text", text="part")])
        for usage in (["bad"], {"output_tokens_details": 1}, {"input_tokens": "many"}):
            self.events.clear()
            with self.subTest(usage=usage):
                with self.assertRaises(StreamInterrupted) as stop:
                    await self.responses(dict(type="response.output_text.delta", delta="part"),
                        dict(type="response.completed", response=dict(status="completed", output=[msg, call], usage=usage)))
                self.assertEqual(stop.exception.partial_text, "part")
                self.assertFalse(any(e["type"] == "tool_scheduled" for e in self.events))

    async def test_invalid_incomplete_receipt_preserves_already_streamed_answer(self):
        for field, value in [("incomplete_details", 1), ("usage", "invalid"),
                             ("output", [dict(type="message", role="assistant", content=42)])]:
            receipt = dict(status="incomplete", incomplete_details=dict(reason="max_output_tokens"))
            receipt[field] = value
            with self.subTest(field=field):
                with self.assertRaises(StreamInterrupted) as stop:
                    await self.responses(dict(type="response.output_text.delta", delta="retained"),
                                         dict(type="response.incomplete", response=receipt))
                self.assertEqual(stop.exception.partial_text, "retained")
                self.assertFalse(any(e["type"] == "tool_scheduled" for e in self.events))

    async def test_receipts_without_indexes_match_the_preceding_indexed_blocks(self):
        blocks = [dict(type="output_text", text=text) for text in ("开头", "结尾")]
        message = dict(type="message", role="assistant", content=blocks)
        for events in [
            [dict(type="response.output_text.delta", output_index=0, content_index=0, delta="开"),
             dict(type="response.output_text.done", text="开头")],
            [dict(type="response.content_part.done", output_index=0, content_index=i, part=block)
             for i, block in enumerate(blocks)],
        ]:
            self.events.clear()
            with self.subTest(events=events):
                await self.responses(*events, dict(type="response.output_item.done", item=message),
                    dict(type="response.completed", response=dict(status="completed", output=[message])))
                self.assertEqual("".join(e["text"] for e in self.events if e["type"] == "text_delta"), "开头结尾")

    async def test_non_string_event_tags_do_not_discard_partial_text(self):
        for malformed in (["message"], {"kind": "message"}):
            for row in [dict(type=malformed), dict(type="message", role="assistant", content=[dict(type=malformed)])]:
                with self.subTest(row=row):
                    with self.assertRaises(StreamInterrupted) as error:
                        await self.responses(dict(type="response.output_text.delta", delta="part"),
                            dict(type="response.completed", response=dict(status="completed", output=[row])))
                    self.assertEqual(error.exception.partial_text, "part")

    async def test_unencodable_text_never_enters_events_or_authorizes_tools(self):
        invalid = "bad\ud800"
        message = dict(type="message", role="assistant", content=[dict(type="output_text", text="part" + invalid)])
        call = dict(type="function_call", name="record_tool", call_id="f", arguments='{"value":"x"}')
        for item in [dict(type="response.output_text.delta", delta=invalid),
                     dict(type="response.content_part.done", part=message["content"][0]),
                     dict(type="response.completed", response=dict(status="completed", output=[message, call]))]:
            self.events.clear()
            with self.subTest(kind=item["type"]):
                with self.assertRaises(StreamInterrupted) as error:
                    await self.responses(dict(type="response.output_text.delta", delta="part"), item)
                self.assertEqual(error.exception.partial_text, "part")
                self.assertEqual("".join(e["text"] for e in self.events if e["type"] == "text_delta"), "part")
                self.assertFalse(any(e["type"] == "tool_scheduled" for e in self.events))

    async def test_consecutive_message_receipts_use_their_own_prefix_with_or_without_indexes(self):
        for indexes in (False, True):
            for ids in (False, True):
                self.events.clear()
                output, events = [], []
                for number, value in enumerate(("前半", "后半", "后半")):
                    item = dict(type="message", id=f"m{number}", role="assistant",
                                content=[dict(type="output_text", text=value)])
                    output.append(item)
                    events.append(dict(type="response.output_text.delta", delta=value[:1],
                                       **({"item_id": item["id"]} if ids else {})))
                    done = dict(type="response.output_item.done", item=item,
                                **({"output_index": number} if indexes else {}))
                    events.extend([done, done])
                with self.subTest(indexes=indexes, ids=ids):
                    await self.responses(*events, dict(type="response.completed",
                                                       response=dict(status="completed", output=output)))
                    self.assertEqual("".join(e["text"] for e in self.events if e["type"] == "text_delta"), "前半后半后半")

    async def test_repeated_unindexed_message_receipts_do_not_publish_twice(self):
        message = dict(type="message", role="assistant", content=[dict(type="output_text", text="answer")])
        done = dict(type="response.output_item.done", item=message)
        await self.responses(done, done, dict(type="response.completed",
                                             response=dict(status="completed", output=[message])))
        self.assertEqual([e["text"] for e in self.events if e["type"] == "text_delta"], ["answer"])

    async def test_message_receipt_cannot_reassign_an_existing_item_or_index(self):
        block = dict(type="output_text", text="part")
        call = dict(type="function_call", name="record_tool", call_id="f", arguments="{}")
        for i, identity in ((1, "m0"), (0, "m1")):
            message = dict(type="message", role="assistant", id=identity, content=[block])
            with self.subTest(index=i, identity=identity):
                with self.assertRaises(StreamInterrupted):
                    await self.responses(
                        dict(type="response.output_text.delta", output_index=0, item_id="m0", delta="part"),
                        dict(type="response.output_item.done", output_index=i, item=message),
                        dict(type="response.completed", response=dict(status="completed", output=[message, call])))
                self.assertFalse(any(e["type"] == "tool_scheduled" for e in self.events))

    async def test_unconfirmed_native_call_is_not_executable(self):
        call = dict(type="function_call", name="record_tool", call_id="f", arguments="{}")
        done = {"type": "response.output_item.done", "item": call}
        for changed in (dict(call, status="incomplete"), dict(call, arguments='{"value":"changed"}')):
            with self.subTest(changed=changed), self.assertRaises(StreamInterrupted):
                await self.responses(done, {"type": "response.completed", "response": {"status": "completed", "output": [changed]}})
        self.assertFalse(any(e["type"] == "tool_scheduled" for e in self.events))

    async def test_abort_during_open_owns_the_returned_stream(self):
        from xuloom.core.model_stream import AbortRequestedError
        for native in (False, True):
            closed = AsyncMock()
            async def create(**kwargs):
                self.engine.abort_event.set()
                return NS(close=closed)

            provider = self.engine.client.responses if native else self.engine.client.chat.completions
            with self.subTest(native=native), patch.object(provider, "create", create):
                self.engine.abort_event.clear()
                args = dict(system_prompt="", api_messages=[], tools_schema=[], turn_count=1,
                            model_name="fixture", max_tokens=128, event_callback=self.events.append)
                with self.assertRaises(AbortRequestedError):
                    await (receive(self.engine, **args) if native else self.engine._receive_model_response(**args))
                self.assertIsNone(self.engine.active_stream)
                closed.assert_awaited_once()

    async def test_user_stop_cannot_stall_or_double_close_a_chat_stream(self):
        ready, release = asyncio.Event(), asyncio.Event()
        closes = []

        class Stream:
            def __aiter__(self):
                return self

            async def __anext__(self):
                ready.set()
                await release.wait()
                raise StopAsyncIteration

            async def close(self):
                closes.append(True)
                await release.wait()

        with patch.object(self.engine.client.chat.completions, "create", AsyncMock(return_value=Stream())), \
                patch("xuloom.protocols.stream_watch.stream_limits", return_value=(4, 4, .05)):
            run = asyncio.create_task(self.engine.run("respond", sys_print_callback=lambda _: None))
            stopping = []
            try:
                await asyncio.wait_for(ready.wait(), 4)
                stopping = [asyncio.create_task(self.engine.request_abort()) for _ in range(3)]
                _, pending = await asyncio.wait([run, *stopping], timeout=2)
                self.assertFalse(pending)
                self.assertEqual(closes, [True])
                self.assertFalse(self.engine.has_active_turn())
                self.assertEqual(run.result().reason, "cancelled")
            finally:
                release.set()
                await asyncio.gather(run, *stopping, return_exceptions=True)

    async def test_provider_cancelling_its_close_does_not_discard_a_completed_message(self):
        class Stream:
            async def __aiter__(self):
                output = [dict(type="message", role="assistant", content=[dict(type="output_text", text="done")])]
                yield dict(type="response.completed", response=dict(status="completed", output=output))

            async def close(self):
                raise asyncio.CancelledError("provider already closed")

        with patch.object(self.engine.client.responses, "create", AsyncMock(return_value=Stream())):
            result, _, _ = await receive(self.engine, system_prompt="", api_messages=[], tools_schema=[],
                                         turn_count=1, model_name="fixture", max_tokens=128)
            self.assertEqual(result.content[0].text, "done")

    async def test_consumer_cancellation_during_cleanup_still_reaches_the_owner(self):
        entered, settled = asyncio.Event(), asyncio.Event()

        class Stream:
            async def __aiter__(self):
                output = [dict(type="message", role="assistant", content=[dict(type="output_text", text="done")])]
                yield dict(type="response.completed", response=dict(status="completed", output=output))

            async def close(self):
                entered.set()
                try:
                    await asyncio.Future()
                finally:
                    settled.set()

        with patch.object(self.engine.client.responses, "create", AsyncMock(return_value=Stream())):
            run = asyncio.create_task(receive(self.engine, system_prompt="", api_messages=[], tools_schema=[],
                                              turn_count=1, model_name="fixture", max_tokens=128))
            await asyncio.wait_for(entered.wait(), 3)
            run.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await run
            self.assertTrue(settled.is_set())
            self.assertIsNone(self.engine.active_stream)

    async def test_stalled_close_cannot_hold_completed_chat_or_responses_hostage(self):
        for native in (False, True):
            closed = asyncio.Event()

            class Stream:
                async def __aiter__(self):
                    if native:
                        output = [dict(type="message", role="assistant", content=[dict(type="output_text", text="saved")])]
                        yield dict(type="response.completed", response=dict(status="completed", output=output))
                    else:
                        yield NS(choices=[NS(delta=NS(content="saved"), finish_reason="stop")], usage=NS())

                async def close(self):
                    try:
                        await asyncio.Event().wait()
                    finally:
                        closed.set()

            provider = self.engine.client.responses if native else self.engine.client.chat.completions
            with self.subTest(native=native), patch.object(provider, "create", AsyncMock(return_value=Stream())), \
                    patch("xuloom.protocols.stream_watch.stream_limits", return_value=(2, 2, .05)):
                args = dict(system_prompt="", api_messages=[], tools_schema=[], turn_count=1,
                            model_name="fixture", max_tokens=128, event_callback=self.events.append)
                request = receive(self.engine, **args) if native else self.engine._receive_model_response(**args)
                result, _, _ = await asyncio.wait_for(request, 1)
                self.assertEqual(result.content[0].text, "saved")
                self.assertTrue(closed.is_set())
                self.assertIsNone(self.engine.active_stream)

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

    async def test_sdk_network_error_on_usage_trailer_preserves_terminal_text(self):
        import openai

        calls = []

        async def serve(reader, writer):
            try:
                headers = await reader.readuntil(b"\r\n\r\n")
                for line in headers.splitlines():
                    if line.lower().startswith(b"content-length:"):
                        await reader.readexactly(int(line.partition(b":")[2]))
                calls.append(True)
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n")
                data = b'data: {"choices":[{"index":0,"delta":{"content":"kept"},"finish_reason":"stop"}]}\n\n'
                writer.write(b"%x\r\n" % len(data) + data + b"\r\n")
                await writer.drain()
                # Omit the final HTTP chunk to exercise the SDK's connection-error wrapper.
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        async with server, openai.AsyncOpenAI(api_key="fixture", max_retries=0, timeout=5,
                base_url=f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1") as client:
            with patch.object(self.engine, "client", client):
                result, entries, _ = await self.engine._receive_model_response(system_prompt="", api_messages=[],
                    tools_schema=[], turn_count=1, model_name="fixture", max_tokens=128,
                    event_callback=self.events.append, sys_print_callback=lambda _: None)
                self.assertEqual(result.content[0].text, "kept")
                self.assertEqual(entries, [])
                self.assertEqual(calls, [True])

    async def test_connection_reset_after_finish_keeps_complete_answer_and_single_tool(self):
        import httpx
        for reason in ("stop", "tool_calls", "length", "content_filter", None):
            async def chunks():
                delta = NS(content="complete") if reason == "stop" else NS(
                    tool_calls=[NS(index=0, id="a", function=NS(name="record_tool", arguments='{"value":"ok"}'))])
                yield NS(choices=[NS(delta=delta, finish_reason=None)], usage=None)
                if reason:
                    yield NS(choices=[NS(delta=NS(), finish_reason=reason)], usage=None)
                raise httpx.RemoteProtocolError("peer closed before optional usage")

            with self.subTest(reason=reason):
                self.tool.calls.clear()
                create = self.engine.client.chat.completions.create = AsyncMock(return_value=chunks())
                request = self.engine._receive_model_response(system_prompt="", api_messages=[], tools_schema=[],
                    turn_count=1, model_name="fixture", max_tokens=128, event_callback=self.events.append,
                    sys_print_callback=lambda _: None)
                if reason in ("stop", "tool_calls"):
                    result, entries, _ = await request
                    await asyncio.gather(*(e["task"] for e in entries))
                    if reason == "stop":
                        self.assertEqual(result.content[0].text, "complete")
                else:
                    with self.assertRaises(StreamInterrupted) as interrupted:
                        await request
                    self.assertEqual(interrupted.exception.retry_truncated, reason == "length")
                self.assertEqual(self.tool.calls, ["ok"] if reason == "tool_calls" else [])
                create.assert_awaited_once()
                self.assertIsNone(self.engine.active_stream)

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
