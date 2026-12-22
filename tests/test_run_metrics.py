"""Controlled runs exercise policy at the model boundary and content-free measurements."""
import asyncio
import json
import sys
import unittest

try:
    from tests.test_model_adapters import AdapterFixture
except ImportError:
    from tests.test_model_adapters import AdapterFixture
from xuloom.models import ToolCall, model_response


class MetricsRunTests(AdapterFixture):
    async def test_core_auto_keeps_limits_and_guides_only_independent_work(self):
        self.adapter.script = [model_response(text="simple")]
        async with self.engine(edition="core", collaboration_mode="auto") as engine:
            result = await engine.run("hello", sys_print_callback=lambda _: None)
            self.assertTrue(result.ok, result)
            self.assertEqual(engine.tool_context["collaboration"]["concurrency"], 4)
            self.assertEqual(engine.tool_context["collaboration_run"]["submitted"], 0)
            self.assertEqual(len(self.adapter.requests), 1)
            prompt = self.adapter.requests[0].system_prompt
            for concept in ("independent investigation", "disjoint", "verification", "simple", "budget"):
                self.assertIn(concept, prompt.lower())

    async def test_only_numbers_per_run_with_independent_timers_and_usage(self):
        async def delayed(_request):
            await asyncio.sleep(.025)
            return model_response(tool_calls=[ToolCall("private_id", "file_write_tool",
                                  {"file_path": "private_path", "content": "private_body"})],
                                  input_tokens=10, output_tokens=5, cache_read_input_tokens=6)
        self.adapter.script = [delayed, model_response(text="private_answer", input_tokens=13, output_tokens=3,
                                                     cache_creation_input_tokens=7),
                               model_response(text="ok", input_tokens=4, output_tokens=1)]
        spans = []
        class Recorder:
            def export(self, span):
                spans.append(span)
        async with self.engine(trace_exporters=[Recorder()]) as engine:
            events = [e async for e in engine.submit_message("private_input", sys_print_callback=lambda _: None)]
            self.assertTrue(events[-1]["result"]["ok"], events[-1])
            summary, = [e for e in events if e["type"] == "run_metrics"]
            self.assertNotIn("private", json.dumps(summary))
            self.assertTrue(all(type(value) in (int, float) for key, value in summary.items() if key != "type"))
            self.assertEqual(summary["model_requests"], 2)
            self.assertEqual(summary["input_tokens"], 23)
            self.assertEqual(summary["output_tokens"], 8)
            self.assertEqual(summary["cache_read_input_tokens"], 6)
            self.assertEqual(summary["cache_creation_input_tokens"], 7)
            self.assertEqual(summary["tool_calls"], 1)
            self.assertGreater(summary["tool_ms"], 0)
            self.assertGreater(summary["queue_ms"], 0)
            self.assertGreaterEqual(summary["model_ms"], 20)
            self.assertGreaterEqual(summary["elapsed_ms"], summary["model_ms"])
            self.assertEqual(spans[-1].attributes["xuloom.metrics.model_requests"], 2)
            self.assertIn("model_requests=2", engine.get_runtime_summary())
            await engine.run("new", sys_print_callback=lambda _: None)
            self.assertIn("model_requests=1", engine.get_runtime_summary())
            self.assertEqual(spans[-1].attributes["xuloom.metrics.tool_calls"], 0)

    async def test_commands_and_protocol_errors_are_separate_without_exporters(self):
        self.adapter.script = [
            model_response(tool_calls=[ToolCall("bad", "unknown_command", {"command": "ignored"})]),
            model_response(tool_calls=[ToolCall("safe", "command_tool", {"argv": [sys.executable, "-c", "raise SystemExit(7)"]})]),
            model_response(text="failure reported"),
            model_response(text="done"),
        ]
        async with self.engine() as engine:
            events = [e async for e in engine.submit_message("diagnose", sys_print_callback=lambda _: None)]
            summary, = [e for e in events if e["type"] == "run_metrics"]
            self.assertEqual(summary["command_starts"], 1)
            self.assertEqual(summary["command_failures"], 1)
            self.assertEqual(summary["command_failure_rate"], 1)
            self.assertEqual(summary["attempts"], 2)
            self.assertEqual(summary["protocol_errors"], 1)
            self.assertGreater(summary["command_duration_ms"], 0)
            self.assertGreater(summary["tool_ms"], 0)
            events = [e async for e in engine.submit_message("next", sys_print_callback=lambda _: None)]
            summary, = [e for e in events if e["type"] == "run_metrics"]
            self.assertEqual(summary["command_completions"], 0)
            self.assertEqual(summary["protocol_errors"], 0)

    async def test_agent_runs_keep_independent_measurements(self):
        self.adapter.script = [model_response(tool_calls=[ToolCall("a1", "spawn_agent",
                               {"prompt": "independent check", "description": "child"})], input_tokens=10, output_tokens=2)]
        self.adapter.script += [model_response(text="done", input_tokens=10, output_tokens=2) for _ in range(8)]
        runs = {}
        class Recorder:
            def export(self, span):
                if span.kind == "run":
                    runs[span.attributes["xuloom.agent_depth"]] = span.attributes
        async with self.engine(collaboration_mode="auto", trace_exporters=(Recorder(),)) as engine:
            result = await engine.run("delegate", sys_print_callback=lambda _: None)
            self.assertTrue(result.ok, result)
            self.assertEqual(set(runs), {0, 1})
            self.assertEqual(runs[0]["xuloom.metrics.delegation_submissions"], 1)
            self.assertEqual(runs[1]["xuloom.metrics.delegation_submissions"], 0)
            self.assertEqual(runs[1]["xuloom.metrics.model_requests"], 1)
            self.assertEqual(sum(row["xuloom.metrics.model_requests"] for row in runs.values()), len(self.adapter.requests))
            self.assertEqual(sum(row["xuloom.metrics.input_tokens"] for row in runs.values()), 10 * len(self.adapter.requests))

    async def test_cancelled_adapter_is_counted_and_context_released(self):
        started = asyncio.Event()
        async def pending(_request):
            started.set()
            await asyncio.Event().wait()
        self.adapter.script = [pending]
        spans = []
        class Recorder:
            def export(self, span):
                spans.append(span)
        async with self.engine(trace_exporters=(Recorder(),)) as engine:
            run = asyncio.create_task(engine.run("cancel", sys_print_callback=lambda _: None))
            await asyncio.wait_for(started.wait(), 5)
            run.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await run
            self.assertIsNone(engine._run_metrics)
            self.assertEqual(spans[-1].attributes["xuloom.metrics.model_requests"], 1)
            self.assertEqual(spans[-1].attributes["xuloom.metrics.model_errors"], 1)
            self.assertEqual(spans[-1].attributes["xuloom.metrics.input_tokens"], 0)

    async def test_legacy_empty_auxiliary_usage_does_not_block_model_call(self):
        self.adapter.script = [model_response(text="ok", input_tokens=3, output_tokens=1)]
        async with self.engine() as engine:
            engine.auxiliary_usage = None
            result = await engine.run("hello", sys_print_callback=lambda _: None)
            self.assertTrue(result.ok, result)
            self.assertIn("auxiliary_requests=0", engine.get_runtime_summary())

    async def test_fallback_counts_failed_attempt_but_no_extra_tokens(self):
        class Busy(Exception):
            status_code = 503
        self.adapter.script = [Busy("private"), model_response(text="ok", input_tokens=10, output_tokens=2)]
        async with self.engine(fallback_model="backup") as engine:
            events = [e async for e in engine.submit_message("hello", sys_print_callback=lambda _: None)]
            summary, = [e for e in events if e["type"] == "run_metrics"]
            self.assertEqual(summary["model_requests"], 2)
            self.assertEqual(summary["model_errors"], 1)
            self.assertEqual(summary["input_tokens"], 10)
            self.assertEqual(summary["tool_calls"], 0)


