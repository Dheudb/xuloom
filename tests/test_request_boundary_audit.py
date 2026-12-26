"""The same saved transcript must have the same authority on every wire route."""
import copy
import json
from unittest.mock import patch

from tests.test_model_adapters import AdapterFixture
from xuloom.context.responses import inputs
from xuloom.core.messages import create_assistant_message, create_tool_result_message
from xuloom.core.model_inputs import UnsupportedInput
from xuloom.models import model_response


def exchange(owner, receipt_owner, value):
    call = {"type": "tool_use", "id": "reused", "name": "file_read_tool", "input": {"file_path": owner}}
    result = {"type": "tool_result", "tool_use_id": "reused", "content": value}
    return [create_assistant_message([call], msg_uuid=owner),
            create_tool_result_message([result], source_assistant_uuid=receipt_owner)]


class RequestBoundaryAuditTests(AdapterFixture):
    async def test_foreign_receipt_with_reused_call_id_is_never_sent(self):
        async with self.engine() as engine:
            bad = exchange("a", "a", "first") + exchange("b", "a", "stale")
            before = copy.deepcopy(bad)
            for transport in (engine._clean_roles_for_api,
                              lambda messages: engine._clean_roles_for_openai_api(messages, ""),
                              lambda messages: inputs(engine, messages)):
                with self.subTest(transport=transport):
                    with self.assertRaises(UnsupportedInput):
                        transport(bad)
            self.assertEqual(before, bad)
            good = exchange("a", "a", "first") + exchange("b", None, "legacy")
            wires = engine._clean_roles_for_openai_api(good, "")
            self.assertEqual([r["content"] for r in wires if r["role"] == "tool"], ["first", "legacy"])

    async def test_plan_guidance_keeps_literal_paths_and_omits_disabled_actions(self):
        async with self.engine(disabled_tools={"ask_user_question_tool"}) as engine:
            engine.set_mode("plan")
            engine._get_anthropic_tools_schema()
            path = "fixtures/file_read_tool/file_edit_tool/draft.md"
            reminder = engine.attachment_collector._build_plan_mode_reminder("plan", "", 1, path)
            original = copy.deepcopy(reminder)
            for route in (engine._clean_roles_for_api, lambda messages: inputs(engine, messages)):
                text = json.dumps(route([reminder]))
                self.assertIn(path, text)
                self.assertNotIn("ask_user_question_tool", text)
                self.assertNotIn("AskUserQuestion", text)
                self.assertIn("Entered Plan Mode", text)
                self.assertNotIn("Plan Workflow", text)
            self.assertEqual(reminder, original)
            self.adapter.script = [model_response(text="partial") for _ in range(3)]
            result = await engine.run("Prepare a plan", sys_print_callback=lambda _: None)
            self.assertEqual(result.reason, "plan_incomplete")
            self.assertNotIn("AskUserQuestion", json.dumps(self.adapter.requests[-1].messages))

    async def test_plan_system_uses_only_available_actions_on_both_editions(self):
        from xuloom.context.compaction import _request_view
        for edition in ("full", "core"):
            async with self.engine(edition=edition, disabled_tools={"ask_user_question_tool"}) as engine:
                engine.set_mode("plan")
                self.adapter.script = [model_response(text="partial") for _ in range(3)]
                first = len(self.adapter.requests)
                result = await engine.run("Prepare a plan", sys_print_callback=lambda *_: None)
                with _request_view(engine) as (estimate, _, _, _):
                    for prompt in (estimate, self.adapter.requests[first].system_prompt):
                        self.assertNotIn("ask_user_question_tool", prompt)
                        self.assertNotIn("AskUserQuestion", prompt)
                        if edition == "core":
                            self.assertNotIn("exit_plan_mode", prompt)
                            self.assertIn("Plan approval is unavailable", prompt)
                        else:
                            self.assertIn("request plan approval", prompt)
                if edition == "core":
                    self.assertEqual(result.reason, "plan_incomplete")
                    self.assertIn("计划草稿已保留", result.text)
                    self.assertEqual(len(self.adapter.requests), first + 1)
                else:
                    self.assertEqual(len(self.adapter.requests), first + 3)

    async def test_todo_hint_requires_a_visible_or_discoverable_action(self):
        async with self.engine(disabled_tools={"todo_write_tool", "tool_search_tool"}) as engine:
            engine._get_anthropic_tools_schema()
            reminder = engine.attachment_collector._build_todo_reminder("", 0, 4, ["file_read_tool"] * 3)
            self.assertFalse(engine._clean_roles_for_api([reminder]))
            self.assertFalse(inputs(engine, [reminder]))
        async with self.engine() as engine:
            engine._get_anthropic_tools_schema()
            self.assertIn("ToolSearch", json.dumps(engine._clean_roles_for_api([reminder])))
            engine.activate_tools(["todo_write_tool"])
            engine._get_anthropic_tools_schema()
            text = json.dumps(engine._clean_roles_for_api([reminder]))
            self.assertIn("TodoWrite", text)
            self.assertNotIn("todo_write_tool", text)

    async def test_steering_while_assembling_request_skips_stale_inference(self):
        async with self.engine() as engine:
            self.adapter.script = [model_response(text="Current instructions acknowledged.")]
            manager = engine.content_replacement_manager
            project = manager.project_history_async
            queued = False

            async def inject(*args, **kwargs):
                nonlocal queued
                result = await project(*args, **kwargs)
                if not queued:
                    queued = True
                    engine.queue_input("Only review, do not edit.")
                return result

            with patch.object(manager, "project_history_async", inject):
                result = await engine.run("Review and edit.", sys_print_callback=lambda _: None)
            self.assertTrue(result.ok, result)
            self.assertEqual(len(self.adapter.requests), 1)
            self.assertEqual(json.dumps(self.adapter.requests[0].messages).count("Only review, do not edit."), 1)
            self.assertEqual(engine.user_inbox, [])
