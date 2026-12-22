"""Controlled long-run delivery and task continuity through real engine checkpoints."""
import json
import sys
import uuid
from unittest.mock import AsyncMock, patch

from tests.test_model_adapters import AdapterFixture
from xuloom.context.compaction import compact, continuity
from xuloom.core.messages import create_assistant_message, create_user_message
from xuloom.core.session_journal import snapshot_path
from xuloom.models import ToolCall, model_response


def correction(text):
    message = create_user_message(text)
    message["_steering_id"] = message["_uuid"]
    return message


def call(identity, name, **args):
    return model_response(tool_calls=[ToolCall(identity, name, args)])


class TaskDeliveryTests(AdapterFixture):
    async def compress(self, engine):
        engine._model_contract = {"context": {"window": 16384, "keepRecent": 512, "backend": "summary"}}
        engine.messages.extend(create_assistant_message("Evidence " + "x" * 1500) for _ in range(18))
        engine._sync_message_context()
        with patch.object(engine.compactor, "compact_history", AsyncMock(return_value="Lossy summary.")):
            self.assertTrue(await compact(engine, lambda _: None, force=True))

    async def test_corrections_survive_two_compactions_journal_restart_and_model_switch(self):
        self.adapter.script = [call("local-effect", "file_write_tool", file_path="draft.txt", content="one"),
                               model_response(text="Draft saved.")]
        async with self.engine() as engine:
            await engine.run("Prepare draft.txt and a copy.", sys_print_callback=lambda _: None)
            engine.messages.extend([correction("Cancel the extra copy. Keep draft.txt private."),
                                    correction("Check UTF-8 encoding."), correction("Include the size.")])
            await self.compress(engine)
            await self.compress(engine)
            sid = engine.session_id
            engine.messages.append(create_assistant_message("z" * 1_100_000))
            self.assertTrue(engine.persist_session_state())
            engine.messages.append(correction("Read-only review from here."))
            self.assertTrue(engine.persist_session_state())
            self.assertTrue(snapshot_path(engine.session_manager._session_path(sid)).exists())
        async with self.engine() as restored:
            self.assertTrue(restored.load_session(sid))
            restored.switch_model_runtime(model="fixture-2", persist=False)
            # Discard only the artificial padding used to trigger the real production journal.
            restored.messages.pop(-2)
            restored._sync_message_context()
            self.adapter.script = [model_response(text="Review remains read-only.")]
            events = [e async for e in restored.submit_message("", resume=True, sys_print_callback=lambda _: None)]
            self.assertTrue(events[-1]["result"]["ok"], events[-1])
            wire = str(self.adapter.requests[-1].messages)
            for marker in ("Cancel the extra copy", "Check UTF-8", "Include the size", "Read-only review", "local-effect"):
                self.assertIn(marker, wire)
            self.assertEqual(self.adapter.requests[-1].model, "fixture-2")
        self.assertEqual((self.root / "work/draft.txt").read_text(), "one")

    async def test_takeover_stays_authoritative_after_summary_loss_and_restart(self):
        async with self.engine() as engine:
            engine.messages.append(create_user_message("CANCELLED_GOAL"))
            engine.user_inbox = [{"id": str(uuid.uuid4()), "text": "REPLACEMENT_GOAL only."}]
            self.adapter.script = [model_response(text="Acknowledged.")]
            events = [e async for e in engine.submit_message("", resume=True, takeover=True, sys_print_callback=lambda _: None)]
            self.assertTrue(events[-1]["result"]["ok"])
            await self.compress(engine)
            sid = engine.session_id
        async with self.engine() as engine:
            self.assertTrue(engine.load_session(sid))
            engine.messages.append(correction("Additional constraint."))
            await self.compress(engine)
            wire = str(engine._get_messages_after_compact_boundary())
            self.assertNotIn("CANCELLED_GOAL", wire)
            self.assertIn("REPLACEMENT_GOAL", wire)
            self.assertIn("Additional constraint", wire)

    async def test_long_request_retains_both_ends_and_archive_requirement(self):
        async with self.engine() as engine:
            message = create_user_message("OBJECTIVE " + "x" * 8000 + " FINAL_CONDITION")
            data = continuity(engine, [message])
            self.assertIn("OBJECTIVE", str(data))
            self.assertIn("FINAL_CONDITION", str(data))
            self.assertTrue(data["user_requests"][0]["truncated"])
            self.assertLess(len(json.dumps(data)), 5000)

    async def test_failed_verification_routes_back_once_without_repeating_side_effect(self):
        self.adapter.script = [
            call("create", "file_write_tool", file_path="delivery.txt", content="saved"),
            call("inspect", "file_read_tool", file_path="delivery.txt"),
            call("failure", "command_tool", argv=[sys.executable, "-c", "raise SystemExit(4)"]),
            model_response(text="Everything passed."),
            call("proof", "command_tool", argv=[sys.executable, "-c",
                "from pathlib import Path;assert Path('delivery.txt').read_text()=='saved'"]),
            model_response(text="Validated the artifact after the failed check."),
        ]
        async with self.engine() as engine:
            events = [e async for e in engine.submit_message("Write delivery.txt and verify it.", sys_print_callback=lambda _: None)]
            self.assertTrue(events[-1]["result"]["ok"], events[-1])
            self.assertEqual(len(self.adapter.requests), 6)
            self.assertIn("Delivery check", str(self.adapter.requests[4].messages))
            checks = [e for e in events if e["type"] == "delivery_check"]
            self.assertEqual([e["decision"] for e in checks], ["retry", "allow"])
            self.assertNotIn("delivery.txt", str(checks))
            self.assertEqual(sum(r["tool_use_id"] == "create" for r in engine.recent_tool_activity), 1)
            self.assertEqual(len(engine.tool_context["command_sessions"].records), 2)

    async def test_review_is_bounded_and_simple_answers_need_no_retry(self):
        self.adapter.script = [call(f"write{i}", "file_write_tool", file_path=f"d{i}", content="done") for i in range(3)]
        self.adapter.script += [model_response(text="Finished."), model_response(text="Blocked on verification."),
                                model_response(text="Simple answer.")]
        async with self.engine() as engine:
            # The writes land but the verification observer cannot capture a digest.
            with patch.object(engine.file_state_cache, "record_write", return_value=None):
                result = await engine.run("Create and verify three files.", sys_print_callback=lambda _: None)
            self.assertEqual(result.text, "Blocked on verification.")
            self.assertEqual(len(self.adapter.requests), 5)
            result = await engine.run("A quick question", sys_print_callback=lambda _: None)
            self.assertEqual(result.text, "Simple answer.")
            self.assertEqual(len(self.adapter.requests), 6)

    async def test_ordinary_follow_up_cannot_drop_intervening_cancellation(self):
        async with self.engine() as engine:
            previous = create_user_message("Draft an announcement and send it.")
            cancelled = create_user_message("Cancel sending. Draft only.")
            follow_up = create_user_message("Finish the draft.")
            state = continuity(engine, [previous, cancelled, follow_up])
            self.assertEqual([ref["text"] for ref in state["user_requests"]],
                             [m["content"] for m in (previous, cancelled, follow_up)])
            self.assertEqual(state["historical_count"], 2)

    async def test_native_checkpoint_keeps_current_corrections_outside_opaque_state(self):
        from xuloom.context.responses import inputs
        async with self.engine(model_provider="openai", api_base_url="http://127.0.0.1:9/v1") as engine:
            engine._model_contract = {"context": {"window": 16384, "backend": "openai-responses"}}
            engine.messages = [create_user_message("Make a copy."), correction("Cancel the copy. Preview only.")]
            engine.messages.extend(create_assistant_message("x" * 2000) for _ in range(12))
            engine._sync_message_context()
            opaque = [{"type": "compaction", "encrypted_content": "fixture"}]
            response = {"output": opaque, "usage": {"output_tokens": 50}}
            with patch.object(engine.client.responses, "compact", AsyncMock(return_value=response)):
                self.assertTrue(await compact(engine, lambda _: None, force=True))
            wire = inputs(engine, engine.messages)
            self.assertEqual(wire[0], opaque[0])
            self.assertIn("Cancel the copy", str(wire[1:]))
            self.assertEqual(engine.native_context["items"], opaque)

    async def test_context_stats_do_not_count_renamed_tools_as_deferred(self):
        from xuloom.context import compaction
        from xuloom.core.tool_names import current
        async with self.engine() as engine:
            _, tools, _ = compaction.request_parts(engine)
            names = current(engine).names
            self.assertIn("Read", {tool["name"] for tool in tools})
            from xuloom.agents.ultra_execution import NAMES
            expected = (engine._get_effective_tools().keys() | engine.latent_tools.keys()) - names.keys() - NAMES
            self.assertEqual(compaction.status(engine)["breakdown"]["deferredTools"], len(expected))

    async def test_parent_reference_counted_once_and_never_pinned_as_side_instruction(self):
        from xuloom.context.compaction import output_limit
        from xuloom.core.side_context import with_reference
        async with self.engine() as engine:
            engine._model_contract = {"context": {"window": 8192}}
            engine.tool_context.update(side_chat={"parentSessionId": "fixture"}, side_prompt="PARENT " * 1200)
            history = [create_user_message("Review independently.")]
            wire = engine._clean_roles_for_api(with_reference(engine, history))
            count = engine.compactor.estimate_request_tokens(wire)
            with patch.object(engine, "_get_model_max_output_tokens", return_value=(None, 8192)):
                grant = output_limit(engine, {"api_messages": wire, "max_tokens": 8192})
            self.assertEqual(grant, 8192 - count)
            self.assertNotIn("PARENT", str(continuity(engine, history)))

    async def test_stable_text_is_not_retokenized_across_turns_or_after_nested_edits(self):
        from unittest.mock import Mock
        async with self.engine() as engine:
            estimator = engine.compactor
            encoder = estimator.local_tokenizer = Mock()
            encoder.encode.side_effect = lambda text, **_: range(len(text))
            messages = [create_user_message("stable" * 300),
                        create_assistant_message([{"type": "text", "text": "old"}])]
            first = estimator.estimate_request_tokens(messages)
            messages[-1]["content"][0]["text"] = "edited"
            self.assertEqual(estimator.estimate_request_tokens(messages), first + 3)
            self.assertEqual(encoder.encode.call_count, 3)
            replacement = estimator.local_tokenizer = Mock()
            replacement.encode.side_effect = lambda text, **_: range(len(text) * 2)
            self.assertGreater(estimator.estimate_request_tokens(messages), first + 3)
            self.assertEqual(replacement.encode.call_count, 2)

    async def test_discovery_does_not_make_two_writes_complex(self):
        self.adapter.script = [call("discover", "tool_search_tool", query="Write"),
                               call("one", "file_write_tool", file_path="one.txt", content="A"),
                               call("capabilities", "command_tool", action="capabilities"),
                               call("two", "file_write_tool", file_path="two.txt", content="B"),
                               model_response(text="Written.")]
        async with self.engine() as engine:
            events = [e async for e in engine.submit_message("Write two files.", sys_print_callback=lambda _: None)]
            self.assertTrue(events[-1]["result"]["ok"])
            self.assertFalse(next(e["complex"] for e in events if e["type"] == "delivery_check"))
            self.assertEqual(len(self.adapter.requests), 5)

    async def test_command_only_failure_is_reviewed_and_exit_code_survives_compaction(self):
        self.adapter.script = [call(f"check-{code}", "command_tool", argv=[sys.executable, "-c", f"raise SystemExit({code})"])
                               for code in (0, 1, 7)]
        self.adapter.script.extend([model_response(text="Everything passed."),
                                    model_response(text="The last check failed with code 7.")])
        async with self.engine() as engine:
            result = await engine.run("Complete and check the local task.", sys_print_callback=lambda _: None)
            self.assertIn("failed", result.text)
            await self.compress(engine)
            reminder = next(m for m in engine.messages if m.get("_origin") == "compaction_summary")
            self.assertIn('"exit_code":7', reminder["content"])
            self.assertEqual(len(engine.tool_context["command_sessions"].records), 3)

    async def test_context_query_cannot_replace_inflight_tool_vocabulary(self):
        from xuloom.context.compaction import status
        async with self.engine() as engine:
            engine._get_anthropic_tools_schema()
            before = engine.tool_context["_wire_tools"]
            engine.activate_tools(["todo_write_tool"])
            status(engine)
            self.assertIs(engine.tool_context["_wire_tools"], before)

    async def test_mixed_script_corrections_cannot_exhaust_the_small_context(self):
        async with self.engine() as engine:
            engine._model_contract = {"context": {"window": 8192, "keepRecent": 512}}
            engine.compactor.local_tokenizer = engine.compactor.token_encoder = None
            engine.messages = [create_user_message("PRIMARY " + "文" * 780)]
            engine.messages.extend(correction("第" + str(i) + "次调整" + "待" * 780 + " END" + str(i))
                                   for i in range(5))
            engine.messages.extend(create_assistant_message("x" * 2000) for _ in range(8))
            engine._sync_message_context()
            with patch.object(engine.compactor, "compact_history", AsyncMock(return_value="Partial summary.")):
                self.assertTrue(await compact(engine, lambda _: None, force=True))
            visible = str(engine._get_messages_after_compact_boundary())
            self.assertIn("PRIMARY", visible)
            self.assertIn("END4", visible)
            self.assertIn('"incomplete":true', visible)
            self.assertLessEqual(engine.last_compaction["after"], 7168)
