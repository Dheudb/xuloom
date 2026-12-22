"""Real engine barriers, including mutation cancellation and lost acknowledgements."""
import asyncio
from unittest.mock import patch

from tests.test_model_adapters import AdapterFixture
from xuloom import PersistenceError, tool
from xuloom.core.messages import create_user_message
from xuloom.core.session import SessionManager


def quiet(*_):
    pass


def call(name="mutate", key="op", **inputs):
    return {"id": key, "name": name, "input": inputs}


class ToolPublicationTests(AdapterFixture):
    async def test_revocation_while_saving_intent_prevents_mutation(self):
        effects = []

        @tool
        async def mutate():
            """Write once."""
            effects.append("effect")
            return "saved"

        async with self.engine(extra_tools=(mutate,)) as e:
            e.messages.append(create_user_message("write"))
            original = e._persist_checkpoint

            async def revoke():
                saved = await original()
                e.permission_manager.always_deny_tools.add("mutate")
                return saved

            with patch.object(e, "_persist_checkpoint", revoke):
                result = await e._execute_tool_wrapper(call(), quiet)
            self.assertEqual(effects, [])
            self.assertFalse(result["execution_started"])
            self.assertEqual(result["execution_status"], "not_executed")
            self.assertEqual(result["error_code"], "tool_scope_changed")

    async def test_after_effect_failure_is_distinct_from_rejection(self):
        effects = []

        @tool
        async def mutate():
            """Write once."""
            effects.append("effect")
            return "saved"

        async with self.engine(extra_tools=(mutate,)) as e:
            e.messages.append(create_user_message("write"))
            events = []
            e.tool_context["capability_event"] = events.append
            with patch.object(e, "persist_session_state", side_effect=[True, False]):
                with self.assertRaises(PersistenceError) as failure:
                    await e._execute_tool_wrapper(call(), quiet)
            self.assertTrue(failure.exception.execution_started)
            self.assertEqual(failure.exception.execution_status, "success")
            self.assertEqual(failure.exception.delivery_status, "failed")
            self.assertEqual(events[-1]["error_code"], "persistence_failure")
            refusal = await e._execute_tool_wrapper(call(), quiet)
            self.assertTrue(refusal["_not_executed"])
            self.assertEqual(refusal["error_code"], "uncertain_execution")
            self.assertEqual(effects, ["effect"])

    async def test_duplicate_cannot_use_uncommitted_result(self):
        effects = []

        @tool
        async def mutate():
            """Write once."""
            effects.append("effect")
            return "confirmed"

        async with self.engine(extra_tools=(mutate,)) as e:
            e.messages.append(create_user_message("write"))
            original = e._persist_checkpoint
            pending, release = asyncio.Event(), asyncio.Event()

            async def pause():
                if effects:
                    pending.set()
                    await release.wait()
                return await original()

            with patch.object(e, "_persist_checkpoint", pause):
                first = asyncio.create_task(e._execute_tool_wrapper(call(), quiet))
                try:
                    await asyncio.wait_for(pending.wait(), 3)
                    second = asyncio.create_task(e._execute_tool_wrapper(call(), quiet))
                    await asyncio.sleep(0)
                    if second.done():
                        self.assertTrue(second.result()["is_error"])
                finally:
                    release.set()
                    await first
                duplicate = await second
                self.assertTrue(duplicate.get("_cached") or duplicate["_not_executed"])
            self.assertEqual(effects, ["effect"])
            with SessionManager(cwd=e.session_cwd) as reader:
                receipt = reader.load_session_state(e.session_id)["metadata"]["tool_activity"]["recent"][0]["tool_result"]
            self.assertEqual(receipt["execution_status"], "success")
            self.assertEqual(receipt["delivery_status"], "delivered")

    async def test_timeout_does_not_relabel_early_rejections(self):
        @tool
        async def mutate(value: int):
            """Perform a bounded operation."""
            raise TimeoutError("time limit")

        async with self.engine(extra_tools=(mutate,)) as e:
            e.messages.append(create_user_message("write"))
            for block, code in ((call("missing", "none"), "unavailable_tool"),
                                (call(key="schema"), "schema_validation"),
                                (call(key="timeout", value=1), "timeout")):
                result = await e._execute_tool_wrapper(block, quiet)
                self.assertTrue(result["is_error"])
                self.assertEqual(result["error_code"], code)
                self.assertEqual(result["execution_started"], code == "timeout")

    async def test_lost_response_requires_approval_even_with_fresh_id(self):
        effects = []

        @tool
        async def mutate():
            """A non-idempotent external operation."""
            effects.append("written")
            raise TimeoutError("lost acknowledgement")

        async with self.engine(extra_tools=(mutate,)) as e:
            e.messages.append(create_user_message("write"))
            first = await e._execute_tool_wrapper(call(), quiet)
            self.assertEqual(first["execution_status"], "uncertain")
            again = await e._execute_tool_wrapper(call(key="retry"), quiet)
            self.assertEqual(effects, ["written"])
            self.assertFalse(again["execution_started"])
            self.assertTrue(e.in_progress_tools["op"]["recovery_uncertain"])

    async def test_stop_during_delivery_settles_mutation_first(self):
        from xuloom.context.tool_results import deliver_tool_result
        entered, release = asyncio.Event(), asyncio.Event()
        effects = []

        @tool
        async def mutate():
            """Write once."""
            effects.append("effect")
            return "saved"

        async def pause(*args, **kwargs):
            entered.set()
            await release.wait()
            return await deliver_tool_result(*args, **kwargs)

        async with self.engine(extra_tools=(mutate,)) as e:
            e.messages.append(create_user_message("write"))
            with patch("xuloom.context.tool_results.deliver_tool_result", pause):
                task = asyncio.create_task(e._execute_tool_wrapper(call(), quiet))
                try:
                    await asyncio.wait_for(entered.wait(), 5)
                    task.cancel()
                    await asyncio.sleep(0)
                    self.assertFalse(task.done())
                finally:
                    release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            saved = await e._execute_tool_wrapper(call(), quiet)
            self.assertTrue(saved["_cached"])
            self.assertEqual(saved["execution_status"], "success")
            self.assertEqual(effects, ["effect"])
