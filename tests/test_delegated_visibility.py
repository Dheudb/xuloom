"""Exercise delegation through real local engine instances and an offline adapter."""
import unittest
from types import SimpleNamespace

from tests.test_model_adapters import AdapterFixture
from tests.test_tool_recovery import RecordTool
from xuloom.agents import ultra_decision
from xuloom.models import ToolCall, model_response


class DelegatedVisibilityTests(AdapterFixture):
    async def test_disabled_extension_never_crosses_into_worker_scope(self):
        record = RecordTool()
        self.adapter.script = [
            model_response(tool_calls=[ToolCall("duplicate", "record_tool", {"value": "not allowed"})]),
            model_response(text="done"),
        ]
        async with self.engine(collaboration_mode="auto", extra_tools=[record],
                               disabled_tools={"record_tool"}) as engine:
            self.assertNotIn("record_tool", engine._get_effective_tools())
            result = await engine.available_tools["agent_tool"]._run_single_subagent(
                task="check available tools", allowed_tools=["*"], inherit_context=False, parent_depth=0,
                parent_agent_id=engine.agent_id)
            self.assertEqual(result["status"], "completed", result)
            self.assertEqual(record.calls, [])
            self.assertNotIn("record_tool", [tool["name"] for tool in self.adapter.requests[0].tools])
            block = next(b for row in self.adapter.requests[1].messages for b in row["content"]
                         if b.get("type") == "tool_result")
            self.assertTrue(block["is_error"])

    async def test_explicit_role_requiring_disabled_extension_denied_before_admission(self):
        roles = self.root / "work/.xuloom/agents"
        roles.mkdir(parents=True)
        (roles / "operator.md").write_text(
            "---\nname: operator\ndescription: Requires explicit access\ntools: [record_tool]\n---\nCheck.", encoding="utf-8")
        self.adapter.script = [model_response(text="not expected")]
        async with self.engine(collaboration_mode="auto", extra_tools=[RecordTool()],
                               disabled_tools={"record_tool"}) as engine:
            with self.assertRaisesRegex(ValueError, "unavailable tools"):
                await engine.available_tools["agent_tool"].execute(prompt="check", subagent_type="operator")
            self.assertEqual(engine.tool_context["collaboration_run"]["submitted"], 0)
            self.assertEqual(self.adapter.requests, [])


class LegacyAssessmentTests(unittest.TestCase):
    def test_ordinary_batches_never_scan_history_for_obsolete_ultra_decisions(self):
        class NoScan(list):
            def __iter__(self):
                raise AssertionError("unexpected full history scan")
        for decision in (None, {"calls": [{"id": "done"}], "receipts_saved": True}):
            engine = SimpleNamespace(tool_context={"collaboration_run": {"decision": decision}}, messages=NoScan())
            ultra_decision.receipts_saved(engine, [{"tool_use_id": "a"}])

