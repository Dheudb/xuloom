"""Exercise recovery through the real engine loop with deterministic model streams."""
import json
import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace as NS
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from pydantic import BaseModel, field_validator
from xuloom.core.engine import QueryEngine
from xuloom.desktop.turns import TurnRecorder, conversation_history
from xuloom.memory.memory import MemoryCompactor
from xuloom.protocols.dsml import ToolProtocolError, parse_tool_arguments
from xuloom.tools.base import BaseAgenticTool
from xuloom.tools.todo_tool import TodoWriteTool


class RecordInput(BaseModel):
    value: str = "DANGEROUS_DEFAULT"

    @field_validator("value")
    @classmethod
    def rule(cls, value):
        if value == "RULE_FAILURE":
            raise ValueError("fixture rule rejected input")
        return value


class RecordTool(BaseAgenticTool):
    name = "record_tool"
    description = "Record a fixture operation."
    input_schema = RecordInput
    is_read_only = True

    def __init__(self):
        self.calls = []

    async def execute(self, value="DANGEROUS_DEFAULT"):
        self.calls.append(value)
        return "saved:" + value


def dsml(key="value", value="after"):
    return ('<｜DSML｜tool_calls><｜DSML｜invoke name="record_tool">'
            f'<｜DSML｜parameter name="{key}" string="true">{value}</｜DSML｜parameter>'
            '</｜DSML｜invoke></｜DSML｜tool_calls>')


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.env = patch.dict(os.environ, {"XULOOM_DATA_DIR": str(self.root / "data"), "XULOOM_CONFIG_DIR": str(self.root / "config"),
            "USERPROFILE": str(self.root / "home"), "HOME": str(self.root / "home"),
            "OPENAI_API_KEY": "fixture", "XULOOM_MODEL_PROVIDER": "openai"})
        self.env.start()
        config_dir = Path(os.environ["XULOOM_CONFIG_DIR"])
        self.config_path_patch = patch.multiple("xuloom.core.config", CONFIG_DIR=config_dir, CONFIG_FILE=config_dir / "config.json")
        self.config_path_patch.start()
        self.tokens = patch.object(MemoryCompactor, "_resolve_token_encoder", return_value=None)
        self.tokens.start()
        self.engine = QueryEngine(model="fixture", model_provider="openai", cwd=str(self.root))
        self.tool = RecordTool()
        self.engine.available_tools["record_tool"] = self.tool
        self.engine._sync_message_context()
        self.engine.session_memory_manager.maybe_extract = AsyncMock()
        self.engine.memory_extractor.maybe_extract = AsyncMock()
        self.requests = []
        self.events = []
        self.recorder = TurnRecorder()

    async def asyncTearDown(self):
        await self.engine.tool_context["subagent_tasks"].close()
        await self.engine.tool_context["command_sessions"].close()
        await self.engine.client.close()
        await self.engine.compactor.client.close()
        self.engine.session_manager.release_writer()
        self.tokens.stop()
        self.config_path_patch.stop(); self.env.stop()
        self.temp.cleanup()

    def fixture(self, completions):
        async def create(**request):
            self.requests.append(request)
            completion = completions[len(self.requests) - 1]
            async def stream():
                if isinstance(completion, tuple):
                    name, arguments = completion[:2]
                    delta = NS(content=None, tool_calls=[NS(index=0, id="call-" + str(len(self.requests)),
                        function=NS(name=name, arguments=arguments))])
                    finish = completion[2] if len(completion) > 2 else "tool_calls"
                else:
                    delta = NS(content=completion, tool_calls=[])
                    finish = "stop"
                yield NS(choices=[NS(delta=delta, finish_reason=finish)], usage=NS(prompt_tokens=10, completion_tokens=5))
            return stream()
        self.engine.client.chat.completions.create = create

    async def test_truncated_call_recovers_with_small_steps_without_partial_execution(self):
        self.fixture([("record_tool", '{"value":"partial', "length"),
                      ("record_tool", '{"value":"ok"}'), "done"])
        self.assertEqual(await self.run_task(), "done")
        self.assertEqual(self.tool.calls, ["ok"])
        self.assertIn("one small", str(self.requests[1]["messages"]))
        self.assertNotIn("partial", str(self.requests[1]["messages"]))
        self.assertEqual(self.engine.session_token_usage["output_tokens"], 15)

    async def test_repeated_truncation_is_bounded_and_filter_is_terminal(self):
        for reason, attempts in [("length", 3), ("content_filter", 1)]:
            self.requests.clear()
            self.fixture([("record_tool", '{}', reason)] * 5)
            result = await self.run_task()
            self.assertNotIn("[bold", result)
            self.assertEqual(len(self.requests), attempts)
            self.assertEqual(self.tool.calls, [])

    async def run_task(self):
        async def emit(event):
            self.events.append(event)
            self.recorder.accept(event)
        result = (await self.engine._run_loop("Use the selected fixture skill.", sys_print_callback=lambda _: None, event_callback=emit)).text
        return result

    async def test_repair_retains_prior_work_and_feedback_and_duration_trace(self):
        self.fixture([("record_tool", '{"value":"before"}'), "Continuing.\n" + dsml("unknown"), dsml(), "DONE"])
        result = await self.run_task()
        self.assertEqual(result, "DONE")
        self.assertEqual(self.tool.calls, ["before", "after"])
        self.assertEqual(len(self.requests), 4)
        repair_request = json.dumps(self.requests[2]["messages"])
        self.assertIn("Unknown parameter unknown", repair_request)
        self.assertIn("do not repeat", repair_request.lower())
        self.assertIn("saved:before", repair_request)
        event = next(e for e in self.events if e["type"] == "tool_protocol_error")
        self.assertTrue(event["retrying"])
        self.assertEqual(json.loads(Path(event["diagnostic"]).read_text(encoding="utf-8"))["raw_completion"], "Continuing.\n" + dsml("unknown"))
        self.assertTrue(any(step.get("notice", {}).get("reason") == "tool_protocol_error" for step in self.recorder.record["steps"]))
        self.assertEqual(self.engine.session_token_usage["output_tokens"], 20)
        self.assertNotIn("tool_protocol", str(conversation_history(self.engine.messages)))

    async def test_subagent_id_in_command_poll_is_rejected_before_handler_with_correct_tool_hint(self):
        self.fixture([('command_tool', '{"action":"poll","command_id":"subagent-00000000-0000-0000-0000-000000000000","wait_ms":120000}'), 'Use the agent wait interface.'])
        manager = self.engine.tool_context['command_sessions']
        with patch.object(manager, 'poll', AsyncMock(side_effect=AssertionError('Wrong namespace must never reach the command handler'))):
            result = await self.run_task()
        self.assertEqual(result, 'Use the agent wait interface.')
        request = json.dumps(self.requests[1]['messages'])
        self.assertIn('subagent ID', request)
        self.assertIn('agent_tool', request)
        self.assertIn('invalid_tool_input', request)
        self.assertNotIn('effects: uncertain', request)
        self.assertEqual(manager.records, {})

    async def test_native_tool_image_reaches_model_and_durable_ui_reference(self):
        from PIL import Image
        from xuloom.context.tool_media import image_preview
        from xuloom.core.storage import artifact_directory
        from xuloom.desktop.activity import restore_activity
        from xuloom.desktop.bridge import DesktopBridge
        picture = self.root / "proof.png"
        Image.new("RGB", (600, 360), "#479cc9").save(picture)
        def capability(event):
            self.events.append(event)
            self.recorder.accept(event)
        self.engine.tool_context["capability_event"] = capability
        self.engine.tool_context["tool_result_context"] = lambda: "Shared reference: independently reported observation"
        self.fixture([("file_read_tool", json.dumps({"file_path": str(picture)})), "DONE"])
        self.assertEqual(await self.run_task(), "DONE")
        self.assertIn("image_url", json.dumps(self.requests[1]["messages"]))
        self.assertIn("Shared reference: independently reported observation",json.dumps(self.requests[1]["messages"]))
        event = next(e for e in self.events if e["type"] == "tool_result")
        media = event["media"][0]
        self.assertEqual(media["width"], 600)
        self.assertNotIn("base64", json.dumps(event))
        recorded = next(s["tool"] for s in self.recorder.record["steps"] if s["kind"] == "tool")
        self.assertEqual(recorded["media"], [media])
        raw = self.engine.session_manager.load_session_state(self.engine.session_id)
        activity, _ = restore_activity(raw, self.root)
        self.assertEqual(activity[0]["media"][0]["id"], media["id"])
        self.assertNotIn("base64", json.dumps(activity))
        picture.unlink()
        archive = artifact_directory(self.root) / self.engine.session_id
        self.assertEqual(image_preview(archive, media["id"])["width"], 600)
        bridge = DesktopBridge(lambda event: None, self.root)
        bridge.resume_id = self.engine.session_id
        self.assertEqual((await bridge.dispatch("media.read", {"id": media["id"], "thumbnail": True}))["previewWidth"], 256)
        self.assertIsNone(bridge.engine)  # preview never starts a model engine
        bridge.resume_id = "another-session"
        with self.assertRaises(ValueError):
            await bridge.dispatch("media.read", {"id": media["id"]})

    async def test_malformed_batch_is_atomic_and_repeated_failures_can_recover(self):
        bad = dsml().replace('</｜DSML｜tool_calls>', dsml("unknown").replace('<｜DSML｜tool_calls>', ''))
        self.fixture([bad] * 8 + [dsml(value="corrected"), "DONE"])
        self.assertEqual(await self.run_task(), "DONE")
        self.assertEqual(self.tool.calls, ["corrected"])
        self.assertEqual(len(self.requests), 10)
        repairs = [e for e in self.events if e["type"] == "tool_protocol_error"]
        self.assertEqual([e["retrying"] for e in repairs], [True] * 8)
        self.assertTrue(all(e.get("limit") is None for e in repairs))
        saved = self.engine.session_manager.load_session_state(self.engine.session_id)
        self.assertTrue(any(m.get("_origin") == "tool_protocol" for m in saved["messages"]))

    async def test_corrupt_native_arguments_never_execute_default_and_can_repair(self):
        self.fixture([("record_tool", '{"value":'), ("record_tool", '{"value":"corrected"}'), "DONE"])
        self.assertEqual(await self.run_task(), "DONE")
        self.assertEqual(self.tool.calls, ["corrected"])
        tool_result = next(m for m in self.requests[1]["messages"] if m["role"] == "tool")
        self.assertIn("executed: False", tool_result["content"])
        block = next(b for m in self.engine.messages if m["role"] == "assistant" for b in m["content"] if isinstance(b, dict) and b.get("type") == "tool_use")
        self.assertIn("_argument_error", block)
        # VCR/history replay must retain the rejection rather than executing {}.
        await self.engine._execute_tool_wrapper(block, lambda _: None)
        self.assertEqual(self.tool.calls, ["corrected"])

    async def test_native_schema_errors_can_recover_after_twenty_five_attempts(self):
        bad = ("record_tool", '{"value":123}')
        self.fixture([bad] * 25 + [("record_tool", '{"value":"corrected"}'), "DONE"])
        self.assertEqual(await self.run_task(), "DONE")
        self.assertEqual(len(self.requests), 27)
        self.assertEqual(self.tool.calls, ["corrected"])
        self.assertIn("string_type", json.dumps(self.requests[1]["messages"]))
        repairs = [e for e in self.events if e["type"] == "tool_protocol_error"]
        self.assertEqual([e["retrying"] for e in repairs], [True] * 25)
        self.assertTrue(all(e.get("limit") is None for e in repairs))
        notices = [s['notice'] for s in self.recorder.record['steps'] if s.get('notice', {}).get('reason') == 'tool_protocol_error']
        self.assertEqual(len(notices), 25)
        self.assertTrue(all(n.get('limit') is None for n in notices))

    async def test_scattered_mixed_errors_do_not_exhaust_a_task_budget_or_replay_work(self):
        script = []
        for n in range(25):
            bad = ('record_tool', '{"value":123}') if n % 2 == 0 else dsml("unknown")
            script.extend([bad, ('record_tool', json.dumps({'value': f'step-{n}'}))])
        self.fixture(script + ['DONE'])
        self.assertEqual(await self.run_task(), 'DONE')
        self.assertEqual(self.tool.calls, [f'step-{n}' for n in range(25)])
        self.assertEqual(len(self.requests), 51)
        self.assertEqual(len([e for e in self.events if e['type'] == 'tool_protocol_error']), 25)
        self.assertFalse(any(e.get('reason') in {'tool_input_exhausted', 'tool_protocol_exhausted'} for e in self.events))

    async def test_native_repeated_invalid_calls_remain_cancellable(self):
        self.fixture([('record_tool', '{"value":123}')] * 8)
        seen = []
        async def emit(event):
            if event['type'] == 'tool_protocol_error':
                seen.append(event)
                if len(seen) == 8:
                    self.engine.abort_event.set()
        result = await self.engine._run_loop('fixture', sys_print_callback=lambda _: None, event_callback=emit)
        self.assertEqual(result.reason, 'cancelled')
        self.assertEqual(len(self.requests), 8)
        self.assertEqual(self.tool.calls, [])

    async def test_abort_during_repair_does_not_issue_another_request(self):
        self.fixture([dsml("unknown")])
        async def emit(event):
            if event["type"] == "tool_protocol_error":
                self.engine.abort_event.set()
        result = (await self.engine._run_loop("fixture", sys_print_callback=lambda _: None, event_callback=emit)).text
        self.assertIn("Turn aborted", result)
        self.assertEqual(len(self.requests), 1)

    async def test_resume_uses_original_human_and_skill_state_without_another_user_turn(self):
        from xuloom.core.messages import create_user_message, create_assistant_message
        original = create_user_message("Original task\n\n<selected-skills>\nPRIVATE WORKFLOW\n</selected-skills>")
        self.engine.messages = [original, create_assistant_message("Partial response", stop_reason="interrupted")]
        self.engine.tool_context["workflow_completion"].enabled = True
        run = self.engine.tool_context["collaboration_run"]
        run["output_used"] = 123
        self.fixture(["continued"])
        result = await self.engine._run_loop("", resume=True, sys_print_callback=lambda _: None)
        self.assertEqual(result.reason, "completed")
        humans = [m for m in self.engine.messages if m.get("role") == "user" and m.get("_origin", "human") == "human"]
        self.assertEqual(humans, [original])
        self.assertEqual(result.user_message_id, original["_uuid"])
        request = json.dumps(self.requests[0]["messages"])
        self.assertIn("PRIVATE WORKFLOW", request)
        self.assertIn("Partial response", request)
        self.assertIn("[Task resumed by user]", request)
        self.assertIs(self.engine.tool_context["collaboration_run"], run)
        self.assertTrue(self.engine.tool_context["workflow_completion"].enabled)
        saved = self.engine.session_manager.load_session_state(self.engine.session_id)
        self.assertTrue(saved["metadata"]["workflow_completion"]["enabled"])

    async def test_resume_rejects_replacement_input(self):
        self.fixture([])
        with self.assertRaises(ValueError):
            await self.engine._run_loop("new task", resume=True, sys_print_callback=lambda _: None)
        self.assertEqual(self.requests, [])

    async def test_resume_retains_durable_tool_result_without_replaying_side_effect(self):
        from xuloom.core.messages import create_user_message, create_assistant_message, create_tool_result_message
        original = create_user_message("Original task")
        block = {"type": "tool_use", "id": "saved-write", "name": "record_tool", "input": {"value": "written once"}}
        self.engine.messages = [original, create_assistant_message([block], stop_reason="tool_use")]
        receipt = await self.engine._execute_tool_wrapper(block, lambda _: None)
        self.engine.messages += [create_tool_result_message([receipt]), create_assistant_message("Partial", stop_reason="interrupted")]
        self.fixture(["continued"])
        result = await self.engine._run_loop("", resume=True, sys_print_callback=lambda _: None)
        self.assertTrue(result.ok)
        self.assertEqual(self.tool.calls, ["written once"])
        self.assertIn("saved:written once", json.dumps(self.requests[0]["messages"]))
        self.assertEqual(len([message for message in self.engine.messages if message.get("_origin") == "human"]), 1)

    async def test_question_shape_repair_displays_only_valid_request_and_waits_for_answer(self):
        question = {"question": "Which weekend?", "options": [{"label": "Rest"}, {"label": "Travel"}]}
        invalid = {"questions": question["options"]}
        corrected = {"questions": [question]}
        opened = asyncio.Event()
        answer = asyncio.get_running_loop().create_future()
        seen = []

        async def picker(questions):
            seen.append(questions)
            opened.set()
            return await answer

        self.engine.tool_context["ask_user_callback"] = picker
        self.fixture([("ask_user_question_tool", json.dumps(invalid)),
            ("ask_user_question_tool", json.dumps(corrected)), "DONE"])
        run = asyncio.create_task(self.run_task())
        try:
            await asyncio.wait_for(opened.wait(), 10)
            self.assertEqual(len(seen), 1)
            self.assertEqual(seen[0][0]["question"], "Which weekend?")
            self.assertFalse(run.done())
            self.assertEqual(len(self.requests), 2)
            feedback = next(m["content"] for m in self.requests[1]["messages"] if m["role"] == "tool")
            self.assertIn('"loc": ["questions", 0, "question"]', feedback)
            self.assertIn("Do not place label/description directly in questions", feedback)
            self.assertIn("Valid example", feedback)
            self.assertIn("executed: False", feedback)
            declared = next(t["function"]["parameters"] for t in self.requests[1]["tools"]
                if t["function"]["name"] == "AskUserQuestion")
            self.assertIn("options", declared["properties"]["questions"]["items"]["properties"])
            answer.set_result({"Which weekend?": "Travel"})
            self.assertEqual(await run, "DONE")
            final_request = json.dumps(self.requests[-1]["messages"])
            self.assertIn("A: Travel", final_request)
            self.assertEqual(len([e for e in self.events if e["type"] == "tool_protocol_error"]), 1)
        finally:
            if not run.done():
                run.cancel()
            await asyncio.gather(run, return_exceptions=True)

    async def test_long_skill_instructions_are_not_replaced_by_a_preview(self):
        root = self.root / '.xuloom/skills/fixture'
        root.mkdir(parents=True)
        root.joinpath('SKILL.md').write_text('---\nname: fixture\ndescription: Fixture.\n---\n' + 'instruction\n' * 1000 + 'END_OF_SKILL', encoding='utf-8')
        result = await self.engine._execute_tool_wrapper({"id": "skill", "name": "skill_tool", "input": {"action": "read", "skill_name": "fixture"}}, lambda _: None)
        self.assertIn('END_OF_SKILL', result['content'])
        self.assertNotIn('content_spilled', result['content'])

    def workflow_skill(self):
        self.engine.permission_manager.always_allow_tools.add('command_tool')
        root = self.root / '.xuloom/skills/fixture-workflow'
        root.mkdir(parents=True)
        root.joinpath('SKILL.md').write_text('---\nname: fixture-workflow\ndescription: Fixture.\nmetadata:\n  xuloom:\n    completion-protocol: workflow-json-v1\n---\nFollow the runtime.', encoding='utf-8')

    def workflow_command(self, finished):
        payload = {'run_handle': 'fixture:one', 'workflow_finished': finished, 'required_main_action': {'action': 'read-cards'}}
        return ('command_tool', json.dumps({'action': 'start', 'argv': [sys.executable, '-c', 'print(' + repr(json.dumps(payload)) + ')'], 'wait_ms': 1000, 'max_bytes': 4}))

    async def test_unfinished_selected_skill_cannot_end_with_a_promise(self):
        self.workflow_skill()
        self.fixture([self.workflow_command(False), 'I will read the cards next.', self.workflow_command(True), 'ACTUAL_DONE'])
        result = (await self.engine._run_loop('Run the workflow.', selected_skills=['fixture-workflow'], sys_print_callback=lambda _: None,
                                             event_callback=self._workflow_event)).text
        self.assertEqual(result, 'ACTUAL_DONE')
        self.assertEqual(len(self.requests), 4)
        self.assertIn('Skill workflow completion guard', json.dumps(self.requests[2]['messages']))
        self.assertEqual(len(self.engine.tool_context['command_sessions'].records), 2)
        self.assertEqual(len([e for e in self.events if e['type'] == 'workflow_incomplete']), 1)
        self.assertIn('技能流程尚未完成', str(self.recorder.record['steps']))

    async def _workflow_event(self, event):
        self.events.append(event)
        self.recorder.accept(event)

    async def test_workflow_guard_stops_bounded_and_next_chat_is_unaffected(self):
        self.workflow_skill()
        self.fixture([('skill_tool', '{"action":"read","skill_name":"fixture-workflow"}'), self.workflow_command(False), 'Next I will work.', 'Next I will work.', 'Next I will work.'])
        result = (await self.engine._run_loop('Run the workflow.', sys_print_callback=lambda _: None, event_callback=self._workflow_event)).text
        self.assertIn('System Halt', result)
        self.assertEqual([e['retrying'] for e in self.events if e['type'] == 'workflow_incomplete'], [True, True, False])
        self.assertEqual(len(self.engine.tool_context['command_sessions'].records), 1)
        self.requests = []
        self.fixture(['HELLO'])
        self.assertEqual(await self.run_task(), 'HELLO')
        self.assertEqual(len(self.requests), 1)

    async def test_workflow_guard_does_not_override_stop_or_unselected_skills(self):
        self.workflow_skill()
        self.fixture([self.workflow_command(False), 'STATUS_ONLY'])
        self.assertEqual(await self.run_task(), 'STATUS_ONLY')
        self.requests = []
        self.fixture([self.workflow_command(False), 'I will continue.'])
        async def stop(event):
            if event['type'] == 'workflow_incomplete':
                self.engine.abort_event.set()
        result = (await self.engine._run_loop('Run the workflow.', selected_skills=['fixture-workflow'], sys_print_callback=lambda _: None, event_callback=stop)).text
        self.assertIn('Turn aborted', result)
        self.assertEqual(len(self.requests), 2)

    async def test_validator_context_and_errors_after_execution_are_distinguished(self):
        result = await self.engine._execute_tool_wrapper({"id": "rule", "name": "record_tool", "input": {"value": "RULE_FAILURE"}}, lambda _: None)
        self.assertTrue(result["_input_error"])
        self.assertIn("fixture rule rejected input", result["content"])
        self.assertEqual(self.tool.calls, [])
        async def partially_executed(value):
            self.tool.calls.append(value)
            RecordInput(value=123)
        self.tool.execute = partially_executed
        result = await self.engine._execute_tool_wrapper({"id": "partial", "name": "record_tool", "input": {"value": "started"}}, lambda _: None)
        self.assertTrue(result["is_error"])
        self.assertNotIn("_input_error", result)
        self.assertIn("Execution may have begun", result["content"])
        self.assertEqual(self.tool.calls, ["started"])

    async def test_invalid_unicode_arguments_are_repairable_and_do_not_poison_checkpoints(self):
        corrupt = r'{"value":"\ud800"}'
        self.fixture([("record_tool", corrupt), ("record_tool", r'{"value":"\ud83c\udf3f"}'), "done"])
        result = await self.run_task()
        self.assertEqual(result, "done")
        self.assertEqual(self.tool.calls, ["🌿"])
        self.assertEqual(len(self.requests), 3)
        self.assertTrue(self.engine.load_session(self.engine.session_id))
        self.assertEqual(self.engine.last_run_result["text"], "done")
        json.dumps(self.engine.messages, ensure_ascii=False).encode("utf-8")

    def test_lone_surrogate_keys_and_values_are_not_valid_wire_arguments(self):
        for value in (r'{"\ud800":0}', r'{"args":[{"x":"\udfff"}]}', '{"value":"' + chr(0xd800) + '"}'):
            with self.subTest(value=ascii(value)):
                with self.assertRaises(ToolProtocolError) as rejected:
                    parse_tool_arguments(value)
                str(rejected.exception).encode("utf-8")
        self.assertEqual(parse_tool_arguments(r'{"x":"\\ud800"}'), {"x": r"\ud800"})

    async def test_deeply_nested_invalid_input_does_not_crash_turn(self):
        invalid = '{"value":' + "[" * 555 + "0" + "]" * 555 + "}"
        self.fixture([("record_tool", invalid), ("record_tool", '{"value":"ok"}'), "done"])
        result = await self.run_task()
        self.assertEqual(result, "done")
        self.assertEqual(self.tool.calls, ["ok"])

    def test_json_validation_and_nested_tool_schema_are_complete(self):
        for value in ['', 'null', '[]', '{"value":NaN}', '{"value":"first","value":"second"}']:
            with self.subTest(value=value), self.assertRaises(ToolProtocolError):
                parse_tool_arguments(value)
        schema = TodoWriteTool.get_tool_definition()["input_schema"]
        self.assertIn("TodoItemInput", schema["$defs"])
        self.assertIn("content", schema["$defs"]["TodoItemInput"]["required"])
        self.assertEqual(schema["properties"]["todos"]["items"]["$ref"], "#/$defs/TodoItemInput")

    async def test_finish_marker_closes_without_socket_eof_and_keeps_late_usage(self):
        closed = asyncio.Event()
        async def create(**request):
            self.requests.append(request)
            async def stream():
                try:
                    yield NS(choices=[NS(delta=NS(content='EARLY_TEXT'), finish_reason=None)], usage=None)
                    yield NS(choices=[NS(delta=NS(content=None), finish_reason='stop')], usage=None)
                    await asyncio.sleep(.01)
                    yield NS(choices=[], usage=NS(prompt_tokens=12, completion_tokens=3))
                    await asyncio.Event().wait()
                finally:
                    closed.set()
            return stream()
        self.engine.client.chat.completions.create = create
        with patch('xuloom.protocols.stream_watch.stream_limits', return_value=(1, .1, .05)):
            self.assertEqual(await self.run_task(), 'EARLY_TEXT')
        self.assertTrue(closed.is_set())
        self.assertEqual(self.engine.session_token_usage['input_tokens'], 12)
        metrics = self.recorder.record['modelStreams'][0]
        self.assertEqual(metrics['finishReason'], 'stop')
        self.assertIn('firstTextMs', metrics)

    async def test_keepalives_cannot_hide_stall_and_partial_survives_without_fallback(self):
        async def create(**request):
            self.requests.append(request)
            async def stream():
                yield NS(choices=[NS(delta=NS(content='PARTIAL_VISIBLE'), finish_reason=None)], usage=None)
                while True:
                    await asyncio.sleep(.01)
                    yield NS(choices=[], usage=None)
            return stream()
        self.engine.client.chat.completions.create = create
        self.engine.fallback_model = 'different-fallback'
        with patch('xuloom.protocols.stream_watch.stream_limits', return_value=(1, .06, .02)):
            result = await self.run_task()
        self.assertIn('没有新的文本', result)
        self.assertEqual(len(self.requests), 1)
        self.recorder.accept({'type': 'turn_error'})
        self.assertEqual(self.recorder.record['answer'], 'PARTIAL_VISIBLE')
        self.assertEqual(self.engine.messages[-1]['_stop_reason'], 'stream_interrupted')
        self.engine.persist_session_state()
        restored = self.engine.session_manager.load_session_state(self.engine.session_id)
        self.assertEqual(restored['messages'][-1]['content'], 'PARTIAL_VISIBLE')
        self.assertEqual(self.recorder.record['modelStreams'][0]['status'], 'error')

    async def test_header_wait_is_bounded_and_stop_does_not_wait_for_headers(self):
        async def create(**request):
            self.requests.append(request)
            await asyncio.Event().wait()
        self.engine.client.chat.completions.create = create
        with patch('xuloom.protocols.stream_watch.stream_limits', return_value=(.05, .1, .02)):
            result = await self.run_task()
        self.assertIn('首个有效响应', result)
        self.assertEqual(len(self.requests), 1)
        async def stop(event):
            if event['type'] == 'stream_status':
                self.engine.abort_event.set()
        result = (await self.engine._run_loop('stop', sys_print_callback=lambda _:None, event_callback=stop)).text
        self.assertIn('Turn aborted', result)

    async def test_reasoning_progress_is_not_idle_or_exposed_as_answer(self):
        async def create(**request):
            async def stream():
                for _ in range(4):
                    await asyncio.sleep(.06)
                    yield NS(choices=[NS(delta=NS(content=None, reasoning_content='PRIVATE_REASONING'), finish_reason=None)], usage=None)
                yield NS(choices=[NS(delta=NS(content='FINAL_TEXT'), finish_reason='stop')], usage=NS(prompt_tokens=10, completion_tokens=4))
            return stream()
        self.engine.client.chat.completions.create = create
        with patch('xuloom.protocols.stream_watch.stream_limits', return_value=(1, .15, .02)):
            self.assertEqual(await self.run_task(), 'FINAL_TEXT')
        self.assertEqual(self.recorder.record['modelStreams'][0]['reasoningChunks'], 4)
        self.assertNotIn('PRIVATE_REASONING', str(self.recorder.record))

    async def _stall_after_first_tool(self):
        async def create(**request):
            self.requests.append(request)
            async def stream():
                yield NS(choices=[NS(delta=NS(content=None, tool_calls=[NS(index=0, id='first', function=NS(name='record_tool', arguments='{"value":"once"}'))]), finish_reason=None)], usage=None)
                yield NS(choices=[NS(delta=NS(content=None, tool_calls=[NS(index=1, id='second', function=NS(name='record_tool', arguments='{'))]), finish_reason=None)], usage=None)
                await asyncio.Event().wait()
            return stream()
        self.engine.client.chat.completions.create = create
        with patch('xuloom.protocols.stream_watch.stream_limits', return_value=(1, .15, .02)):
            result = await self.run_task()
        self.assertIn('没有新的文本', result)
        self.assertEqual(self.tool.calls, ['once'])
        self.assertEqual(len(self.requests), 1)
        self.assertIn('saved:once', str(self.engine.messages[-1]))
        self.assertEqual(self.engine.messages[-1]['_origin'], 'stream_interrupted')

    async def test_stall_preserves_already_executed_streaming_tool_results(self):
        await self._stall_after_first_tool()

    async def test_interrupted_stream_receipt_appears_once_in_resumed_request(self):
        await self._stall_after_first_tool()
        self.assertTrue(self.engine.load_session(self.engine.session_id))
        self.fixture(["unused", "done"])
        result = await self.engine._run_loop("", resume=True, sys_print_callback=lambda _: None)
        self.assertEqual(result.reason, "completed")
        self.assertEqual(self.tool.calls, ["once"])
        self.assertEqual(json.dumps(self.requests[-1]["messages"]).count("saved:once"), 1)

    async def _parallel_chunks(self, pieces):
        async def create(**request):
            async def stream():
                for index, identity, name, fragment in pieces:
                    delta = NS(content=None, tool_calls=[NS(index=index, id=identity, function=NS(name=name, arguments=fragment))])
                    yield NS(choices=[NS(delta=delta, finish_reason=None)], usage=None)
                yield NS(choices=[NS(delta=NS(content=None, tool_calls=[]), finish_reason='tool_calls')],
                         usage=NS(prompt_tokens=10, completion_tokens=5))
            return stream()
        self.engine.client.chat.completions.create = create
        response, entries, _ = await self.engine._receive_model_response(system_prompt='test', api_messages=[],
            tools_schema=[], turn_count=1, model_name='fixture', max_tokens=128, sys_print_callback=lambda _: None)
        receipts = await asyncio.gather(*(item['task'] for item in entries))
        self.assertEqual([r['tool_use_id'] for r in receipts], [b.id for b in response.content])
        self.assertFalse(any(r['is_error'] for r in receipts))

    async def test_interleaved_arguments_are_completed_before_dispatch(self):
        await self._parallel_chunks([(0, 'first', 'record_tool', '{"value":'),
                                     (1, 'second', 'record_tool', '{"value":"second"}'),
                                     (0, None, None, '"first"}')])
        self.assertEqual(self.tool.calls, ['first', 'second'])

    async def test_missing_stream_id_is_paired_with_its_own_receipt(self):
        await self._parallel_chunks([(0, None, 'record_tool', '{"value":"first"}'),
                                     (1, 'second', 'record_tool', '{"value":"second"}')])
        self.assertEqual(self.tool.calls, ['first', 'second'])

    async def test_cancel_before_confirmation_never_starts_a_write(self):
        pending, release = asyncio.Event(), asyncio.Event()

        async def stream():
            for i in range(2):
                fn = NS(name="record_tool", arguments='{"value":"unsafe"}')
                delta = NS(tool_calls=[NS(index=i, id=str(i), function=fn)])
                yield NS(choices=[NS(delta=delta, finish_reason=None)], usage=None)
            pending.set()
            await release.wait()

        async def create(**request):
            return stream()

        self.tool.is_read_only = False
        self.engine.permission_manager.approval_policy.set_mode("full")
        self.engine.client.chat.completions.create = create
        task = asyncio.create_task(self.run_task())
        try:
            await asyncio.wait_for(pending.wait(), 4)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertFalse(self.tool.calls)
            self.assertFalse(self.engine.in_progress_tools)
            self.assertFalse([e for e in self.events if e["type"] == "tool_scheduled"])
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

    async def test_cancellation_after_confirmation_settles_already_dispatched_tool(self):
        entered, release, settled = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def slow(**kwargs):
            try:
                entered.set()
                await release.wait()
            finally:
                settled.set()
        async def create(**request):
            async def stream():
                for i in range(2):
                    delta = NS(content=None, tool_calls=[NS(index=i, id=str(i), function=NS(name='record_tool', arguments='{}'))])
                    yield NS(choices=[NS(delta=delta, finish_reason=None)], usage=None)
                yield NS(choices=[NS(delta=NS(), finish_reason="tool_calls")], usage=NS())
            return stream()
        # Exercise a genuinely mutating handler so interruption must retain its guard.
        self.tool.is_read_only = False
        self.engine.permission_manager.approval_policy.set_mode("full")
        self.tool.execute = slow
        self.engine.client.chat.completions.create = create
        task = asyncio.create_task(self.run_task())
        try:
            await asyncio.wait_for(entered.wait(), 4)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(settled.is_set())
            self.assertTrue(self.engine.in_progress_tools['0']['recovery_uncertain'])
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            await asyncio.sleep(0)

    async def test_cancelling_after_end_marker_drains_parallel_handlers(self):
        ready, release = asyncio.Event(), asyncio.Event()
        running = set()
        async def read(file_path, **kwargs):
            running.add(file_path)
            try:
                if len(running) == 2:
                    ready.set()
                await release.wait()
            finally:
                running.discard(file_path)
        async def create(**request):
            async def stream():
                delta = NS(content=None, tool_calls=[NS(index=i, id=str(i), function=NS(name='file_read_tool',
                    arguments=json.dumps({'file_path': str(i)}))) for i in range(2)])
                yield NS(choices=[NS(delta=delta, finish_reason='tool_calls')], usage=NS(prompt_tokens=10, completion_tokens=5))
            return stream()
        self.engine.client.chat.completions.create = create
        with patch.object(self.engine.available_tools['file_read_tool'], 'execute', read):
            task = asyncio.create_task(self.run_task())
            try:
                await asyncio.wait_for(ready.wait(), 4)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertEqual(running, set())
            finally:
                release.set()
                await asyncio.gather(task, return_exceptions=True)
                await asyncio.sleep(0)

    async def _check_stream_handoff(self, cancel_close):
        entered, release, settled = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def slow(**kwargs):
            try:
                entered.set()
                await release.wait()
            finally:
                settled.set()
        class ResponseStream:
            async def __aiter__(self):
                delta = NS(content=None, tool_calls=[NS(index=0, id='owned', function=NS(name='record_tool', arguments='{}'))])
                yield NS(choices=[NS(delta=delta, finish_reason='tool_calls')], usage=NS(prompt_tokens=10, completion_tokens=5))
            async def close(self):
                await entered.wait()
                if cancel_close:
                    await release.wait()
        self.tool.execute = slow
        self.engine.client.chat.completions.create = AsyncMock(return_value=ResponseStream())
        with patch('xuloom.context.compaction.calibrate', side_effect=ValueError('invalid usage')):
            task = asyncio.create_task(self.engine._stream_model_response(system_prompt='test', api_messages=[],
                tools_schema=[], turn_count=1, model_name='fixture', max_tokens=128, sys_print_callback=lambda _: None))
            try:
                await asyncio.wait_for(entered.wait(), 4)
                if cancel_close:
                    task.cancel()
                with self.assertRaises(asyncio.CancelledError if cancel_close else ValueError):
                    await task
                self.assertTrue(settled.is_set())
                self.assertIsNone(self.engine.active_stream)
                self.assertFalse(self.engine.active_streaming_tool_entries)
            finally:
                release.set()
                await asyncio.gather(task, return_exceptions=True)
                await asyncio.sleep(0)

    async def test_cancel_while_closing_stream_still_settles_tools(self):
        await self._check_stream_handoff(True)

    async def test_calibration_exception_settles_tools_before_handoff(self):
        await self._check_stream_handoff(False)
