"""Independent audit of the run-metrics boundary and retained protocol feedback."""
import copy
import json
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

try:
    from tests.test_model_adapters import AdapterFixture
    import tests.test_tool_recovery as recovery
except ImportError:
    from tests.test_model_adapters import AdapterFixture
    from tests import test_tool_recovery as recovery

from xuloom.core import tool_feedback
from xuloom.models import ToolCall, model_response
from xuloom.protocols.dsml import ToolProtocolError


class FeedbackBoundaries(AdapterFixture):
    async def play(self, engine, *script, resume=False):
        self.adapter.script = [*script, model_response(text="done")]
        events = [event async for event in engine.submit_message("" if resume else "Use fixture", resume=resume,
                                                                 sys_print_callback=lambda _: None)]
        self.assertTrue(events[-1]["result"]["ok"], events[-1])
        return next(event for event in events if event["type"] == "run_metrics")

    async def test_parser_alias_repair_matches_declared_name_but_counts_original_spelling(self):
        async with self.engine() as engine:
            metrics = await self.play(engine,
                ToolProtocolError("retry", code="invalid_dsml", tool_name="write_file"),
                model_response(tool_calls=[ToolCall("good", "Write", {"file_path": "ok", "content": "yes"})]))
        self.assertEqual((metrics["raw_errors"], metrics["protocol_errors"]), (1, 1))
        self.assertEqual((metrics["alias_hits"], metrics["repairs"]), (1, 1))
        self.assertEqual((self.root / "work/ok").read_text(), "yes")

    async def test_ancestor_permission_change_drops_pending_feedback(self):
        failure = model_response(tool_calls=[ToolCall("a", "Read", {"bad": 42})])
        again = model_response(tool_calls=[ToolCall("b", "Read", {"bad": 42})])
        async with self.engine() as parent, self.engine() as child:
            child.permission_manager.restriction_parent = parent.permission_manager
            await self.play(child, failure)
            parent.permission_manager.always_deny_tools.add("file_read_tool")
            metrics = await self.play(child, again, resume=True)
        self.assertEqual(metrics["repeated_errors"], 0)

    async def test_scope_distinguishes_review_targets_and_side_chat_parents(self):
        async with self.engine() as engine:
            engine.tool_context["review_scope"] = {"root": "here", "head": "old"}
            before = tool_feedback.scope(engine)
            engine.tool_context["review_scope"]["head"] = "new"
            self.assertNotEqual(tool_feedback.scope(engine), before)
            engine.tool_context.pop("review_scope")
            engine.tool_context["side_chat"] = {"parentSessionId": "one"}
            before = tool_feedback.scope(engine)
            engine.tool_context["side_chat"]["parentSessionId"] = "two"
            self.assertNotEqual(tool_feedback.scope(engine), before)

    async def test_discovering_unrelated_tool_preserves_same_task_diagnostics(self):
        async with self.engine() as engine:
            engine.register_tool(recovery.RecordTool(), latent=True)
            metrics = await self.play(engine,
                model_response(tool_calls=[ToolCall("a", "Read", {"bad": 42})]),
                model_response(tool_calls=[ToolCall("search", "ToolSearch", {"query": "record_tool", "activate": ["record_tool"]})]),
                model_response(tool_calls=[ToolCall("b", "Read", {"bad": 42})]))
            self.assertIn("record_tool", engine.activated_tools)
        self.assertEqual(metrics["repeated_errors"], 1)

    async def test_invalid_saved_feedback_cannot_break_recovery_or_corrupt_a_receipt(self):
        async with self.engine() as engine:
            await self.play(engine, model_response(tool_calls=[ToolCall("a", "Read", {"bad": 42})]))
            engine.tool_context["tool_feedback"]["pending"] = [None]
            engine.tool_context["tool_feedback"]["edits"] = [{"position": None}]
            metrics = await self.play(engine, model_response(tool_calls=[ToolCall("b", "Read", {"bad": 42})]), resume=True)
            self.assertEqual(metrics["restored_repairs"], 0)
            self.assertEqual(metrics["protocol_errors"], 1)

    async def test_same_diagnostic_and_position_cannot_substitute_a_different_call_id(self):
        async with self.engine() as engine:
            await self.play(engine, *[model_response(tool_calls=[ToolCall(i, "Read", {"bad": 42})]) for i in ("a", "b")])
            history = copy.deepcopy(engine.messages)
            result = next(m for m in history if m.get("_is_tool_result") and m["content"][0]["tool_use_id"] == "b")
            result["content"][0]["tool_use_id"] = "unrelated"
            self.assertEqual(tool_feedback.project(engine, history), history)

    async def test_trace_excludes_provider_diagnostics_unknown_names_and_model_generated_ids(self):
        records = []
        class Capture:
            def on_start(self, span):
                records.append(span.to_dict())
            def export(self, span):
                records.append(span.to_dict())

        async with self.engine(trace_exporters=(Capture(),)) as engine:
            await self.play(engine,
                model_response(tool_calls=[ToolCall("secret-id", "secret-tool", {"value": "secret-value"})]),
                ToolProtocolError("secret-message", code="unknown_parameter", tool_name="secret-tool"))
            self.assertIn("secret-message", str(engine.messages))
            self.assertIn("secret-id", str(engine.messages))
        self.assertNotIn("secret-", json.dumps(records))


class NativeCacheUsage(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = recovery.RecoveryTests.asyncSetUp
    asyncTearDown = recovery.RecoveryTests.asyncTearDown

    async def test_chat_usage_does_not_charge_cached_input_twice(self):
        async def chunks():
            yield NS(choices=[NS(delta=NS(content="ok"), finish_reason="stop")],
                     usage=NS(prompt_tokens=13, completion_tokens=3, prompt_tokens_details=NS(cached_tokens=8)))
        self.engine.client.chat.completions.create = AsyncMock(return_value=chunks())
        await self.engine._run_loop("hi", event_callback=self.events.append, sys_print_callback=lambda _: None)
        summary = next(event for event in self.events if event["type"] == "run_metrics")
        self.assertEqual((summary["input_tokens"], summary["cache_read_input_tokens"], summary["output_tokens"]), (5, 8, 3))

    async def test_responses_cached_input_keeps_distinct_totals(self):
        from xuloom.context.responses import receive

        class Stream:
            async def __aiter__(self):
                output = [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}]
                yield {"type": "response.completed", "response": {"status": "completed", "output": output,
                       "usage": {"input_tokens": 13, "input_tokens_details": {"cached_tokens": 11}, "output_tokens": 4}}}
            async def close(self):
                pass

        with patch.object(self.engine.client.responses, "create", AsyncMock(return_value=Stream())):
            response, _, _ = await receive(self.engine, system_prompt="", api_messages=[], tools_schema=[], turn_count=1,
                model_name="fixture", max_tokens=128, event_callback=self.events.append)
        self.assertEqual((response.usage.input_tokens, response.usage.cache_read_input_tokens), (2, 11))