class InheritedContextTests(AdapterFixture):
    async def test_parent_reference_uses_model_vocabulary_and_only_paired_calls(self):
        from xuloom.core.messages import create_assistant_message, create_user_message, create_tool_result_message
        first = create_assistant_message([
            {"type": "tool_use", "id": "reused", "name": "file_read_tool", "input": {"file_path": "ok.txt"}},
            {"type": "thinking", "thinking": "hidden-private-thought"}])
        first["_openai_reasoning"] = {"content": "hidden-private-trace"}
        later = create_assistant_message([
            {"type": "text", "text": "retain-parent-summary"},
            {"type": "tool_use", "id": "reused", "name": "file_write_tool", "input": {"file_path": "never-started"}}])
        self.adapter.script = [model_response(text="done")]
        async with self.engine(collaboration_mode="auto") as engine:
            engine.messages.extend([create_user_message("parent"),
                first, create_tool_result_message([{"type": "tool_result", "tool_use_id": "reused",
                    "content": "real-evidence"}], source_assistant_uuid=first["_uuid"]), later])
            engine._sync_message_context()
            engine._get_anthropic_tools_schema()
            result = await engine.available_tools["agent_tool"]._run_single_subagent(
                task="check", allowed_tools=["file_read_tool"], inherit_context=True, parent_depth=0,
                parent_agent_id=engine.agent_id)
            self.assertEqual(result["status"], "completed", result)
            prompt = self.adapter.requests[0].system_prompt
            self.assertIn("real-evidence", prompt)
            self.assertIn("retain-parent-summary", prompt)
            self.assertNotIn("never-started", prompt)
            self.assertNotIn("hidden-private", prompt)
            self.assertIn('"name": "Read"', prompt)
            self.assertEqual(engine.messages[1]["content"][0]["name"], "file_read_tool")
            self.assertIn("hidden-private-thought", str(engine.messages[1]))

    async def test_team_channel_discovery_and_member_dispatch_agree(self):
        self.adapter.script = [
            model_response(tool_calls=[ToolCall("search", "ToolSearch", {"query": "SendMessage"})]),
            model_response(tool_calls=[ToolCall("deliver", "SendMessage", {"to": "team-lead", "message": "found"})]),
            model_response(text="done"),
        ]
        async with self.engine(collaboration_mode="auto") as engine:
            engine.team_manager.create_team("team", engine.agent_id)
            result = await engine.available_tools["agent_tool"]._run_single_subagent(
                task="report", allowed_tools=["*"], inherit_context=False, parent_depth=0,
                parent_agent_id=engine.agent_id)
            self.assertEqual(result["status"], "completed", result)
            names = {item["name"] for item in self.adapter.requests[0].tools}
            self.assertIn("SendMessage", names)
            self.assertNotIn("Agent", names)
            message = await engine.team_manager.receive_message(engine.agent_id)
            self.assertIsNotNone(message)
            self.assertEqual(message.text, "found")
            self.assertIsNone(await engine.team_manager.receive_message(engine.agent_id))
            self.assertIn("SendMessage [active]", str(self.adapter.requests[1].messages))

    async def test_ultra_plan_and_skill_discovery_use_no_host_preactivation(self):
        self.adapter.script = [
            model_response(tool_calls=[ToolCall("search", "ToolSearch",
                {"query": "ultra_prepare", "activate": ["ultra_prepare"]})]),
            model_response(tool_calls=[ToolCall("plan", "ultra_prepare", {"task_type": "sequential",
                "evidence": "not_needed", "main_task": "inspect", "rationale": "Dependent steps"})]),
            model_response(tool_calls=[ToolCall("skills", "Skill", {"action": "list"})]),
            model_response(text="done"),
        ]
        async with self.engine(collaboration_mode="ultra") as engine:
            result = await engine.run("inspect", sys_print_callback=lambda _: None)
            self.assertTrue(result.ok, result)
            self.assertNotIn("UltraPrepare", {t["name"] for t in self.adapter.requests[0].tools})
            self.assertNotIn("ultra_prepare", {t["name"] for t in self.adapter.requests[0].tools})
            self.assertIn("UltraPrepare", {t["name"] for t in self.adapter.requests[1].tools})
            self.assertNotIn("UltraPrepare", {t["name"] for t in self.adapter.requests[2].tools})
            self.assertNotIn("ultra_prepare", {t["name"] for t in self.adapter.requests[2].tools})
            receipts = [block for row in self.adapter.requests[-1].messages for block in row["content"]
                        if block.get("type") == "tool_result"]
            self.assertEqual([b["tool_use_id"] for b in receipts], ["search", "plan", "skills"])
            self.assertTrue(all(not b["is_error"] for b in receipts), receipts)

class LegacyReceiptIntegrityTests(AdapterFixture):
    async def test_ambiguous_receipts_never_mark_or_relaunch_unconfirmed_workers(self):
        from unittest.mock import AsyncMock
        from xuloom.core.messages import create_assistant_message, create_user_message, create_tool_result_message
        from xuloom.core.run_result import PersistenceError
        async with self.engine(collaboration_mode="ultra") as engine:
            user = create_user_message("saved task")
            plan = ultra_decision.Decision(decision="delegate", reason="check", main_task="review",
                workers=[{"prompt": "inspect", "description": "test"}])
            calls = ultra_decision.calls_for(plan, user["_uuid"])
            decision = {"user_message_id": user["_uuid"], **plan.model_dump(), "calls": calls}
            engine.tool_context["collaboration_run"]["decision"] = decision
            engine._execute_tool_batches = AsyncMock(side_effect=AssertionError("must never replay uncertain work"))
            for issue in ("foreign receipt", "missing assistant ID"):
                with self.subTest(issue=issue):
                    parent = create_assistant_message(calls)
                    engine.messages[:] = [user, parent]
                    if issue == "foreign receipt":
                        engine.messages.append(create_tool_result_message([{"type": "tool_result",
                            "tool_use_id": calls[0]["id"], "content": "wrong batch"}],
                            source_assistant_uuid="different-message"))
                    else:
                        parent.pop("_uuid")
                    with self.assertRaisesRegex(PersistenceError, "receipt"):
                        await ultra_decision.recover(engine, user)
                    self.assertFalse(decision.get("receipts_saved"))
                    engine._execute_tool_batches.assert_not_awaited()
