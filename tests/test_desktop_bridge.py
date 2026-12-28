import asyncio
import tempfile
import unittest
import os
import json
from pathlib import Path

from xuloom.desktop.bridge import DesktopBridge
from xuloom.tools.plan_mode_tools import ExitPlanModeTool
from xuloom.features.plans import PlanManager
from xuloom.context.attachments import AttachmentCollector
from unittest.mock import patch, AsyncMock, Mock


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_initialize_accepts_existing_maximum_length_core_id(self):
        from xuloom.core.storage import session_directory
        sid = "a" * 160
        directory = session_directory(self.root)
        directory.mkdir(exist_ok=True, parents=True)
        (directory / (sid + ".json")).write_text('{"messages":[]}', encoding="utf-8")
        await self.bridge.dispatch("initialize", {"sessionId": sid})
        self.assertEqual(self.bridge.resume_id, sid)
        status = await self.bridge.dispatch("session.status", {"sessionId": sid})
        self.assertEqual(status["sessionId"], sid)
        with self.assertRaises(ValueError):
            await self.bridge.dispatch("initialize", {"sessionId": sid + "a"})

    async def test_new_chats_inherit_last_explicit_preferences_and_old_chats_keep_theirs(self):
        from xuloom.core.config import update_config,load_config
        from xuloom.core.model_catalog import save_connection
        cfg=save_connection({'model_connections':[]},{'connectionId':'fixture','provider':'openai','model':'one','models':['one','two'],
            'baseUrl':'https://fixture.invalid/v1','apiKey':'owned-test-key',
            'modelReasoning':{name:{'adapter':'openai','efforts':['low','high'],'effort':'low'} for name in ('one','two')}})
        cfg['model_connections'][0]['model_reasoning']['two'].update(adapter='qwen',canDisable=True,thinking='enabled')
        update_config(lambda _:cfg)
        first=(await self.bridge.dispatch('sessions.create',{}))['sessionId']
        await self.bridge.dispatch('initialize',{'sessionId':first})
        await self.bridge.dispatch('config.select',{'connectionId':'fixture','model':'two'})
        await self.bridge.dispatch('config.reasoning',{'connectionId':'fixture','model':'two','effort':'high'})
        await self.bridge.dispatch('config.reasoning',{'connectionId':'fixture','model':'two','thinking':'disabled'})
        await self.bridge.dispatch('permissions.set',{'mode':'full'})
        await self.bridge.dispatch('collaboration.set',{'mode':'ultra'})
        other=DesktopBridge(lambda _:None,self.root)
        second=(await other.dispatch('sessions.create',{}))['sessionId']
        value=await other.dispatch('initialize',{'sessionId':second})
        self.assertEqual((value['config']['model'],value['config']['modelReasoning']['two']['effort'],value['permissionMode'],value['collaborationMode']),
            ('two','high','full','ultra'))
        self.assertEqual(value['config']['modelReasoning']['two']['thinking'],'disabled')
        await other.dispatch('config.select',{'connectionId':'fixture','model':'one'})
        await other.dispatch('permissions.set',{'mode':'ask'})
        await other.dispatch('collaboration.set',{'mode':'solo'})
        before=load_config()['new_session_preferences']
        restored=DesktopBridge(lambda _:None,self.root)
        old=await restored.dispatch('initialize',{'sessionId':first,'permissionMode':'full'})
        self.assertEqual((old['config']['model'],old['config']['modelReasoning']['two']['effort'],old['collaborationMode']),('two','high','ultra'))
        self.assertEqual(load_config()['new_session_preferences'],before,'Opening history is not an explicit new preference')
        third=(await restored.dispatch('sessions.create',{}))['sessionId']
        new=await restored.dispatch('initialize',{'sessionId':third})
        self.assertEqual((new['config']['model'],new['config']['modelReasoning']['one']['effort'],new['permissionMode'],new['collaborationMode']),
            ('one','low','ask','solo'))
        self.assertNotIn('owned-test-key',json.dumps(before))
        self.assertNotIn('base_url',json.dumps(before))
        self.assertEqual(load_config()['model_connections'][0]['model'],'one')
        self.assertIsNone(restored.engine)

    async def test_explicit_remote_permission_overrides_new_chat_preferences(self):
        from xuloom.core.config import update_config
        update_config(lambda cfg:{**cfg,'new_session_preferences':{'permissionMode':'ask','collaborationMode':'auto'}})
        sid=(await self.bridge.dispatch('sessions.create',{}))['sessionId']
        value=await self.bridge.dispatch('initialize',{'sessionId':sid,'permissionMode':'full'})
        self.assertEqual(value['permissionMode'],'full')

    async def test_model_and_reasoning_are_persisted_per_session_not_global(self):
        from xuloom.core.model_catalog import save_connection
        from xuloom.core.session import SessionManager
        from xuloom.core.storage import session_directory
        cfg = save_connection({"model_connections":[]}, {"connectionId":"fixture", "provider":"openai", "model":"one", "models":["one","two"],
            "baseUrl":"https://fixture.invalid/v1", "apiKey":"local-secret", "modelInputs":{"one":["text"],"two":["text"]},
            "modelReasoning":{"one":{"adapter":"openai", "efforts":["low","high"], "effort":"low"}}})
        other = DesktopBridge(lambda event: None, self.root)
        with patch.dict(os.environ, {"XULOOM_DATA_DIR":str(self.root / 'data')}), patch("xuloom.desktop.bridge.load_config", return_value=cfg), patch("xuloom.desktop.bridge.update_config") as global_write:
            first_id = (await self.bridge.dispatch("sessions.create", {}))["sessionId"]
            second_id = (await other.dispatch("sessions.create", {}))["sessionId"]
            await self.bridge.dispatch("initialize", {"sessionId":first_id})
            await other.dispatch("initialize", {"sessionId":second_id})
            await self.bridge.dispatch("config.select", {"connectionId":"fixture","model":"two"})
            self.assertEqual(other.config()["model"], "one")
            self.assertEqual(self.bridge.config()["model"], "two")
            self.assertEqual(cfg["model_connections"][0]["model"], "one")
            await other.dispatch("config.reasoning", {"connectionId":"fixture","model":"one","effort":"high"})
            self.assertEqual(other.config()["modelReasoning"]["one"]["effort"], "high")
            self.assertEqual(cfg["model_connections"][0]["model_reasoning"]["one"]["effort"], "low")
            await other.dispatch("config.select", {"connectionId":"fixture","model":"two"})
            await other.dispatch("config.select", {"connectionId":"fixture","model":"one"})
            self.assertEqual(other.config()["modelReasoning"]["one"]["effort"], "high", "Switching back retains this chat's per-model preference")
            self.assertEqual(global_write.call_count,4)
            for call in global_write.call_args_list:
                changed = call.args[0](cfg)
                self.assertEqual(changed['model_connections'],cfg['model_connections'])
                self.assertIn('new_session_preferences',changed)
            self.assertIsNone(self.bridge.engine)
            restored = DesktopBridge(lambda event: None, self.root)
            value = await restored.dispatch("initialize", {"sessionId":first_id})
            self.assertEqual(value["config"]["model"], "two")
            value = await restored.dispatch("initialize", {"sessionId":second_id})
            self.assertEqual(value["config"]["modelReasoning"]["one"]["effort"], "high")
            checkpoint = (session_directory(self.root)/(first_id+'.json')).read_text(encoding='utf-8')
            self.assertNotIn('local-secret', checkpoint)
            with SessionManager(cwd=str(self.root)) as owner:
                owner.acquire_writer(first_id)
                with self.assertRaises(Exception):
                    await self.bridge.dispatch("config.select", {"connectionId":"fixture","model":"one"})
            self.assertEqual(self.bridge.config()["model"], "two")

    async def test_final_trace_save_failure_is_published_before_turn_finished(self):
        from types import SimpleNamespace
        async def submit(text, **kwargs):
            yield {"type": "final", "text": "answer", "result": {"ok": True, "reason": "completed", "persisted": True}}
        engine = SimpleNamespace(messages=[], turn_traces=[], set_mode=Mock(), submit_message=submit,
            session_id="fixture", active_turn_trace=None, session_manager=SimpleNamespace(owns_writer=Mock(return_value=True)),
            persist_session_state=Mock(return_value=False))
        self.bridge.engine = engine
        self.bridge.ensure_engine = AsyncMock(return_value=engine)
        result = await self.bridge.turn("task", [], "normal")
        self.assertEqual(result["reason"], "persistence_error")
        types = [event["type"] for event in self.events]
        self.assertLess(types.index("turn_error"), types.index("turn_finished"))
        self.assertEqual(engine.turn_traces[-1]["status"], "error")

    async def test_raised_final_save_error_does_not_strand_the_stream(self):
        from types import SimpleNamespace

        async def submit(text, **kwargs):
            yield {"type": "final", "text": "answer", "result": {"ok": True}}

        engine = SimpleNamespace(messages=[], turn_traces=[], set_mode=Mock(), submit_message=submit,
            session_id="fixture", active_turn_trace=None, session_manager=SimpleNamespace(owns_writer=Mock(return_value=True)),
            persist_session_state=Mock(side_effect=OSError("no space")))
        self.bridge.engine = engine
        self.bridge.ensure_engine = AsyncMock(return_value=engine)
        result = await self.bridge.turn("task", [], "normal")
        self.assertEqual(result, {"ok": False, "reason": "persistence_error"})
        self.assertEqual(self.events[-1]["type"], "turn_finished")
        self.assertEqual(engine.turn_traces[-1]["answer"], "answer")
        self.assertIsNone(self.bridge.recorder)

    async def test_resume_dispatch_only_accepts_latest_stopped_task(self):
        from types import SimpleNamespace
        original = {"role": "user", "_uuid": "original", "content": "task"}
        trace = {"id": "same", "userMessageId": "original", "status": "cancelled", "steps": [], "files": [], "answer": "partial"}
        engine = SimpleNamespace(messages=[original], turn_traces=[trace], goal=None, has_active_turn=Mock(return_value=False), get_mode=Mock(return_value="plan"),
            tool_context={"subagent_tasks": SimpleNamespace(tasks={}), "command_sessions": SimpleNamespace(records={})})
        self.bridge.engine = engine
        self.bridge.ensure_engine = AsyncMock(return_value=engine)
        self.bridge.turn = AsyncMock()
        self.assertEqual(await self.bridge.dispatch("prompt.resume", {}), {"started": True})
        await self.bridge.turn_task
        self.bridge.turn.assert_awaited_once_with("", [], "plan", resume_trace=trace)
        trace.update(status="error", modelStreams=[{"status": "error", "finishReason": "length"}])
        self.assertEqual(await self.bridge.dispatch("prompt.resume", {}), {"started": True})
        await self.bridge.turn_task
        trace["modelStreams"][0]["finishReason"] = "content_filter"
        with self.assertRaises(ValueError): await self.bridge.dispatch("prompt.resume", {})
        trace["status"] = "completed"
        with self.assertRaises(ValueError): await self.bridge.dispatch("prompt.resume", {})
        trace["status"] = "cancelled"
        engine.messages.append({"role": "user", "_uuid": "new-task", "content": "new task"})
        with self.assertRaises(ValueError): await self.bridge.dispatch("prompt.resume", {})
        engine.messages.pop()
        engine.goal = {"status": "paused"}
        with self.assertRaises(ValueError): await self.bridge.dispatch("prompt.resume", {})

    async def test_create_capabilities_validates_and_never_overwrites(self):
        base = dict(kind="skills", scope="project", name="evidence-check", description="Check evidence", prompt="Read original sources")
        snapshot = await self.bridge.dispatch("capabilities.create", base)
        self.assertTrue(any(s["name"] == "evidence-check" and s["valid"] for s in snapshot["skills"]))
        path = self.root / ".xuloom/skills/evidence-check/SKILL.md"
        original = path.read_bytes()
        with self.assertRaises(ValueError): await self.bridge.dispatch("capabilities.create", {**base, "prompt": "overwrite"})
        self.assertEqual(path.read_bytes(), original)
        for field in ({"name": "../escape"}, {"scope": "other"}, {"prompt": ""}):
            with self.assertRaises(ValueError): await self.bridge.dispatch("capabilities.create", {**base, **field})
        agent = dict(kind="agents", scope="project", name="evidence-reader", description="Read evidence", prompt="Verify the given claims", tools="Read, Skill", skills="evidence-check", model="inherit")
        snapshot = await self.bridge.dispatch("capabilities.create", agent)
        definition = self.bridge.agents.resolve("evidence-reader")
        self.assertEqual(definition["skills"], ["evidence-check"])
        self.assertEqual(definition["allowed_tools"], ["file_read_tool", "skill_tool"])
        with self.assertRaises(ValueError): await self.bridge.dispatch("capabilities.create", {**agent, "name": "bad-skill", "skills": "does-not-exist"})
        self.assertFalse((self.root / ".xuloom/agents/bad-skill.md").exists())

    async def test_goal_save_failure_finishes_once_and_preserves_the_answer(self):
        from types import SimpleNamespace
        for failure in (False, OSError("no space")):
            with self.subTest(failure=type(failure)):
                self.events.clear()
                goal = {"objective": "test", "status": "completed", "last_result": {"text": "answer"}}
                engine = SimpleNamespace(goal=goal, turn_traces=[], persist_session_state=Mock(side_effect=[failure]))
                with patch("xuloom.features.goals.run", AsyncMock(return_value=goal)):
                    await self.bridge.goal_turn(engine)
                types = [event["type"] for event in self.events]
                self.assertEqual(types.count("turn_finished"), 1)
                self.assertLess(types.index("turn_error"), types.index("turn_finished"))
                self.assertEqual(engine.turn_traces[-1]["failureReason"], "persistence_error")
                self.assertEqual(engine.turn_traces[-1]["answer"], "answer")
                self.assertIsNone(self.bridge.recorder)
                self.assertIsNone(engine.active_turn_trace)

    async def test_goal_review_is_not_an_error_and_pause_is_cancelled(self):
        from types import SimpleNamespace
        for status, expected in (("awaiting_review", "completed"), ("paused", "cancelled"), ("blocked", "error")):
            with self.subTest(status=status):
                self.events.clear()
                goal = {"objective": "fixture goal", "status": status, "reason": "fixture reason",
                        "last_result": {"text": "saved result", "ok": True}}
                engine = SimpleNamespace(goal=goal, turn_traces=[], persist_session_state=Mock(return_value=True))
                self.bridge.engine = engine
                with patch("xuloom.features.goals.run", AsyncMock(return_value=goal)):
                    await self.bridge.goal_turn(engine)
                self.assertEqual(engine.turn_traces[-1]["status"], expected)
                self.assertEqual(any(event["type"] == "turn_error" for event in self.events), status == "blocked")
                self.assertEqual(engine.turn_traces[-1]["answer"], "saved result")
                engine.persist_session_state.assert_called_once()

    async def test_goal_resume_with_pending_input_reuses_the_stopped_trace(self):
        from types import SimpleNamespace
        trace = {'id':'original','userMessageId':'prompt','status':'cancelled','steps':[],'files':[],'answer':'partial'}
        goal = {'objective':'same objective','status':'awaiting_review','reason':'review','last_result':{'text':'resumed','ok':True}}
        engine = SimpleNamespace(goal=goal, user_inbox=[{'id':'pending','text':'change direction'}],
            turn_traces=[trace], persist_session_state=Mock(return_value=True))
        self.bridge.engine=engine
        with patch('xuloom.features.goals.run',AsyncMock(return_value=goal)):
            await self.bridge.goal_turn(engine)
        self.assertEqual(len(engine.turn_traces),1)
        self.assertEqual(engine.turn_traces[0]['id'],'original')
        self.assertTrue(any(event['type']=='turn_resumed' for event in self.events))
        self.assertFalse(any(event['type']=='managed_turn_started' for event in self.events))

    async def test_failed_scheduled_turn_cannot_reuse_a_previous_success_receipt(self):
        from types import SimpleNamespace
        self.bridge.engine = SimpleNamespace(last_run_result={"ok": True, "reason": "completed"}, session_id="fixture",
            session_manager=SimpleNamespace(owns_writer=Mock(return_value=False)))
        self.bridge.ensure_engine = AsyncMock(side_effect=ValueError("invalid scheduled skill"))
        result = await self.bridge.turn("Scheduled task", [], "normal")
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "error")
    async def test_graceful_stop_is_cancelled_and_partial_text_is_retained_for_resume(self):
        from types import SimpleNamespace
        end = asyncio.Event()
        async def submit(text, **kwargs):
            yield {"type": "text_delta", "text": "PARTIAL_PROGRESS"}
            await end.wait()
            yield {"type": "final", "text": "internal abort response"}
        engine = SimpleNamespace(messages=[], turn_traces=[], set_mode=Mock(), submit_message=submit,
            session_id="fixture", session_manager=SimpleNamespace(owns_writer=Mock(return_value=False)),
            tool_context={"subagent_tasks": SimpleNamespace(close=AsyncMock()), "command_sessions": SimpleNamespace(close=AsyncMock())},
            request_abort=AsyncMock(side_effect=lambda: end.set()), persist_session_state=Mock(), _sync_message_context=Mock())
        self.bridge.engine = engine
        self.bridge.ensure_engine = AsyncMock(return_value=engine)
        self.bridge.turn_task = asyncio.create_task(self.bridge.turn("task", [], "normal"))
        while not any(event["type"] == "text_delta" for event in self.events): await asyncio.sleep(0)
        await self.bridge.dispatch("stop", {})
        await self.bridge.turn_task
        self.assertTrue(any(event["type"] == "turn_cancelled" for event in self.events))
        self.assertFalse(any(event["type"] == "final" for event in self.events))
        self.assertEqual(engine.turn_traces[-1]["status"], "cancelled")
        self.assertEqual(engine.turn_traces[-1]["answer"], "PARTIAL_PROGRESS")
        self.assertEqual(engine.messages[-1]["content"], "PARTIAL_PROGRESS")

    async def test_full_access_resolves_approvals_but_keeps_user_questions(self):
        permission = asyncio.create_task(self.bridge.ask("permission", {"request": {"tool_name": "file_write_tool"}}))
        plan = asyncio.create_task(self.bridge.ask("plan_approval", {"content": "plan"}))
        question = asyncio.create_task(self.bridge.ask("questions", {"questions": []}))
        await asyncio.sleep(0)
        result = await self.bridge.dispatch("permissions.set", {"mode": "full"})
        self.assertEqual(result["permissionMode"], "full")
        self.assertEqual(await permission, "allow")
        self.assertEqual(await plan, "allow")
        self.assertFalse(question.done())
        self.assertEqual(await self.bridge.ask("permission", {}), "allow")
        await self.bridge.dispatch("permissions.set", {"mode": "ask"})
        self.assertEqual((await self.bridge.dispatch("permissions.get", {}))["permissionMode"], "ask")
        question.cancel()
        await asyncio.gather(question, return_exceptions=True)
        self.assertEqual(self.bridge.pending_kinds, {})

    async def test_capability_examples_are_valid_and_never_overwrite_existing_files(self):
        with patch.dict(os.environ, {"XULOOM_SKILLS_PATHS": ""}):
            result = await self.bridge.dispatch("capabilities.example", {})
        self.assertTrue(any(skill["name"] == "project-review" and skill["valid"] for skill in result["skills"]))
        self.assertTrue(any(agent["name"] == "reviewer" and agent["valid"] for agent in result["agents"]))
        target = self.root / ".xuloom/skills/project-review/SKILL.md"
        original = target.read_bytes()
        with self.assertRaises(ValueError):
            await self.bridge.dispatch("capabilities.example", {})
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(Path(result["settings"]["projectSkillsRoot"]).resolve(), (self.root / ".xuloom/skills").resolve())

    async def test_resumed_engine_uses_current_config_and_not_old_session_endpoint(self):
        cfg = {"model_provider": "openai", "openai_model": "current-model", "openai_base_url": "https://current.invalid/v1", "openai_api_key": "private-fixture", "network_mode": "direct"}
        engine = Mock(client=Mock(close=AsyncMock()), compactor=Mock(client=Mock(close=AsyncMock())))
        with patch("xuloom.desktop.bridge.load_config", return_value=cfg), patch.dict(os.environ):
            await self.bridge.sync_model(engine, force=True)
            engine.switch_model_runtime.assert_called_once_with(provider="openai", model="current-model", api_base_url="https://current.invalid/v1", api_key="private-fixture", network_mode="direct", persist=False)
            engine.client.close.assert_awaited_once()
            await self.bridge.sync_model(engine)
            self.assertEqual(engine.switch_model_runtime.call_count, 1)
            cfg["openai_base_url"] = "https://updated.invalid/v1"
            await self.bridge.sync_model(engine)
            self.assertEqual(engine.switch_model_runtime.call_count, 2)
            self.assertEqual(engine.switch_model_runtime.call_args.kwargs["api_base_url"], "https://updated.invalid/v1")

    async def test_model_can_save_without_project_engine_and_normalizes_full_endpoint(self):
        existing = {"openai_api_key": "fixture-existing-key", "other_setting": "keep"}
        with patch("xuloom.core.config.load_config", return_value=existing), patch("xuloom.core.config.save_config") as saved, patch("xuloom.core.config.CONFIG_FILE", self.root / "model-config.json"), patch.dict(os.environ, {}, clear=True):
            result = await self.bridge.dispatch("config.save", {"provider": "openai", "model": " model-id ", "baseUrl": "https://example.invalid/v1/chat/completions/", "apiKey": ""})
            self.assertEqual(result["baseUrl"], "https://example.invalid/v1")
            self.assertEqual(result["model"], "model-id")
            self.assertTrue(result["hasKey"])
            self.assertNotIn("fixture-existing-key", json.dumps(result))
            self.assertEqual(saved.call_args.args[0]["other_setting"], "keep")
            self.assertEqual(saved.call_args.args[0]["openai_api_key"], "fixture-existing-key")
            self.assertIsNone(self.bridge.engine)

    async def test_global_config_read_redacts_key(self):
        with patch("xuloom.desktop.bridge.load_config", return_value={"model_provider": "openai", "openai_model": "test-model", "openai_api_key": "fixture-private-key"}):
            result = await self.bridge.dispatch("config.get", {})
        self.assertEqual(result["model"], "test-model")
        self.assertTrue(result["hasKey"])
        self.assertNotIn("fixture-private-key", json.dumps(result))

    async def test_invalid_model_url_does_not_write_config(self):
        with patch("xuloom.core.config.CONFIG_FILE", self.root / "config.json"), patch("xuloom.core.config.save_config") as saved:
            with self.assertRaises(ValueError):
                await self.bridge.dispatch("config.save", {"provider": "openai", "model": "model", "baseUrl": "not-an-api-url"})
        saved.assert_not_called()

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        config_path = patch('xuloom.core.config.CONFIG_FILE', self.root/'test-config.json')
        config_path.start();self.addCleanup(config_path.stop)
        data_path = patch.dict(os.environ,{'XULOOM_DATA_DIR':str(self.root/'data')})
        data_path.start();self.addCleanup(data_path.stop)
        self.events = []
        self.bridge = DesktopBridge(self.events.append, self.root)

    async def test_document_preview_rpc_is_read_only_without_initializing_a_model(self):
        source = self.root / "data.json"
        source.write_text('{"value": 7}', encoding="utf-8")
        info = await self.bridge.dispatch("files.documentInfo", {"path": str(source)})
        result = await self.bridge.dispatch("files.documentPage", {"path": str(source), "version": info["version"]})
        self.assertEqual(result["kind"], "text")
        self.assertIn('"value": 7', result["text"])
        self.assertIsNone(self.bridge.engine)
        source.write_text('{"value": 8}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "changed"):
            await self.bridge.dispatch("files.documentPage", {"path": str(source), "version": info["version"]})

    async def test_initialization_does_not_require_model_or_create_engine(self):
        initial = await self.bridge.dispatch("initialize", {})
        self.assertEqual(initial["project"], str(self.root.resolve()))
        self.assertIsNone(self.bridge.engine)
        self.assertEqual(initial["history"], [])
        self.assertIn("explore", [agent["name"] for agent in initial["capabilities"]["agents"]])

    async def test_parallel_interactions_route_by_id(self):
        first = asyncio.create_task(self.bridge.ask("permission", {"request": {"tool_name": "one"}}))
        second = asyncio.create_task(self.bridge.ask("permission", {"request": {"tool_name": "two"}}))
        await asyncio.sleep(0)
        first_id, second_id = [event["requestId"] for event in self.events]
        await self.bridge.dispatch("respond", {"requestId": second_id, "answer": "deny"})
        self.assertEqual(await second, "deny")
        self.assertFalse(first.done())
        await self.bridge.dispatch("respond", {"requestId": first_id, "answer": "allow"})
        self.assertEqual(await first, "allow")
        with self.assertRaises(ValueError):
            await self.bridge.dispatch("respond", {"requestId": first_id, "answer": "allow"})

    async def test_stop_releases_waiting_approval(self):
        approval = asyncio.create_task(self.bridge.ask("permission", {}))
        await asyncio.sleep(0)
        await self.bridge.dispatch("stop", {})
        await asyncio.gather(approval, return_exceptions=True)
        self.assertEqual(self.bridge.pending, {})

    async def test_rejected_open_does_not_change_the_current_permissions_or_session(self):
        self.bridge.resume_id = "original"
        self.bridge.model_selection = {"model": "still owned"}
        with self.assertRaises(ValueError):
            await self.bridge.dispatch("initialize", {"sessionId": "invalid.", "permissionMode": "full"})
        self.assertEqual(self.bridge.approval_policy.mode, "ask")
        self.assertEqual(self.bridge.approval_policy.revision, 0)
        with patch("xuloom.desktop.bridge_workspace_rpc.read_checkpoint", return_value={"metadata": {"collaboration_mode": "ultra"}}), \
                patch.object(self.bridge, "sessions", side_effect=OSError("unavailable")):
            with self.assertRaises(OSError):
                await self.bridge.dispatch("initialize", {"sessionId": "next", "permissionMode": "full"})
        self.assertEqual(self.bridge.resume_id, "original")
        self.assertEqual(self.bridge.model_selection, {"model": "still owned"})
        self.assertEqual(self.bridge.collaboration_mode, "auto")
        self.assertEqual(self.bridge.approval_policy.mode, "ask")
        self.assertEqual(self.bridge.approval_policy.revision, 0)

    async def test_late_open_cannot_replace_a_session_after_stop(self):
        self.bridge.resume_id = "original"
        started, release = asyncio.Event(), asyncio.Event()

        async def read(*args):
            started.set()
            await release.wait()
            return {"metadata": {"collaboration_mode": "solo"}}

        with patch("xuloom.desktop.bridge_workspace_rpc.asyncio.to_thread", side_effect=read):
            opening = asyncio.create_task(self.bridge.dispatch("initialize", {"sessionId": "next", "permissionMode": "full"}))
            try:
                await asyncio.wait_for(started.wait(), 2)
                self.assertEqual(self.bridge.resume_id, "original")
                self.assertEqual(self.bridge.approval_policy.mode, "ask")
                with self.assertRaises(ValueError):
                    await self.bridge.dispatch("permissions.set", {"mode": "full"})
                await self.bridge.dispatch("stop", {})
                release.set()
                with self.assertRaises(ValueError):
                    await opening
            finally:
                release.set()
                await asyncio.gather(opening, return_exceptions=True)
        self.assertEqual(self.bridge.resume_id, "original")
        self.assertEqual(self.bridge.approval_policy.mode, "ask")

    async def test_missing_or_invalid_neighbour_does_not_hide_readable_history(self):
        from xuloom.core.storage import session_directory
        directory = Path(session_directory(self.root))
        directory.mkdir(exist_ok=True, parents=True)
        good = directory / "good.json"
        good.write_text('{"messages": []}', encoding="utf-8")
        broken = directory / "broken.json"
        missing = directory / "gone.json"
        for content in ('{"messages": null}', '[' * 3000 + ']' * 3000, '{"messages": 12}'):
            with self.subTest(value=content[:20]):
                broken.write_text(content, encoding="utf-8")
                self.assertIn("good", [r["id"] for r in self.bridge.sessions()])
        with patch.object(type(directory), "glob", return_value=iter((missing, good))):
            self.assertEqual([r["id"] for r in self.bridge.sessions()], ["good"])

    async def test_invalid_resume_id_cannot_escape_session_directory(self):
        with self.assertRaises(ValueError):
            await self.bridge.dispatch("initialize", {"sessionId": "../../config"})

    async def test_session_logs_do_not_feed_back_into_model_context(self):
        internal = self.root / ".xuloom" / "sessions" / "test.json"
        internal.parent.mkdir(parents=True)
        internal.write_text("internal history", encoding="utf-8")
        source = self.root / "app.py"
        source.write_text("print('hello')", encoding="utf-8")
        collector = AttachmentCollector()
        attachment = collector._build_file_change_delta(str(self.root), [str(internal), str(source)])
        self.assertNotIn(".xuloom", attachment["content"])
        self.assertIn("app.py", attachment["content"])

    async def test_imported_skills_are_available_without_enable_step(self):
        directory = self.root / "external" / "audit"
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text("---\nname: audit\ndescription: Audit the project\n---\nCheck tests", encoding="utf-8")
        snapshot = await self.bridge.dispatch("capabilities.import", {"kind": "skills", "path": str(directory)})
        skill = snapshot["skills"][0]
        with self.assertRaises(ValueError):
            await self.bridge.dispatch("capabilities.toggle", {"id": skill["id"], "enabled": False})
        self.bridge.skills.update(disabled_skills=[skill["id"]])
        self.assertIn("Check tests", await self.bridge.dispatch("skills.read", {"name": "audit"}))
        restored = DesktopBridge(self.events.append, self.root)
        self.assertTrue(restored.skills.resolve("audit")["enabled"])

    async def test_plan_cannot_transition_until_approved(self):
        manager = PlanManager("desktop-plan-test")
        tool = ExitPlanModeTool()
        manager.set_mode("plan")
        waiting = asyncio.Event()
        async def approve(content):
            self.assertEqual(manager.get_mode(), "plan")
            await waiting.wait()
            return "deny"
        tool.context = {"plan_manager": manager, "plan_approval_callback": approve}
        with patch.object(manager, "get_plan", return_value="A concrete plan"):
            task = asyncio.create_task(tool.execute())
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            waiting.set()
            result = await task
            self.assertIn("not approved", result)
            self.assertEqual(manager.get_mode(), "plan")
            tool.context["plan_approval_callback"] = lambda content: "allow"
            await tool.execute()
            self.assertEqual(manager.get_mode(), "normal")


if __name__ == "__main__":
    unittest.main()
