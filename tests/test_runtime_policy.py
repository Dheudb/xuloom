"""Runtime controls and progress signals tested without a network provider."""
import asyncio
from contextlib import asynccontextmanager
import dataclasses
import hashlib
import json
import threading
import os
import sys
from unittest.mock import AsyncMock, patch

from tests.test_model_adapters import AdapterFixture
from xuloom.agents.progress import observation_fields, observe
from xuloom.context.delivery import execution_evidence, review_delivery
from xuloom.core.hooks import StopHookDecision
from xuloom.core.engine_config import EngineConfig
from xuloom.core.messages import create_user_message
from xuloom.features.session_summary import human_turn
from xuloom.models import ToolCall, model_response


def evidence(engine, n, digest, *, owner="request", **extra):
    identity = str(n)
    engine.recent_tool_activity.insert(0, {"tool_use_id": identity, "user_turn_id": owner,
        "tool_name": "web_search_tool", "observation_digest": digest, "status": "ok"})
    return [{"tool_use_id": identity, **extra}]


@asynccontextmanager
async def worker_engine(fixture, **kwargs):
    engine = fixture.engine(agent_depth=1, **kwargs)
    try:
        async with engine:
            engine.tool_context["delegation"] = {"role_definition": {"read_only": True}}
            yield engine
    finally:
        engine.session_manager.release_writer()