class CounterTests(unittest.TestCase):
    def test_incremental_events_are_filtered_and_recovery_rates_have_their_own_bases(self):
        from xuloom.observability.metrics import RunMetrics
        metrics = RunMetrics()
        metrics.observe(dict(type="tool_protocol_stats", attempts=5, raw_errors=4, alias_hits=1, repairs=2,
                             pre_execution_rejections=3, repeated_errors=1, protocol_errors=3, secret="never"))
        metrics.observe(dict(type="tool_protocol_stats", attempts=1, raw_errors=1, protocol_errors=1,
                             pre_execution_rejections=1, repeated_errors=1))
        metrics.observe(dict(type="tool_observation", repeats=3))
        metrics.observe(dict(type="loop_transition", reason="main_stalled"))
        metrics.observe(dict(type="context_compaction", status="running"))
        metrics.observe(dict(type="context_compaction", status="completed", elapsedMs=251))
        metrics.observe(dict(type="delivery_check", decision="retry"))
        metrics.observe(dict(type="delivery_check", decision="allow"))
        metrics.observe(dict(type="tool_protocol_stats", attempts="secret", raw_errors=-50))
        summary = metrics.snapshot()
        self.assertNotIn("secret", json.dumps(summary))
        self.assertEqual(summary["attempts"], 6)
        self.assertEqual(summary["raw_error_rate"], round(5 / 6, 6))
        self.assertEqual(summary["alias_rate"], round(1 / 6, 6))
        self.assertEqual(summary["rejection_rate"], round(4 / 6, 6))
        self.assertEqual(summary["repeat_error_rate"], .5)
        self.assertEqual(summary["repair_rate"], .5)
        self.assertEqual(summary["repeated_operations"], 3)
        self.assertEqual(summary["stalls"], 1)
        self.assertEqual(summary["compactions"], 1)
        self.assertEqual(summary["compaction_ms"], 251)
        self.assertEqual(summary["delivery_checks"], 2)
        self.assertEqual(summary["delivery_retries"], 1)
