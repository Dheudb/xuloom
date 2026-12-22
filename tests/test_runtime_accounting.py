"""Reliability of request accounting, recorded turns and large Scaling catalogs."""
import argparse
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_replay_eval import Isolated
from xuloom import QueryEngine, ToolCall, model_response
from xuloom.scaling import cli
from xuloom.scaling.control import Controller
from xuloom.scaling.store import Store
from xuloom.testing import EvalCase, ReplayModel, ScriptedModel, run_eval


class AccountingTests(Isolated):
    async def test_failure_counts_without_a_usage_event(self):
        with ScriptedModel([]) as model:
            case = EvalCase("error", "test", checks=[{"type": "max_requests", "value": 0}])
            result = (await run_eval([case], model.config(self.base))).cases[0]
            self.assertEqual(len(model.requests), 1)
            self.assertEqual(result.requests, 1)
            self.assertFalse(result.passed)
            self.assertEqual(result.responses, 0)

    async def test_second_attempt_after_tool_failure_and_preflight_stop(self):
        call = ToolCall("one", "file_read_tool", {"file_path": "absent.txt"})
        with ScriptedModel([model_response(tool_calls=[call], input_tokens=3, output_tokens=1)]) as model:
            case = EvalCase("second", "test", checks=[{"type": "max_requests", "value": 1}])
            result = (await run_eval([case], model.config(self.base))).cases[0]
            self.assertEqual(result.requests, 2)
            self.assertEqual(result.responses, 1)
            self.assertEqual(result.input_tokens, 3)
            self.assertFalse(result.passed)
            blocked = (await run_eval([case], model.config(self.base, max_cost_usd=1))).cases[0]
            self.assertEqual(blocked.reason, "cost_limit")
            self.assertEqual(blocked.requests, 0)
            self.assertEqual(len(model.requests), 2)

    async def test_replay_retains_usage_without_unpriced_or_billed_turns(self):
        tape = [{"turn": 1, "response": {"stop_reason": "end_turn",
                 "content": [{"type": "text", "text": "ok"}],
                 "usage": {"input_tokens": 100, "output_tokens": 10}}}]
        for prices in ({"recorded": {"input": 1, "output": 2}}, {}):
            with self.subTest(prices=prices), ReplayModel(tape) as model:
                from tests.test_observability import Collect
                trace = Collect()
                config = model.config(self.base, model="recorded", model_prices=prices, max_cost_usd=0.00001,
                                      trace_exporters=(trace,))
                async with QueryEngine(config) as engine:
                    events = [event async for event in engine.submit_message("hello", sys_print_callback=lambda *_: None)]
                    self.assertTrue(events[-1]["result"]["ok"], events[-1])
                    usage = next(event for event in events if event["type"] == "token_usage")
                    self.assertTrue(usage["replayed"])
                    self.assertTrue(trace.by_kind("model")[0].attributes["xuloom.replayed"])
                    self.assertEqual(engine.cost_meter.task_usd, 0)
                    self.assertEqual(engine.cost_meter.task_unpriced, 0)
                    self.assertEqual(engine.session_token_usage["input_tokens"], 100)
                    self.assertEqual(engine.session_token_usage["output_tokens"], 10)
                    self.assertEqual(engine.session_cost["unpriced_requests"], 0)
                    self.assertEqual(engine.token_usage_history[0]["cost_amount"], 0)
                    self.assertTrue(engine.token_usage_history[0]["replayed"])

    async def test_named_script_is_still_priced(self):
        with ScriptedModel([model_response(text="ok", input_tokens=100, output_tokens=10)],
                           name="replay-name-only") as model:
            config = model.config(self.base, model="m", model_prices={"m": {"input": 1, "output": 2}})
            async with QueryEngine(config) as engine:
                await engine.run("hello", sys_print_callback=lambda *_: None)
                self.assertAlmostEqual(engine.cost_meter.task_usd, 0.00012)


class ScalingCatalogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / "store.db")
        self.control = Controller(store=self.store, local=object())
        with self.store.connection() as db, patch("xuloom.scaling.store.time.time", return_value=10):
            for n in range(1002):
                self.store.put_db(db, "run", {"id": f"r{n:04}", "status": "running"})

    async def test_newest_runs_precede_limit_and_pages_include_ties(self):
        with patch.object(self.control, "view", lambda row: row["id"]):
            self.store.put("run", {"id": "r0001", "status": "completed"})
            first = await self.control.dispatch("list", {})
            self.assertEqual(len(first), 1000)
            self.assertEqual(first[:3], ["r0001", "r1001", "r1000"])
            last = await self.control.dispatch("list", {"offset": 1000, "limit": 2})
            self.assertEqual(last, ["r0002", "r0000"])
            self.assertEqual(len(set(first + last)), 1002)
            with self.assertRaises(ValueError):
                await self.control.dispatch("list", {"limit": 1001})

    async def test_cli_forwards_pagination(self):
        parser = argparse.ArgumentParser()
        cli.add_parser(parser.add_subparsers())
        args = parser.parse_args(["scaling", "list", "--offset", "1000", "--limit", "25", "--json"])
        with patch("xuloom.scaling.control.invoke", return_value=[]) as invoke:
            await cli.dispatch(args, None)
            invoke.assert_awaited_once_with("list", {"offset": 1000, "limit": 25})

    async def test_real_page_uses_one_read_snapshot_and_keeps_secrets_private(self):
        import sqlite3
        with self.store.connection() as db:
            for n in range(5):
                self.store.put_db(db, "run", {"id": f"real{n}", "status": "completed",
                    "token": "private", "nodes": [{"id": "local", "profile": "private"}]})
        with patch("xuloom.scaling.store.sqlite3.connect", wraps=sqlite3.connect) as connect:
            rows = await self.control.dispatch("list", {"limit": 5})
            self.assertEqual(connect.call_count, 1)
        self.assertEqual(len(rows), 5)
        self.assertNotIn("private", str(rows))
        self.assertIn("budget_usage", rows[0])
        self.assertIn("groups", rows[0])
        self.store.put("run", {"id": "later", "status": "running"})

    async def test_scheduling_rotates_past_first_thousand(self):
        visited = set()

        async def tick(row):
            visited.add(row["id"])
            self.control.busy.discard(row["id"])

        with patch.object(self.control, "tick_guard", tick):
            for _ in range(2):
                self.control.schedule()
                self.assertLessEqual(len(self.control.busy), 1000)
                await asyncio.gather(*self.control.jobs.values())
                self.control.jobs.clear()
        self.assertEqual(len(visited), 1002)
