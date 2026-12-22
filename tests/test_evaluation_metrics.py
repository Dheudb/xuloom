"""Evaluation counts only confirmed activity and never exports model-controlled labels."""
import asyncio
import json
from types import SimpleNamespace

from tests.test_model_adapters import AdapterFixture
from xuloom.models import ToolCall, model_response
from xuloom.observability import metrics


class EvaluationTests(AdapterFixture):
    async def test_only_started_handlers_count_and_costs_reset(self):
        self.adapter.script = [
            model_response(tool_calls=[ToolCall("a", "no_such_action", {"file_path": "private", "content": "x"})]),
            model_response(tool_calls=[ToolCall("b", "write_file", {"file_path": "private", "content": "x"})]),
            model_response(text="ok"),
            model_response(text="ok"),
        ]
        async with self.engine(model_prices={"*": {"input": 1, "output": 2, "currency": "CNY"}}) as engine:
            events = [e async for e in engine.submit_message("private", sys_print_callback=lambda _: None)]
            stats, = [e for e in events if e["type"] == "run_metrics"]
            self.assertEqual(stats["tool_calls"], 2)
            self.assertEqual(stats["tool_executions"], 1)
            self.assertEqual(stats["unknown_tool_calls"], 1)
            self.assertEqual(stats["compatibility_repairs"], 1)
            self.assertEqual(stats["repairs"], 1)
            self.assertEqual(stats["task_completed"], 1)
            self.assertGreater(stats["persistence_ms"], 0)
            self.assertGreater(stats["cost_cny"], 0)
            self.assertEqual(stats["cost_usd"], 0)
            self.assertNotIn("private", json.dumps(stats))
            prior = stats["cost_cny"]
            await engine.run("second", sys_print_callback=lambda _: None)
            exported = metrics.last_run_metrics(engine)
            self.assertEqual(exported["tool_executions"], 0)
            self.assertAlmostEqual(exported["cost_cny"] + prior, engine.session_cost["amounts"]["CNY"])
            exported.clear()
            self.assertEqual(metrics.last_run_metrics(engine)["task_completed"], 1)
            original = engine.session_id
            engine.session_id = "other"
            self.assertEqual(metrics.last_run_metrics(engine), {})
            engine.session_id = original

    async def test_cached_error_cancel_and_archive_failure_are_distinct(self):
        @metrics.measure_tool
        async def invoke(engine, call):
            if call.get("start"):
                metrics.tool_started(engine)
            if call.get("cancel"):
                raise asyncio.CancelledError()
            return call

        async with self.engine() as engine:
            with metrics.measure_run(engine) as run:
                for row in [
                    dict(start=True, execution_status="success", delivery_status="failed", is_error=True),
                    dict(start=True, execution_status="failed", error_code="private filename", is_error=True),
                    dict(execution_status="failed", _cached=True, is_error=True),
                    dict(execution_status="not_executed", error_code="permission_denied", is_error=True),
                    dict(execution_status="uncertain", execution_started=False, is_error=True),
                ]:
                    await invoke(engine, row)
                with self.assertRaises(asyncio.CancelledError):
                    await invoke(engine, dict(start=True, cancel=True))
                run.finish(SimpleNamespace(status="cancelled", reason="cancelled"))
            stats = run.snapshot()
            self.assertEqual(stats["tool_calls"], 6)
            self.assertEqual(stats["tool_executions"], 3)
            self.assertEqual(stats["tool_execution_failures"], 1)
            self.assertEqual(stats["tool_cancellations"], 1)
            self.assertEqual(stats["tool_uncertain"], 1)
            self.assertEqual(stats["artifact_delivery_failures"], 1)
            self.assertEqual(stats["permission_denials"], 1)
            self.assertEqual(stats["cached_receipts"], 1)
            self.assertNotIn("private", json.dumps(stats))

    async def test_nested_writes_count_once_and_agent_results_stop_with_run(self):
        async with self.engine() as engine:
            ended = asyncio.Event()
            async def late():
                await ended.wait()
                metrics.record_agent_result("completed")
            with metrics.measure_run(engine) as run:
                with metrics.measure_persistence(engine):
                    with metrics.measure_persistence(engine) as check:
                        check.failed = True
                with self.assertRaises(OSError):
                    with metrics.measure_persistence(engine):
                        raise OSError("private")
                metrics.record_agent_result("completed")
                metrics.record_agent_result("cancelled")
                task = asyncio.create_task(late())
            ended.set()
            await task
            stats = run.snapshot()
            self.assertEqual(stats["persistence_calls"], 2)
            self.assertEqual(stats["persistence_failures"], 2)
            self.assertEqual(stats["agent_completed"], 1)
            self.assertEqual(stats["agent_cancelled"], 1)


    async def test_parser_failure_has_separate_format_diagnostics(self):
        from xuloom.protocols.dsml import ToolProtocolError
        self.adapter.script = [
            ToolProtocolError("private", code="invalid_json_arguments", tool_name="Read", raw_text="private"),
            model_response(text="ok"),
        ]
        async with self.engine() as engine:
            await engine.run("private", sys_print_callback=lambda _: None)
            stats = metrics.last_run_metrics(engine)
            self.assertEqual(stats["invalid_json"], 1)
            self.assertEqual(stats["parser_rejections"], 1)
            self.assertEqual(stats["tool_executions"], 0)
            self.assertEqual(stats["compatibility_repairs"], 0)
            self.assertNotIn("private", json.dumps(stats))

    async def test_repeat_counter_is_bounded_and_never_exports_digests(self):
        from xuloom.core.runtime_policy import RuntimePolicy

        @metrics.measure_tool
        async def invoke(engine, call):
            metrics.tool_started(engine, call["digest"])
            return dict(execution_started=True, execution_status="success")

        async with self.engine() as engine:
            engine.config = engine.config.replace(runtime_policy=RuntimePolicy(observation_limit=2))
            with metrics.measure_run(engine) as run:
                for digest in ("a", "b", "a", "c", "b"):
                    await invoke(engine, {"digest": digest * 64})
                self.assertEqual(len(run._fingerprints), 2)
            self.assertEqual(run.snapshot()["repeated_tool_calls"], 1)
            self.assertEqual(run.snapshot()["tool_executions"], 5)
            self.assertNotIn("a" * 64, json.dumps(run.snapshot()))
            self.assertFalse(run._fingerprints)

    async def test_callback_steering_counts_applied_messages_once(self):
        from xuloom.core.steering import enqueue
        async with self.engine() as engine:
            events = []
            engine.tool_context["capability_event"] = events.append
            async def incoming(_request):
                enqueue(engine, "private")
                return model_response(text="initial")
            self.adapter.script = [incoming, model_response(text="done")]
            await engine.run("start", sys_print_callback=lambda _: None)
            self.assertEqual(metrics.last_run_metrics(engine)["human_interventions"], 1)
            self.assertEqual(sum(e["type"] == "user_input_applied" for e in events), 1)


    async def test_no_success_credit_for_pending_uncertain_or_undelivered_receipts(self):
        from xuloom.core.tool_feedback import _digest, _repairs
        for receipt in [
            {"execution_status": "running"},
            {"execution_status": "uncertain"},
            {"execution_status": "success", "delivery_status": "failed"},
            {"execution_status": "success", "execution_started": False},
        ]:
            state = {"pending": [{"method": "tool", "match": _digest("Read"), "group": "previous"}], "edits": []}
            self.assertEqual(_repairs(state, [({"name": "Read"}, receipt)]), 0, receipt)

    async def test_agent_result_and_run_cost_keep_their_owners(self):
        self.adapter.script = [model_response(tool_calls=[ToolCall("child", "spawn_agent",
                              {"prompt": "separate", "description": "independent check"})])]
        self.adapter.script.extend(model_response(text="ok") for _ in range(8))
        async with self.engine(collaboration_mode="auto") as engine:
            result = await engine.run("delegate", sys_print_callback=lambda _: None)
            stats = metrics.last_run_metrics(engine)
            self.assertTrue(result.ok)
            self.assertEqual(stats["delegation_submissions"], 1)
            self.assertEqual(stats["agent_completed"], 1)
            self.assertEqual(stats["agent_failed"], 0)

    async def test_concurrent_persistence_is_not_deduplicated_by_a_parent_task_context(self):
        async with self.engine() as engine:
            async def write():
                with metrics.measure_persistence(engine):
                    await asyncio.sleep(0)
            with metrics.measure_run(engine) as run:
                with metrics.measure_persistence(engine):
                    task = asyncio.create_task(write())
                    await task
            self.assertEqual(run.snapshot()["persistence_calls"], 2)