class ProgressSignalTests(AdapterFixture):
    async def test_independent_negative_web_searches_do_not_stop_a_worker(self):
        results = {"ok": False, "is_error": True, "metadata": {"code": "no_results"},
                   "content": "No usable results."}
        async with worker_engine(self) as engine:
            state = {}
            for n in range(8):
                digest = observation_fields(engine, "web_search_tool", {"query": f"query {n}"}, results, "error")
                batch = evidence(engine, n, digest["observation_digest"])
                self.assertIsNone(await observe(engine, batch, state, turn=n))
            self.assertNotIn("worker_stall_count", state)
            self.assertEqual(observation_fields(engine, "web_search_tool", {"query": "query 7"}, results, "error"), digest)

    async def test_cached_receipts_cannot_trigger_a_worker_stop(self):
        async with worker_engine(self) as engine:
            state = {}
            batch = evidence(engine, 0, "earlier")
            await observe(engine, batch, state, turn=0)
            for n in range(1, 8):
                self.assertIsNone(await observe(engine, [{**batch[0], "_cached": True}], state, turn=n))
            self.assertNotIn("worker_stall_count", state)

    async def test_incomplete_observations_do_not_exhaust_a_worker(self):
        async with worker_engine(self) as engine:
            state = {}
            await observe(engine, evidence(engine, 0, "seen"), state, turn=0)
            cases = [("cancelled", "delivered"), ("interrupted", "delivered"),
                     ("uncertain", "failed"), ("success", "filtered"), ("success", "failed")]
            for n, (execution, delivery) in enumerate(cases, start=1):
                row = evidence(engine, n, "seen", execution_status=execution, delivery_status=delivery)
                self.assertIsNone(await observe(engine, row, state, turn=n))
            self.assertNotIn("worker_stall_count", state)

    def test_malformed_command_diagnostics_are_optional(self):
        for result in ('{"status": []}', "[" * 5000):
            with self.subTest(size=len(result)):
                self.assertEqual(observation_fields(None, "command_tool", {}, result, "error"), {})

    async def test_correcting_a_deadline_changes_the_launch_attempt(self):
        def fail(deadline):
            return observation_fields(None, "command_tool", {"command": "example", "timeout_ms": deadline},
                                      json.dumps({"status": "timed_out", "id": "ephemeral"}), "error")
        self.assertNotEqual(fail(10), fail(1000))
        self.assertEqual(fail(10), fail(10))

    async def test_queued_steering_takes_precedence_over_readonly_block(self):
        async with worker_engine(self) as engine:
            state = {}
            for n in range(5):
                self.assertIsNone(await observe(engine, evidence(engine, n, "same"), state, turn=n))
            engine.user_inbox = [{"id": "new", "text": "Use different terms."}]
            self.assertIsNone(await observe(engine, evidence(engine, 5, "same"), state, turn=5))
            self.assertNotIn("worker_stall_count", state)

    async def test_mailbox_or_cancellation_during_observation_has_priority(self):
        for action in ("mailbox", "abort"):
            with self.subTest(action=action):
                async with worker_engine(self) as engine:
                    state = {}
                    for n in range(5):
                        self.assertIsNone(await observe(engine, evidence(engine, n, "same"), state, turn=n))

                    async def interrupt(callback, event):
                        if action == "abort":
                            engine.abort_event.set()
                        else:
                            engine.tool_context["delegated_mailbox"] = lambda: [{"id": "new"}]

                    with patch.object(engine, "_emit_stream_event", interrupt):
                        self.assertIsNone(await observe(engine, evidence(engine, 5, "same"), state, turn=5))
                    self.assertNotIn("worker_stall_count", state)

    async def test_background_workflow_signal_arriving_before_final_is_observed(self):
        skill = self.root / "work/.xuloom/skills/checked"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: checked\ndescription: Fixture.\nmetadata:\n"
            "  xuloom:\n    completion-protocol: workflow-json-v1\n---\nRead the status.", encoding="utf-8")
        signal = json.dumps({"run_handle": "job", "workflow_finished": False})
        launch = {"action": "start", "argv": [sys.executable, "-c", f"input();print({signal!r})"],
                  "keep_stdin_open": True, "wait_ms": 0, "max_bytes": 4}
        async with self.engine() as engine:
            manager = engine.tool_context["command_sessions"]

            async def late_status(request):
                key, = manager.records
                self.assertEqual(manager.records[key]["status"], "running")
                await manager.write(key, engine.agent_id, "go\n", eof=True)
                snapshot = await manager.poll(key, engine.agent_id, 10000)
                self.assertEqual(snapshot["status"], "completed")
                return model_response(text="I will check next.")

            self.adapter.script = [model_response(tool_calls=[ToolCall("job1", "command_tool", launch)]),
                                   late_status, model_response(text="Checking."), model_response(text="Done.")]
            outcome = await engine.run("Run the workflow.", selected_skills=["checked"], sys_print_callback=lambda _: None)
            self.assertEqual(outcome.reason, "workflow_incomplete", outcome)
            self.assertEqual(len(manager.records), 1)
            self.assertEqual(len(self.adapter.requests), 4)
            self.assertIn("job", engine.tool_context["workflow_completion"].pending)

    async def test_deferred_workflow_rechecks_scope_and_both_logs_after_restore(self):
        from xuloom.features.workflow_completion import WorkflowCompletion
        from xuloom.utils.command_sessions import CommandSessions

        manager = CommandSessions(self.root / "commands")
        manager.root.mkdir(exist_ok=True)
        guard = WorkflowCompletion()
        guard.activate({"completion_protocol": guard.PROTOCOL})
        signals = {"other": ("worker", True), "truncated": ("main", True),
                   "done": ("main", True), "start": ("main", False)}
        for identity, (owner, finished) in signals.items():
            guard.running_commands[identity] = None
            text = json.dumps({"run_handle": "job", "workflow_finished": finished}).encode()
            (manager.root / (identity + ".stdout")).write_bytes(text)
            manager.records[identity] = {"id": identity, "owner": owner, "status": "completed",
                "stdout_bytes": len(text), "stderr_bytes": int(identity == "truncated"),
                "finished_at": 2 if finished else 1, "exit_code": 0}

        restored = WorkflowCompletion()
        restored.restore(guard.export_state())
        restored.refresh(manager, "main")
        self.assertFalse(restored.pending)
        self.assertEqual(restored.seen_commands, {"start", "done"})
        self.assertFalse(restored.running_commands)
        guard.reset()
        self.assertFalse(guard.running_commands)

    async def test_delivery_gap_is_not_an_execution_failure(self):
        async with self.engine() as engine:
            engine.messages.append(create_user_message("check artifacts"))
            owner = human_turn(engine.messages)
            engine.recent_tool_activity.extend(
                {"tool_use_id": str(n), "user_turn_id": owner, "tool_name": "command_tool",
                 "status": "error", "execution_status": "success", "delivery_status": "failed",
                 "command_status": {"id": str(n), "status": "completed", "exit_code": 0}}
                for n in range(3)
            )
            decision = await review_delivery(engine, StopHookDecision("allow"), {}, 1, None)
            self.assertEqual(decision.behavior, "retry")
            self.assertNotIn("operation or command failed", decision.reason)
            self.assertIn("delivery", decision.reason.lower())
            latest = execution_evidence(engine, [owner])["recent_receipts_newest_first"][0]
            self.assertEqual(latest["execution_status"], "success")
            self.assertEqual(latest["delivery_status"], "failed")


