"""Side chats are fresh local sessions; opening them never invokes a model."""
import asyncio
import copy
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from xuloom.core.config import update_config, load_config
from xuloom.core.model_catalog import save_connection
from xuloom.core.session import SessionManager
from xuloom.desktop.bridge import DesktopBridge


class SideChatTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        config = patch("xuloom.core.config.CONFIG_FILE", self.root / "config.json")
        config.start(); self.addCleanup(config.stop)
        data = patch.dict(os.environ, {"XULOOM_DATA_DIR": str(self.root / "data")})
        data.start(); self.addCleanup(data.stop)
        cfg = save_connection({"model_connections": []}, {"connectionId": "fixture", "provider": "openai",
            "model": "one", "models": ["one", "two"], "baseUrl": "http://127.0.0.1:1/v1", "apiKey": "owned-fixture",
            "modelReasoning": {"two": {"adapter": "openai", "efforts": ["low", "high"], "effort": "high"}}})
        update_config(lambda _: cfg)
        self.parent = DesktopBridge(lambda _: None, self.root)
        self.addAsyncCleanup(self.parent.close)
        self.sid = (await self.parent.dispatch("sessions.create", {}))["sessionId"]
        await self.parent.dispatch("initialize", {"sessionId": self.sid})
        await self.parent.dispatch("config.select", {"connectionId": "fixture", "model": "two"})

    async def child(self, **params):
        created = await self.parent.dispatch("sessions.side", {"draft": "> selected original", **params})
        child = DesktopBridge(lambda _: None, self.root)
        self.addAsyncCleanup(child.close)
        initial = await child.dispatch("initialize", {"sessionId": created["sessionId"], "permissionMode": "ask"})
        return child, initial

    async def test_running_parent_survives_side_creation_without_calls_or_replay(self):
        self.parent.turn_task = asyncio.create_task(asyncio.sleep(60))
        before = SessionManager(cwd=self.root).load_session_state(self.sid)
        child, initial = await self.child(scope="standalone")
        self.assertTrue(self.parent.busy())
        self.assertFalse(self.parent.turn_task.cancelled())
        self.assertIsNone(self.parent.engine)
        self.assertIsNone(child.engine)
        self.assertEqual(initial["history"], [])
        self.assertEqual(initial["sideChat"], {"parentSessionId": self.sid})
        self.assertEqual((initial["config"]["model"], initial["config"]["modelReasoning"]["two"]["effort"]), ("two", "high"))
        self.assertEqual((initial["permissionMode"], initial["collaborationMode"]), ("ask", "solo"))
        self.assertEqual(SessionManager(cwd=self.root).load_session_state(self.sid), before)

    async def test_side_reference_is_bounded_isolated_and_refreshable(self):
        parent = await self.parent.ensure_engine(write=True)
        parent.messages.extend([
            {"role":"user", "content":"old" * 400000},
            {"role":"user", "content":"MAIN_TASK"},
            {"role":"assistant", "content":[{"type":"text","text":"EXPLANATION"},
                {"type":"thinking","thinking":"PRIVATE_THOUGHT"},
                {"type":"tool_use","name":"file_read_tool","id":"old","input":{"secret":"PRIVATE_ARGS"}}]},
            {"role":"user", "content":[{"type":"tool_result","tool_use_id":"old","content":"TEST_FAILED"}]},
        ])
        self.assertTrue(parent.persist_session_state())
        child, initial = await self.child()
        self.assertTrue(initial["sideContext"]["truncated"])
        self.assertEqual(initial["history"], [])
        engine = await child.ensure_engine(write=True)
        from xuloom.core.side_context import prepare, with_reference
        await prepare(engine, 32000)
        def wire():
            return str(with_reference(engine, [{"role":"user","content":"Explain"}]))
        for text in ("MAIN_TASK", "EXPLANATION", "TEST_FAILED", "file_read_tool"):
            self.assertIn(text, wire())
        for text in ("PRIVATE_THOUGHT", "PRIVATE_ARGS", "LATER_TASK"):
            self.assertNotIn(text, wire())
        self.assertLess(len(wire()), 40000)
        self.assertIn("reference only", engine._build_tool_prompt_summary())
        self.assertNotIn("spawn_agent", engine._get_effective_tools())
        self.assertNotIn("agent_tool", engine._get_effective_tools())
        parent.messages.append({"role":"user","content":"LATER_TASK"})
        self.assertTrue(parent.persist_session_state())
        await prepare(engine, 32000)
        self.assertNotIn("LATER_TASK", wire())
        live = await self.parent.dispatch("sessions.side.progress", {})
        with self.assertRaises(ValueError):
            await child.dispatch("sessions.side.sync", {**live, "parentSessionId":"other"})
        with patch.object(engine, "persist_session_state", return_value=False):
            with self.assertRaises(OSError):
                await child.dispatch("sessions.side.sync", live)
        self.assertNotIn("LATER_TASK", wire())
        await child.dispatch("sessions.side.sync", live)
        await prepare(engine, 32000)
        self.assertIn("LATER_TASK", wire())
        self.assertEqual(wire().count("MAIN_TASK"), 1)
        self.assertEqual(engine.messages, [])
        state = SessionManager(cwd=self.root).load_session_state(engine.session_id)
        self.assertNotIn("MAIN_TASK", str(state))
        self.assertNotIn("LATER_TASK", str(state))
        with self.assertRaises(ValueError):
            await child.dispatch("permissions.set", {"mode":"full"})
        with self.assertRaises(ValueError):
            await child.dispatch("collaboration.set", {"mode":"auto"})

    async def test_each_side_write_needs_approval_and_hidden_agent_calls_cannot_run(self):
        child, _ = await self.child()
        engine = await child.ensure_engine(write=True)
        prompts = []

        async def approve(request):
            prompts.append(request)
            return "always"

        engine.set_permission_handler(approve)
        engine.permission_manager.always_allow_tools.add("file_write_tool")
        for number in range(2):
            result = await engine._execute_tool_wrapper({"type":"tool_use", "name":"file_write_tool",
                "id":f"edit-{number}", "input":{"file_path":str(self.root / f"test{number}.txt"), "content":"ok"}},
                sys_print_callback=lambda _: None)
            self.assertFalse(result.get("is_error"), result)
            self.assertEqual(len(prompts), number + 1)
            self.assertTrue(prompts[-1].classifier_input["forced_prompt_reasons"])
        denied = await engine._execute_tool_wrapper({"type":"tool_use", "name":"spawn_agent", "id":"worker", "input":{}},
            sys_print_callback=lambda _: None)
        self.assertTrue(denied["is_error"])
        self.assertIn("side conversation", denied["content"])
        self.assertFalse(engine.subagent_registry)

    async def test_chinese_reference_respects_token_budget_and_rejects_rewritten_parent(self):
        from xuloom.core.side_context import prepare
        parent = await self.parent.ensure_engine(write=True)
        parent.messages.append({"role":"user", "content":"最近进展"*5000 + "最后一项"})
        self.assertTrue(parent.persist_session_state())
        child, _ = await self.child()
        engine = await child.ensure_engine(write=True)
        await prepare(engine, 9000)
        text = engine.tool_context["side_prompt"]
        self.assertIn("最后一项", text)
        self.assertLessEqual(engine.compactor._estimate_text_tokens(text), 3000)
        parent.messages[-1]["content"] = "rewritten"
        self.assertTrue(parent.persist_session_state())
        engine.tool_context.pop("side_reference")
        with self.assertRaisesRegex(ValueError, "同步主对话"):
            await prepare(engine, 9000)
        await child.dispatch("sessions.side.sync", await self.parent.dispatch("sessions.side.progress", {}))
        await prepare(engine, 9000)
        self.assertIn("rewritten", engine.tool_context["side_prompt"])

    async def test_side_model_changes_do_not_change_parent_or_new_chat_preferences(self):
        before = copy.deepcopy(load_config())
        child, _ = await self.child()
        await child.dispatch("config.select", {"connectionId": "fixture", "model": "one"})
        self.assertEqual(load_config(), before)
        self.assertEqual(self.parent.config()["model"], "two")
        self.assertEqual(child.config()["model"], "one")

    async def test_relation_survives_engine_save_and_reopen(self):
        child, initial = await self.child()
        engine = await child.ensure_engine(write=True)
        self.assertTrue(engine.persist_session_state())
        sid = initial["persistedId"]
        await child.close()
        restored = DesktopBridge(lambda _: None, self.root)
        self.addAsyncCleanup(restored.close)
        initial = await restored.dispatch("initialize", {"sessionId": sid})
        self.assertEqual(initial["sideChat"]["parentSessionId"], self.sid)

    async def test_quoted_skill_name_is_data_not_an_implicit_skill_invocation(self):
        child, _ = await self.child()
        engine = await child.ensure_engine(write=True)
        text = "> Source\n> $not-an-installed-skill\n\nExplain this phrase."
        with patch.object(engine.tool_context["skill_registry"], "resolve", side_effect=AssertionError("Quoted data activated a skill")):
            result = await engine._apply_selected_skills(text, None, None, [], None, None)
        self.assertEqual(result[0], text)

    async def test_nested_invalid_or_unowned_creation_is_refused(self):
        child, _ = await self.child()
        for bridge, params in [(child, {}), (self.parent, {"draft": "x" * 20001}), (self.parent, {"scope": "other"})]:
            with self.assertRaises(ValueError):
                await bridge.dispatch("sessions.side", params)
        fresh = DesktopBridge(lambda _: None, self.root)
        self.addAsyncCleanup(fresh.close)
        with self.assertRaises(ValueError):
            await fresh.dispatch("sessions.side", {})
