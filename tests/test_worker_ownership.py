"""Worker scheduling and model-facing lifecycle invariants, no live providers."""
import asyncio
import json
import unittest
from unittest.mock import patch

try:
    import tests.test_agent_lifecycle as lifecycle
except ImportError:
    from tests import test_agent_lifecycle as lifecycle
from xuloom.agents.tasks import SubagentTasks
from xuloom.core.engine import QueryEngine
from xuloom.core.run_result import RunResult
from xuloom.core.tool_names import discovery


class CancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_stop_and_close_cannot_cancel_the_same_cleanup_twice(self):
        workers = SubagentTasks()
        active, cleaning, resume, released = (asyncio.Event() for _ in range(4))

        async def work():
            active.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaning.set()
                await resume.wait()
                released.set()

        workers.launch("one", work())
        await active.wait()
        stop = asyncio.create_task(workers.cancel("one"))
        await cleaning.wait()
        close = asyncio.create_task(workers.close())
        await asyncio.sleep(0)
        resume.set()
        await asyncio.gather(stop, close)
        self.assertTrue(released.is_set())
        self.assertFalse(workers.has_unsettled_work())

    async def test_cancelling_the_stop_waiter_does_not_interrupt_cleanup(self):
        workers = SubagentTasks()
        active, cleaning, resume, released = (asyncio.Event() for _ in range(4))

        async def work():
            active.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaning.set()
                await resume.wait()
                released.set()

        workers.launch("one", work())
        await active.wait()
        stop = asyncio.create_task(workers.cancel("one"))
        await cleaning.wait()
        stop.cancel()
        await asyncio.sleep(0)
        resume.set()
        with self.assertRaises(asyncio.CancelledError):
            await stop
        self.assertEqual((await workers.cancel("one"))["status"], "cancelled")
        self.assertTrue(released.is_set())


class DelegationTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = lifecycle.LifecycleTests.asyncSetUp
    asyncTearDown = lifecycle.LifecycleTests.asyncTearDown
    make_engine = lifecycle.LifecycleTests.make_engine

    async def test_late_settlement_after_final_checkpoint_avoids_an_extra_request(self):
        from types import SimpleNamespace as NS
        from xuloom.core.engine_parts import loop

        pending, calls = [], []
        original = loop.finish_run_async

        async def request(**kwargs):
            calls.append(1)
            return NS(content=[NS(type="text", text="Answer")], stop_reason="end_turn", usage=None), [], False

        async def checkpoint(*args, **kwargs):
            result = await original(*args, **kwargs)
            if result.ok and len(calls) == 1:
                pending.append({"id": "nudge", "kind": "settle", "text": "Return what you have"})
            return result

        def acknowledge(identities):
            pending[:] = [row for row in pending if row["id"] not in identities]

        self.engine.tool_context["delegated_mailbox"] = lambda: list(pending)
        self.engine.tool_context["ack_delegated_mailbox"] = acknowledge
        with patch.object(loop, "finish_run_async", checkpoint), patch.object(self.engine, "_stream_model_response", request):
            result = await self.engine.run("Give findings", sys_print_callback=lambda _: None)
        self.assertTrue(result.ok, result)
        self.assertEqual(len(calls), 1)
        self.assertEqual(pending, [])

    async def test_pipeline_cancellation_after_admission_before_receipt(self):
        started, admitted = asyncio.Event(), asyncio.Event()
        context = self.engine.tool_context
        self.engine.permission_manager.approval_policy.set_mode("full")

        async def blocked_child(child, user_input, sys_print_callback):
            started.set()
            await asyncio.Event().wait()

        async def withheld_receipt(action, **kwargs):
            result = await self.engine.agents(action, **kwargs)
            if action == "spawn" and result["ok"]:
                admitted.set()
                await asyncio.Event().wait()
            return result

        previous = context["coordinate_agents"]
        context["coordinate_agents"] = withheld_receipt
        try:
            with patch.object(QueryEngine, "run", blocked_child):
                pipeline = asyncio.create_task(self.tool.execute(action="pipeline", run_id="one",
                    items=[{"id": "item", "input": "data"}], stages=[{"id": "read", "prompt": "read"}]))
                try:
                    await asyncio.wait_for(asyncio.gather(admitted.wait(), started.wait()), 20)
                finally:
                    pipeline.cancel()
                    await asyncio.gather(pipeline, return_exceptions=True)
                self.assertFalse(context["subagent_tasks"].running)
                self.assertFalse(context["pipeline_active"])
                self.assertEqual([row["status"] for row in self.engine.subagent_registry], ["cancelled"])
        finally:
            context["coordinate_agents"] = previous

    async def test_cancel_preserves_one_terminal_phase_and_receipt(self):
        ready = asyncio.Event()
        children = []

        async def run(child, user_input, sys_print_callback):
            children.append(child)
            ready.set()
            await asyncio.Event().wait()

        with patch.object(QueryEngine, "run", run):
            await self.tool.execute(prompt="bounded work", run_in_background=True)
            await asyncio.wait_for(ready.wait(), 15)
            identity = children[0].agent_id
            reply = json.loads(await self.tool.execute(action="cancel", agent_id=identity))
            self.assertEqual(reply["status"], "cancelled")
            self.assertTrue(children[0].client.is_closed())
            row = json.loads(await self.tool.execute(action="result", agent_id=identity))
            self.assertEqual(row["status"], "cancelled")
            self.assertEqual(row["phase"], "cancelled")
            self.assertEqual(row["receipt"]["status"], "cancelled")
            self.assertFalse(row["receipt"]["ok"])

    async def test_cleanup_error_closes_other_clients_and_invalidates_success(self):
        children, replacements = [], []

        async def failing_close():
            raise OSError("client teardown failed")

        async def run(child, user_input, sys_print_callback):
            children.append(child)
            replacements.append(patch.object(child.client, "close", failing_close))
            replacements[-1].start()
            return RunResult("answer", "completed", True)

        try:
            with patch.object(QueryEngine, "run", run):
                reply = json.loads(await self.tool.execute(prompt="bounded work", response_format="json"))
            self.assertEqual(reply["agents"][0]["status"], "crashed")
            self.assertTrue(children[0].compactor.client.is_closed())
            self.assertFalse(self.engine.client.is_closed())
            row = self.tool._worker(children[0].agent_id)
            self.assertEqual(row["status"], "crashed")
            self.assertEqual(row["phase"], "crashed")
            self.assertFalse(row["receipt"]["ok"])
        finally:
            for replacement in replacements:
                replacement.stop()
            for child in children:
                await child.aclose()

    async def test_foreground_join_distinguishes_individual_worker_cancellation(self):
        identities = []
        gate, ready = asyncio.Event(), asyncio.Event()

        async def run(child, user_input, sys_print_callback):
            identities.append(child.agent_id)
            if len(identities) == 2:
                ready.set()
            await gate.wait()
            return RunResult("independent finding", "completed", True)

        with patch.object(QueryEngine, "run", run):
            batch = asyncio.create_task(self.tool.execute(prompt="bounded work", count=2, response_format="json"))
            try:
                await asyncio.wait_for(ready.wait(), 10)
                await self.tool.execute(action="cancel", agent_id=identities[0])
                await asyncio.sleep(0)
                self.assertEqual(self.tool._worker(identities[1])["status"], "running")
                self.assertFalse(batch.done())
            finally:
                gate.set()
                await asyncio.gather(batch, return_exceptions=True)
            rows = json.loads(batch.result())["agents"]
            self.assertEqual([r["status"] for r in rows], ["cancelled", "completed"])
            self.assertEqual(rows[1]["result"], "independent finding")
            self.assertFalse(self.engine.tool_context["subagent_tasks"].completed())

    async def test_wait_does_not_consume_a_provisional_status_before_worker_settles(self):
        gate = asyncio.Event()
        workers = self.engine.tool_context["subagent_tasks"]
        self.engine.subagent_registry.append({"agent_id": "changing", "status": "completed"})

        async def work():
            await gate.wait()
            return {"agent_id": "changing", "status": "crashed", "result": "final cleanup failed"}

        workers.launch("changing", work())
        try:
            reply = json.loads(await self.tool.execute(action="wait", agent_id="changing", timeout_ms=0))
            self.assertFalse(reply["condition_met"])
            self.assertEqual(reply["pending_agent_ids"], ["changing"])
        finally:
            gate.set()
            await workers.tasks["changing"]
        self.assertEqual([row["status"] for row in workers.completed()], ["crashed"])

    async def test_initialization_failure_closes_only_the_new_worker(self):
        children = []

        def broken(child):
            children.append(child)
            raise ValueError("invalid role")

        with patch.object(self.tool, "_configure_subagent_permissions", broken):
            reply = json.loads(await self.tool.execute(prompt="bounded work", response_format="json"))
        self.assertEqual(reply["agents"][0]["status"], "crashed")
        self.assertEqual(len(children), 1)
        try:
            self.assertTrue(children[0].client.is_closed())
            self.assertTrue(children[0].compactor.client.is_closed())
            self.assertFalse(self.engine.client.is_closed())
        finally:
            await children[0].aclose()

    async def test_solo_does_not_advertise_saved_agent_activation_or_discovery(self):
        self.engine.activate_tools(["spawn_agent", "agent_tool"])
        self.engine.set_collaboration_mode("solo", persist=False)
        names = {tool["function"]["name"] for tool in self.engine._get_anthropic_tools_schema()}
        self.assertFalse(names & {"Agent", "ManageAgent", "spawn_agent", "agent_tool"})
        self.assertFalse(set(discovery(self.engine).tools) & {"spawn_agent", "agent_tool"})
        self.engine.set_collaboration_mode("auto", persist=False)
        names = {tool["function"]["name"] for tool in self.engine._get_anthropic_tools_schema()}
        self.assertTrue({"Agent", "ManageAgent"} <= names)

    async def test_solo_with_history_still_exposes_worker_inspection(self):
        self.engine.subagent_registry.append({"agent_id": "retained", "status": "completed"})
        self.engine.set_collaboration_mode("solo", persist=False)
        definitions = {tool["function"]["name"]: tool for tool in self.engine._get_anthropic_tools_schema()}
        actions = definitions["ManageAgent"]["function"]["parameters"]["properties"]["action"]
        self.assertTrue({"result", "list", "wait", "close"} <= set(actions["enum"]))
        self.assertFalse(set(actions["enum"]) & {"spawn", "resume_queue", "pipeline", "followup"})
        self.assertNotEqual(actions.get("default"), "spawn")
        self.assertEqual(json.loads(await self.tool.execute(action="result", agent_id="retained"))["status"], "completed")
