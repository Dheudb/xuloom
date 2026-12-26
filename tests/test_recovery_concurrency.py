"""Cross-boundary integration checks using isolated sessions and local tools."""
import asyncio
import copy
from unittest.mock import AsyncMock, patch

from tests.test_model_adapters import AdapterFixture
from xuloom.context import compaction
from xuloom.core.messages import create_assistant_message, create_tool_result_message, create_user_message
from xuloom.core.run_result import PersistenceError
from xuloom.core.session_lock import SessionBusyError
from xuloom.core.tool_execution import restore_tool_activity


class RecoveryConcurrencyTests(AdapterFixture):
    async def history(self, engine):
        engine._model_contract = {"context": {"window": 8192, "keepRecent": 512, "backend": "summary"}}
        engine.messages.append(create_user_message("Preserve evidence"))
        engine.require_writer()
        for index in range(10):
            identity = f"op{index}"
            (self.root / "work" / identity).write_text("PAYLOAD-" + identity + "xyz12345 " * 480, encoding="utf8")
            block = {"type": "tool_use", "id": identity, "name": "file_read_tool", "input": {"file_path": identity}}
            msg = create_assistant_message([block])
            engine.messages.append(msg)
            result = await engine._execute_tool_wrapper(block, lambda _: None)
            self.assertFalse(result["is_error"])
            engine.messages.append(create_tool_result_message([result], source_assistant_uuid=msg["_uuid"]))
        engine.messages.append(create_assistant_message("Checkpoint progress"))
        engine._sync_message_context()
        self.assertTrue(engine.persist_session_state())

    async def compact(self, engine):
        with patch.object(engine.compactor, "compact_history", AsyncMock(return_value="Completed work is archived.")):
            await compaction.compact(engine, lambda _: None, force=True)

    @staticmethod
    def wire(engine):
        return str(engine._clean_roles_for_openai_api(engine._get_messages_after_compact_boundary(), ""))

    async def test_compacted_results_stay_out_after_reload_and_resume(self):
        async with self.engine() as engine:
            await self.history(engine)
            await self.compact(engine)
            expected = self.wire(engine)
            self.assertNotIn("PAYLOAD-op0", expected)
            self.assertTrue(engine.load_session(engine.session_id))
            restore_tool_activity(engine, engine._build_session_metadata())
            self.assertEqual(self.wire(engine).count("PAYLOAD-"), expected.count("PAYLOAD-"))
            self.assertEqual(len(engine.recent_tool_activity), 10)
            block = {"id": "op0", "name": "file_read_tool", "input": {"file_path": "op0"}}
            with patch.object(engine.available_tools["file_read_tool"], "execute") as handler:
                result = await engine._execute_tool_wrapper(block, lambda _: None)
                handler.assert_not_called()
            self.assertIn("PAYLOAD-op0", str(result))

    async def test_legacy_compaction_keeps_only_genuinely_unlinked_result(self):
        async with self.engine() as engine:
            await self.history(engine)
            await self.compact(engine)
            (self.root / "work" / "new").write_text("UNLINKED-EVIDENCE", encoding="utf8")
            block = {"id": "new", "name": "file_read_tool", "input": {"file_path": "new"}}
            result = await engine._execute_tool_wrapper(block, lambda _: None)
            self.assertIn("UNLINKED-EVIDENCE", str(result))
            state = engine.session_manager.load_session_state(engine.session_id)
            activity = state["metadata"]["tool_activity"]
            for row in activity["recent"]:
                row.pop("compacted", None)
            activity.pop("compaction_tracked", None)
            self.assertTrue(engine.session_manager.save_session_state(engine.session_id, state["messages"], state["metadata"]))
            self.assertTrue(engine.load_session(engine.session_id))
            self.assertEqual(self.wire(engine).count("UNLINKED-EVIDENCE"), 1)
            self.assertNotIn("PAYLOAD-op0", self.wire(engine))

    async def test_compaction_of_recovery_notice_does_not_resend_its_payload(self):
        async with self.engine() as engine:
            await self.history(engine)
            # Simulate a crash between receipt persistence and insertion of a result pair.
            del engine.messages[1:3]
            restore_tool_activity(engine, engine._build_session_metadata())
            self.assertEqual(engine.messages[-1]["_origin"], "tool_recovery")
            engine.messages.insert(1, engine.messages.pop())
            self.assertIn("PAYLOAD-op0", self.wire(engine))
            await self.compact(engine)
            self.assertNotIn("PAYLOAD-op0", self.wire(engine))
            self.assertTrue(engine.load_session(engine.session_id))
            self.assertNotIn("PAYLOAD-op0", self.wire(engine))

    async def test_compaction_save_failure_does_not_retire_receipts(self):
        async with self.engine() as engine:
            await self.history(engine)
            rows = copy.deepcopy(engine.recent_tool_activity)
            with patch.object(engine, "persist_session_state", return_value=False):
                with self.assertRaises(PersistenceError):
                    await self.compact(engine)
            self.assertEqual(engine.recent_tool_activity, rows)
            self.assertIs(engine.tool_context["recent_tool_activity"], engine.recent_tool_activity)

    def setup_worker(self, engine):
        engine.messages.append(create_user_message("Original task"))
        engine.subagent_registry.append({"agent_id": "child", "status": "queued", "pending_messages": []})
        engine._sync_message_context()

    async def paused_send(self, engine, phase):
        held, release = asyncio.Event(), asyncio.Event()

        async def pause(*args, **kwargs):
            payload = args[0] if args and isinstance(args[0], dict) else kwargs
            if payload.get("tool_input", payload).get("prompt") == "B":
                held.set()
                await release.wait()

        if phase == "hook":
            engine.add_hook("BeforeToolUse", pause)
        else:
            original = engine.permission_manager.authorize

            async def authorize(tool, inputs, **kwargs):
                decision = await original(tool, inputs, **kwargs)
                await pause(inputs)
                return decision

            mock = patch.object(engine.permission_manager, "authorize", authorize)
            mock.start()
            self.addCleanup(mock.stop)
        task = asyncio.create_task(engine.agents("send", agent_id="child", prompt="B"))
        await asyncio.wait_for(held.wait(), 5)
        return task, release

    async def test_full_edit_does_not_inherit_unrelated_confirmation(self):
        from xuloom.desktop.prompt_edit import replace_latest_turn
        from xuloom.core.tool_execution import _input_digest
        async with self.engine(collaboration_mode="auto") as engine:
            engine.require_writer()
            self.setup_worker(engine)
            manager = engine.permission_manager
            manager.approval_policy.set_mode("full")
            prompt = AsyncMock(return_value="deny")
            engine.set_permission_handler(prompt)
            owner = engine.messages[-1]["_uuid"]
            engine.in_progress_tools["old"] = {"tool_name": "command_tool", "tool_use_id": "old",
                "phase": "executing", "user_turn_id": owner, "recovery_uncertain": True,
                "input_digest": _input_digest("command_tool", {"command": "old"})}
            replace_latest_turn(engine, owner)
            engine.messages.append(create_user_message("new task"))
            result = await engine.agents("send", agent_id="child", prompt="B")
            prompt.assert_not_awaited()
            self.assertTrue(result["ok"], result)
            self.assertIn("old", engine.in_progress_tools)
            old = engine.in_progress_tools["old"]
            # Older builds have the revision file but no edited_turn field.
            old.pop("edited_turn")
            restore_tool_activity(engine, {"tool_activity": {"in_progress": {"old": old}}})
            self.assertTrue(engine.in_progress_tools["old"]["edited_turn"])
            from xuloom.core.tool_execution import execute_tool
            await execute_tool(engine, {"type": "tool_use", "id": "retry", "name": "command_tool",
                                   "input": {"command": "old"}}, sys_print_callback=lambda _: None)
            prompt.assert_awaited_once()

    async def test_uncertain_during_hook_requires_approval(self):
        await self.check_approval("hook")

    async def test_uncertain_during_authorization_requires_approval(self):
        await self.check_approval("permission")

    async def check_approval(self, phase):
        async with self.engine(collaboration_mode="auto") as engine:
            self.setup_worker(engine)
            prompt = AsyncMock(return_value="deny")
            engine.set_permission_handler(prompt)
            task, release = await self.paused_send(engine, phase)
            persist = engine.persist_session_state

            def fail_receipt():
                return False if engine.recent_tool_activity else persist()

            try:
                with patch.object(engine, "persist_session_state", side_effect=fail_receipt):
                    result = await engine.agents("send", agent_id="child", prompt="A")
                self.assertEqual(result["error"]["code"], "persistence_error")
            finally:
                release.set()
                second = await task
            self.assertFalse(second["ok"])
            prompt.assert_awaited_once()
            self.assertEqual([m["text"] for m in engine.subagent_registry[0]["pending_messages"]], ["A"])

    async def test_further_uncertainty_during_reapproval_stops_dispatch(self):
        async with self.engine(collaboration_mode="auto") as engine:
            self.setup_worker(engine)
            approve = AsyncMock(return_value="allow")
            engine.set_permission_handler(approve)
            authorize = engine.permission_manager.authorize
            attempts = []

            async def changing_state(*args, **kwargs):
                decision = await authorize(*args, **kwargs)
                identity = "failed-" + str(len(attempts))
                attempts.append(identity)
                engine.in_progress_tools[identity] = {"tool_use_id": identity, "recovery_uncertain": True}
                return decision

            with patch.object(engine.permission_manager, "authorize", changing_state):
                result = await engine.agents("send", agent_id="child", prompt="B")
            self.assertFalse(result["ok"])
            self.assertIn("recovery_changed", result["error"]["message"])
            self.assertEqual(len(attempts), 2)
            approve.assert_awaited_once()
            self.assertFalse(engine.subagent_registry[0]["pending_messages"])

    async def test_agent_api_holds_session_until_return(self):
        async with self.engine(collaboration_mode="auto") as engine:
            self.setup_worker(engine)
            first = engine.session_id
            self.assertTrue(engine.session_manager.save_session_state("second", [create_user_message("second")], {}))
            task, release = await self.paused_send(engine, "hook")
            try:
                with self.assertRaises(SessionBusyError):
                    engine.load_session("second")
            finally:
                release.set()
                result = await asyncio.gather(task, return_exceptions=True)
            self.assertTrue(result[0]["ok"])
            self.assertEqual(result[0]["session_id"], first)
            self.assertTrue(engine.load_session("second"))
            self.assertFalse(engine.subagent_registry)

    async def test_cancelling_agent_call_releases_session(self):
        async with self.engine(collaboration_mode="auto") as engine:
            self.setup_worker(engine)
            self.assertTrue(engine.persist_session_state())
            task, release = await self.paused_send(engine, "hook")
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            release.set()
            self.assertTrue(engine.load_session(engine.session_id))
            self.assertFalse(engine.subagent_registry[0]["pending_messages"])

    async def test_concurrent_mail_survives_reload(self):
        async with self.engine(collaboration_mode="auto") as engine:
            self.setup_worker(engine)
            async with engine.subagent_state_lock:
                tasks = [asyncio.create_task(engine.agents("send", agent_id="child", prompt=key)) for key in ("one", "two")]
                await asyncio.sleep(0)
            results = await asyncio.gather(*tasks)
            self.assertTrue(all(r["ok"] and r["data"]["queued"] for r in results))
            self.assertTrue(engine.load_session(engine.session_id))
            row = engine.subagent_registry[0]
            self.assertEqual([m["text"] for m in row["pending_messages"]], ["one", "two"])
            self.assertEqual([m["id"] for m in row["pending_messages"]], [r["data"]["message_id"] for r in results])
            self.assertEqual(row["pending_message_count"], 2)

    async def test_last_mailbox_slot_only_acknowledges_one_send(self):
        async with self.engine(collaboration_mode="auto") as engine:
            self.setup_worker(engine)
            engine.subagent_registry[0]["pending_messages"] = [{"id": str(i), "text": "prior"} for i in range(99)]
            async with engine.subagent_state_lock:
                tasks = [asyncio.create_task(engine.agents("send", agent_id="child", prompt=key)) for key in ("one", "two")]
                await asyncio.sleep(0)
            first, second = await asyncio.gather(*tasks)
            self.assertTrue(first["ok"])
            self.assertFalse(second["ok"])
            self.assertIn("mailbox is full", second["error"]["message"])
            self.assertEqual(engine.subagent_registry[0]["pending_message_count"], 100)
            self.assertEqual(engine.subagent_registry[0]["pending_messages"][-1]["text"], "one")

    async def test_concurrent_settlement_does_not_overwrite_user_mail(self):
        async with self.engine(collaboration_mode="auto") as engine:
            self.setup_worker(engine)
            tool = engine.available_tools["agent_tool"]
            async with engine.subagent_state_lock:
                send = asyncio.create_task(engine.agents("send", agent_id="child", prompt="one"))
                settle = asyncio.create_task(tool._request_worker_summaries(["child"]))
                await asyncio.sleep(0)
            await asyncio.gather(send, settle)
            self.assertEqual([m.get("kind", "user") for m in tool._mailbox("child")], ["user", "settle"])
