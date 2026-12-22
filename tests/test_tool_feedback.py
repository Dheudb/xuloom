"""Cross-turn repairs through the same adapter and executor used by clients."""
import json
from unittest.mock import AsyncMock

from tests.test_model_adapters import AdapterFixture
from tests.test_tool_recovery import RecordTool
from xuloom.models import ToolCall, model_response
from xuloom.protocols.dsml import ToolProtocolError


def call(identity, value, name="record_tool"):
    return ToolCall(identity, name, {"value": value})


def results(request):
    return {b["tool_use_id"]: b for m in request.messages for b in m["content"]
            if isinstance(b, dict) and b.get("type") == "tool_result"}


class ToolFeedbackTests(AdapterFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.tool = RecordTool()

    async def play(self, engine, *steps, resume=False):
        # Isolate the actor script from optional background memory requests.
        engine.session_memory_manager.maybe_extract = AsyncMock()
        engine.memory_extractor.maybe_extract = AsyncMock()
        self.adapter.script = [*steps, model_response(text="done")]
        events = [e async for e in engine.submit_message("" if resume else "Run fixture.", resume=resume,
                                                         sys_print_callback=lambda _: None)]
        self.assertTrue(events[-1]["result"]["ok"], events[-1])
        return [e for e in events if e["type"] == "tool_protocol_stats"]

    async def test_alternating_misses_keep_first_detail_and_pair_every_call(self):
        async with self.engine(extra_tools=[self.tool]) as engine:
            events = await self.play(engine, *[
                model_response(tool_calls=[call(str(i), "a-local-value-" + str(i // 2),
                                                "missing_tool" if i % 2 == 0 else "record_tool")])
                for i in range(4)])
            persisted = [b for m in engine.messages if m.get("_is_tool_result") for b in m["content"]]
            self.assertEqual(len(persisted), 4)
            self.assertIn("missing_tool", persisted[2]["content"])
            await self.play(engine, model_response(tool_calls=[call("new", 1, "missing_tool")]))
        self.assertEqual(self.tool.calls, ["a-local-value-0", "a-local-value-1"])
        self.assertEqual([e["repeated_errors"] for e in events], [0, 0, 1, 0])
        self.assertEqual([e["repairs"] for e in events], [0, 1, 0, 1])
        self.assertNotIn("a-local-value", json.dumps(events))
        self.assertNotIn("missing_tool", json.dumps(events))
        self.assertIn("Repeated", results(self.adapter.requests[3])["2"]["content"])
        final = results(self.adapter.requests[4])
        self.assertEqual(list(final), ["0", "1", "2", "3"])
        self.assertTrue(final["2"]["is_error"])
        self.assertIn("not executed", final["2"]["content"])
        self.assertLess(len(final["2"]["content"]), len(persisted[2]["content"]))
        self.assertIn("missing_tool", final["0"]["content"])
        self.assertNotIn("Repeated", results(self.adapter.requests[-1])["new"]["content"])

    async def test_mixed_batch_valid_sibling_does_not_resolve_or_replay_error(self):
        async with self.engine(extra_tools=[self.tool]) as engine:
            events = await self.play(engine,
                model_response(tool_calls=[call("1", 31), call("2", "once")]),
                model_response(tool_calls=[call("3", 31), call("4", "other")]),
                model_response(tool_calls=[call("5", "fixed")]))
        self.assertEqual(self.tool.calls, ["once", "other", "fixed"])
        self.assertEqual([e["repairs"] for e in events], [0, 0, 1])
        self.assertEqual([e["pre_execution_rejections"] for e in events], [1, 1, 0])
        self.assertEqual([e["repeated_errors"] for e in events], [0, 1, 0])
        self.assertIn("string_type", results(self.adapter.requests[2])["3"]["content"])
        self.assertEqual(list(results(self.adapter.requests[-1])), list("12345"))

    async def test_unrelated_success_and_execution_failure_never_claim_repair(self):
        async with self.engine(extra_tools=[self.tool]) as engine:
            events = await self.play(engine,
                model_response(tool_calls=[call("bad", "wrong", "missing_tool")]),
                model_response(tool_calls=[call("other", "different")]),
                model_response(tool_calls=[call("bad2", "wrong", "missing_tool")]),
                model_response(tool_calls=[ToolCall("missing", "file_read_tool", {"file_path": "nonexistent"})]))
        self.assertEqual(sum(e["repairs"] for e in events), 0)
        self.assertTrue(results(self.adapter.requests[-1])["missing"]["is_error"])
        self.assertIn("Repeated", results(self.adapter.requests[-1])["bad2"]["content"])

    async def test_repairs_survive_session_load_but_not_role_or_permission_change(self):
        async with self.engine(extra_tools=[self.tool]) as engine:
            await self.play(engine, model_response(tool_calls=[call("1", 33)]))
            session = engine.session_id
        async with self.engine(extra_tools=[self.tool]) as engine:
            self.assertTrue(engine.load_session(session))
            resumed = await self.play(engine, model_response(tool_calls=[call("2", 33)]), resume=True)
            engine.agent_role = "other"
            role = await self.play(engine, model_response(tool_calls=[call("3", 33)]), resume=True)
            engine.permission_manager.approval_policy.set_mode("ask")
            permission = await self.play(engine, model_response(tool_calls=[call("4", 33)]), resume=True)
        self.assertEqual([e[0]["repeated_errors"] for e in (resumed, role, permission)], [1, 0, 0])

    async def test_invalid_envelopes_have_separate_categories_and_no_default_execution(self):
        def rejected(code):
            return ToolProtocolError("Fixture: malformed", code=code, tool_name="record_tool", raw_text="do-not-log")
        async with self.engine(extra_tools=[self.tool]) as engine:
            events = await self.play(engine,
                rejected("invalid_json_arguments"), model_response(tool_calls=[call("1", "one")]),
                rejected("unknown_parameter"), model_response(tool_calls=[call("2", "two")]),
                rejected("invalid_json_arguments"), model_response(tool_calls=[call("3", "three")]))
            audit = [m for m in engine.messages if m.get("_origin") == "tool_protocol"]
        self.assertEqual([e["repeated_errors"] for e in events], [0, 0, 0, 0, 1, 0])
        self.assertEqual(self.tool.calls, ["one", "two", "three"])
        self.assertEqual(len(audit), 3)
        self.assertTrue(all("Fixture: malformed" in m["content"] for m in audit))
        self.assertNotIn("do-not-log", json.dumps(events))
        self.assertIn("Repeated", json.dumps(self.adapter.requests[5].messages))
        self.assertEqual(json.dumps(self.adapter.requests[-1].messages).count("Fixture: malformed"), 2)

    async def test_absolute_alias_and_rejection_counts_do_not_depend_on_hint_text(self):
        async with self.engine() as engine:
            events = await self.play(engine,
                model_response(tool_calls=[ToolCall("one", "write_file", {"file_path": "new.txt", "content": "fixture"})]),
                model_response(tool_calls=[ToolCall("two", "write_file", {"invalid": True})]),
                model_response(tool_calls=[ToolCall("three", "Read", {"file_path": "new.txt"})]))
        self.assertEqual([e["alias_hits"] for e in events], [1, 1, 0])
        self.assertEqual([e["raw_errors"] for e in events], [1, 1, 0])
        self.assertEqual([e["protocol_errors"] for e in events], [0, 1, 0])
        self.assertEqual([e["pre_execution_rejections"] for e in events], [0, 1, 0])
        self.assertEqual((self.root / "work/new.txt").read_text(), "fixture")

    async def test_cancellation_then_resume_reuses_feedback_without_replaying_a_sibling(self):
        async with self.engine(extra_tools=[self.tool]) as engine:
            self.adapter.script = [model_response(tool_calls=[call("ok", "once"), call("bad", 12)])]

            async def stop(event):
                if event["type"] == "tool_protocol_error":
                    engine.abort_event.set()
            result = await engine._run_loop("try", event_callback=stop, sys_print_callback=lambda _: None)
            self.assertEqual(result.reason, "cancelled")
            events = await self.play(engine, model_response(tool_calls=[call("fixed", "twice")]), resume=True)
            self.assertEqual(events[0]["restored_repairs"], 1)
            self.assertEqual(events[0]["repairs"], 0)
            self.assertEqual(self.tool.calls, ["once", "twice"])
            self.assertEqual(list(results(self.adapter.requests[-1])), ["ok", "bad", "fixed"])

    async def test_side_chat_blocked_call_cannot_mutate_or_bypass_error_counts(self):
        async with self.engine() as parent:
            await self.play(parent)
        async with self.engine() as engine:
            engine.tool_context["side_chat"] = {"parentSessionId": parent.session_id}
            events = await self.play(engine,
                model_response(tool_calls=[ToolCall("blocked", "NoSuchTool", {"file_path": "blocked", "content": "x"})]))
        self.assertFalse((self.root / "work/blocked").exists())
        self.assertEqual(events[0]["pre_execution_rejections"], 1)
        self.assertEqual(events[0]["protocol_errors"], 1)

    async def test_rejected_parser_name_shows_the_current_signature_and_no_hidden_tools(self):
        async with self.engine(extra_tools=[self.tool]) as engine:
            await self.play(engine, ToolProtocolError("Unknown function", code="unavailable_tool", tool_name="bad"))
        history = json.dumps(self.adapter.requests[-1].messages)
        self.assertIn("record_tool(value", history)
        self.assertIn("Read(file_path)", history)
        self.assertNotIn("spawn_agent(", history)

    async def test_consecutive_identical_diagnostics_shrink_after_correction_only(self):
        async with self.engine(extra_tools=[self.tool]) as engine:
            await self.play(engine, *[model_response(tool_calls=[call(str(i), 42)]) for i in range(4)],
                            model_response(tool_calls=[call("fixed", "once")]))
            self.assertEqual(self.tool.calls, ["once"])
        before = results(self.adapter.requests[-2])
        after = results(self.adapter.requests[-1])
        self.assertTrue(all("string_type" in before[str(i)]["content"] for i in range(4)))
        self.assertEqual(sum("string_type" in after[str(i)]["content"] for i in range(4)), 1)
        self.assertTrue(all(after[str(i)]["is_error"] for i in range(4)))

    async def test_cached_success_does_not_count_as_a_new_correction(self):
        async with self.engine(extra_tools=[self.tool]) as engine:
            events = await self.play(engine,
                model_response(tool_calls=[call("once", "same")]),
                model_response(tool_calls=[call("miss", "same", "missing_tool")]),
                model_response(tool_calls=[call("once", "same")]))
        self.assertEqual(self.tool.calls, ["same"])
        self.assertEqual(sum(e["repairs"] for e in events), 0)

    async def test_stale_history_position_never_overwrites_a_changed_diagnostic(self):
        import copy
        from xuloom.core.tool_feedback import project
        async with self.engine(extra_tools=[self.tool]) as engine:
            await self.play(engine, model_response(tool_calls=[call("a", 42)]),
                            model_response(tool_calls=[call("b", 42)]),
                            model_response(tool_calls=[call("c", "fixed")]))
            changed = copy.deepcopy(engine.messages)
            row = next(i for i, m in enumerate(changed) if m.get("_is_tool_result") and
                       m["content"][0].get("tool_use_id") == "b")
            warning = "Error: updated receipt, inspect saved details"
            changed[row]["content"][0]["content"] = warning
            self.assertEqual(project(engine, changed)[row]["content"][0]["content"], warning)
            self.assertEqual(changed[row]["content"][0]["content"], warning)