class RuntimePolicyTests(AdapterFixture):
    async def test_immutable_per_engine_configuration_and_public_dump(self):
        from xuloom.core.runtime_policy import RuntimePolicy
        policy = RuntimePolicy(max_turns=14)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            setattr(policy, "max_turns", 4)
        for key, value in (("max_turns", True), ("main_stall_interval", 0), ("observation_limit", -2),
                           ("worker_block_after", 3), ("prior_turn_receipts", 1.5), ("spill_threshold_chars", 0)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                RuntimePolicy(**{key: value})
        with self.assertRaises(TypeError):
            EngineConfig(runtime_policy={})
        async with self.engine(runtime_policy=policy) as first, self.engine() as second:
            self.assertIs(first.tool_context["runtime_policy"], policy)
            self.assertEqual(json.loads(json.dumps(first.config.to_public_dict()))["runtime_policy"]["max_turns"], 14)
            with patch.dict(os.environ, {"XULOOM_MAX_TURNS": ""}):
                self.assertEqual(first._build_loop_state()["max_turns"], 14)
                self.assertEqual(second._build_loop_state()["max_turns"], 1000)
                with patch.dict(os.environ, {"XULOOM_MAX_TURNS": "unlimited"}):
                    self.assertIsNone(first._build_loop_state()["max_turns"])
                    first._max_turns_override = 6
                    self.assertEqual(first._build_loop_state()["max_turns"], 6)

    async def test_retention_and_archive_thresholds_apply_to_only_one_engine(self):
        from tests.test_tool_recovery import RecordTool
        from xuloom import RuntimePolicy

        small = RuntimePolicy(prior_turn_receipts=1, spill_threshold_chars=20)
        async with self.engine(extra_tools=[RecordTool()], runtime_policy=small) as first, self.engine(
                extra_tools=[RecordTool()]) as second:
            for engine in (first, second):
                for turn in range(2):
                    engine.messages.append(create_user_message(f"request {turn}"))
                    for call in range(2):
                        record = await engine._execute_tool_wrapper({"id": f"{turn}-{call}", "name": "record_tool",
                            "input": {"value": "x" * 30}}, lambda _: None)
                        self.assertFalse(record["is_error"], record)
                        self.assertEqual("content_spilled" in record["content"], engine is first)
            self.assertEqual([row["tool_use_id"] for row in first.recent_tool_activity], ["1-1", "1-0", "0-1"])
            self.assertEqual(len(second.recent_tool_activity), 4)

    async def test_subagent_inherits_parent_thresholds(self):
        from xuloom.core.engine import QueryEngine
        from xuloom.core.runtime_policy import RuntimePolicy
        policy = RuntimePolicy(max_turns=42, observation_limit=7)
        original = QueryEngine._build_loop_state
        captured = []

        def record(child):
            captured.append((child.agent_depth, child.config.runtime_policy))
            return original(child)

        self.adapter.script = [model_response(text="done")]
        async with self.engine(collaboration_mode="auto", runtime_policy=policy) as engine:
            with patch.object(QueryEngine, "_build_loop_state", record):
                result = await engine.available_tools["agent_tool"]._run_single_subagent(
                    task="check", allowed_tools=["file_read_tool"], inherit_context=False,
                    parent_depth=0, parent_agent_id=engine.agent_id)
            self.assertEqual(result["status"], "completed", result)
            self.assertIn((1, policy), captured)

    async def test_large_hash_is_offloaded_without_moving_engine_access(self):
        from xuloom.agents.progress import observation_fields_async
        owner = threading.get_ident()
        payload = "문" * (64 * 1024 + 1)
        images = [{"type": "image", "source": {"media_type": "image/png", "data": "a" * 100000}}]
        threads = []
        original = hashlib.sha256

        def record(*args):
            threads.append(threading.get_ident())
            return original(*args)

        async with self.engine() as engine:
            with patch("xuloom.agents.progress.hashlib.sha256", record), patch.object(
                engine.file_state_cache, "get_entry", side_effect=lambda _: self.assertEqual(owner, threading.get_ident())
            ):
                for body in (payload, images):
                    args = (engine, "file_read_tool", {"file_path": "doc"}, body, "ok")
                    expected = observation_fields(*args)
                    self.assertEqual(await observation_fields_async(*args), expected)
                    self.assertNotEqual(threads[-1], owner)
                await observation_fields_async(engine, "web_fetch_tool", {}, "short", "ok")
                self.assertEqual(threads[-1], owner)

    async def test_configurable_observation_window_and_warning_cadence(self):
        from xuloom.core.runtime_policy import RuntimePolicy
        policy = RuntimePolicy(main_stall_after=2, main_stall_interval=4, observation_limit=2)
        async with self.engine(runtime_policy=policy) as engine:
            state = {}
            for n, value in enumerate("abcaaaaa"):
                self.assertIsNone(await observe(engine, evidence(engine, n, value), state, turn=n))
                self.assertLessEqual(len(state["observations"]), 2)
            self.assertEqual([e["turn"] for e in engine.loop_transition_history if e["reason"] == "main_stalled"], [7, 5])

    async def test_worker_awaits_its_configured_warning_checkpoint(self):
        from xuloom.core.runtime_policy import RuntimePolicy
        policy = RuntimePolicy(worker_stall_after=2, worker_block_after=4)
        async with worker_engine(self, runtime_policy=policy) as engine:
            entered, release = asyncio.Event(), asyncio.Event()
            async def save():
                entered.set()
                await release.wait()
                return True
            state = {}
            for n in range(2):
                self.assertIsNone(await observe(engine, evidence(engine, n, "one"), state, turn=n))
            with patch.object(engine, "_persist_checkpoint", AsyncMock(side_effect=save)):
                warning = asyncio.create_task(observe(engine, evidence(engine, 2, "one"), state, turn=2))
                try:
                    await asyncio.wait_for(entered.wait(), 3)
                    self.assertFalse(warning.done())
                finally:
                    release.set()
                    await warning
            self.assertIsNone(await observe(engine, evidence(engine, 3, "one"), state, turn=3))
            self.assertEqual((await observe(engine, evidence(engine, 4, "one"), state, turn=4)).reason, "blocked")

    async def test_cutoff_escalation_does_not_cap_protocol_corrections(self):
        from xuloom.core.runtime_policy import RuntimePolicy
        async with self.engine(runtime_policy=RuntimePolicy(output_escalation_after=1)) as engine:
            state = engine._build_loop_state()
            await engine._recover_max_tokens([], state, 1, lambda _: None, None)
            self.assertEqual(state["max_tokens_escalations"], 1)
            self.adapter.script = [model_response(tool_calls=[ToolCall(f"id-{i}", "file_read_tool", {})])
                                   for i in range(4)] + [model_response(text="I need a path.")]
            result = await engine.run("Read it.", sys_print_callback=lambda _: None)
            self.assertTrue(result.ok)
            self.assertEqual(len(self.adapter.requests), 5)
