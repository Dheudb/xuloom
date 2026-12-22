"""Cross-session, compaction and delivery checks for the shared model loop."""
import copy
from unittest.mock import AsyncMock, patch

from tests.test_model_adapters import AdapterFixture
from xuloom.context.compaction import compact, measure, request_parts, status
from xuloom.core.messages import create_assistant_message, create_tool_result_message, create_user_message
from xuloom.core.tool_names import current
from xuloom.models import ToolCall, model_response


def call(identity, name, **args):
    return model_response(tool_calls=[ToolCall(identity, name, args)])


class LongTaskAuditTests(AdapterFixture):
    async def test_estimator_and_model_preserve_literal_role_text_and_paths(self):
        async with self.engine() as engine:
            literal = "Never rename fixtures/file_read_tool/sample."
            engine.tool_context["agent_system_prompt"] = literal
            self.adapter.script = [model_response(text="ok")]
            result = await engine.run("Inspect the prompt.", sys_print_callback=lambda _: None)
            self.assertTrue(result.ok)
            self.assertIn(literal, self.adapter.requests[0].system_prompt)
            self.assertIn(literal, request_parts(engine)[0])

    async def test_switch_sessions_forgets_previous_request_vocabulary(self):
        async with self.engine() as other:
            other.messages = [create_user_message("Separate task.")]
            self.assertTrue(other.persist_session_state())
            sid = other.session_id
        async with self.engine() as engine:
            engine.activate_tools(["todo_write_tool"])
            engine._get_anthropic_tools_schema()
            self.assertIn("TodoWrite", current(engine).lookup)
            engine.tool_context["_command_task_receipt"] = "old-session"
            self.assertTrue(engine.load_session(sid))
            self.assertNotIn("TodoWrite", current(engine).lookup)
            self.assertNotIn("_command_task_receipt", engine.tool_context)

    async def test_reading_an_unrelated_file_does_not_verify_an_edit(self):
        (self.root / "work/result.txt").write_text("before")
        (self.root / "work/unrelated.txt").write_text("unrelated")
        self.adapter.script = [
            call("inspect", "Read", file_path="result.txt"),
            call("change", "Edit", file_path="result.txt", old_string="before", new_string="after"),
            call("other", "Read", file_path="unrelated.txt"),
            model_response(text="Checked."),
            call("verify", "Read", file_path="result.txt"),
            model_response(text="Checked the edited file."),
        ]
        async with self.engine() as engine:
            result = await engine.run("Edit result.txt and verify that file.", sys_print_callback=lambda _: None)
            self.assertEqual(result.text, "Checked the edited file.")
            self.assertIn("Delivery check", str(self.adapter.requests[4].messages))
            self.assertEqual(sum(row["tool_use_id"] == "change" for row in engine.recent_tool_activity), 1)
            self.assertEqual((self.root / "work/result.txt").read_text(), "after")

    async def test_matching_readback_is_sufficient_without_a_retry(self):
        (self.root / "work/result.txt").write_text("before")
        self.adapter.script = [
            call("inspect", "Read", file_path="result.txt"),
            call("change", "Edit", file_path="result.txt", old_string="before", new_string="after"),
            call("verify", "Read", file_path="result.txt"),
            model_response(text="Verified."),
        ]
        async with self.engine() as engine:
            result = await engine.run("Edit result.txt and verify that file.", sys_print_callback=lambda _: None)
            self.assertEqual(result.text, "Verified.")
            self.assertEqual(len(self.adapter.requests), 4)
            self.assertEqual((self.root / "work/result.txt").read_text(), "after")

    def populate_receipts(self, engine):
        engine._tool_result_budget_chars = 3200
        engine.messages = [create_user_message("Keep working on the existing task.")]
        for i in range(12):
            identity = f"read{i}"
            msg = create_assistant_message([{"type": "tool_use", "name": "file_read_tool", "input": {}, "id": identity}])
            result = {"type": "tool_result", "tool_use_id": identity, "content": "text " * 2000 if i < 10 else "ok"}
            engine.messages.extend([msg, create_tool_result_message([result], source_assistant_uuid=msg["_uuid"])])
        engine._sync_message_context()

    async def test_first_native_request_budgets_full_receipts_before_opaque_checkpoint(self):
        from xuloom.context.compaction import ContextLimitError, output_limit
        async with self.engine(model_provider="openai", api_base_url="http://127.0.0.1:9/v1") as engine:
            engine._model_contract = {"context": {"window": 16384, "backend": "openai-responses"}}
            self.populate_receipts(engine)
            preview = engine.content_replacement_manager.project_history(engine.messages, budget=engine._tool_result_budget_chars)
            self.assertGreater(status(engine)["estimatedTokens"], 14336)
            with self.assertRaises(ContextLimitError):
                output_limit(engine, {"api_messages": preview, "max_tokens": 4096})
            response = {"output": [{"type": "compaction", "encrypted_content": "fixture"}], "usage": {"output_tokens": 50}}
            with patch.object(engine.client.responses, "compact", AsyncMock(return_value=response)) as model:
                self.assertTrue(await compact(engine, lambda _: None))
                model.assert_awaited_once()

    async def test_archived_tool_results_do_not_force_an_unnecessary_summary(self):
        async with self.engine() as engine:
            engine._model_contract = {"context": {"window": 16384, "keepRecent": 512}}
            self.populate_receipts(engine)
            original = copy.deepcopy(engine.messages)
            engine.content_replacement_manager.project_history(engine.messages, budget=engine._tool_result_budget_chars)
            self.assertLess(status(engine)["estimatedTokens"], 14336)
            self.assertGreater(measure(engine, engine.messages, *request_parts(engine)), 14336)
            with patch.object(engine.compactor, "compact_history", AsyncMock(return_value="Lossy summary.")) as summary:
                self.assertFalse(await compact(engine, lambda _: None))
                summary.assert_not_awaited()
            self.assertEqual(engine.messages, original)
