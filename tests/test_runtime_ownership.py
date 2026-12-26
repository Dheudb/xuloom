"""Single-owner invariants at the SDK, persistence, and legacy mapping boundaries."""
from unittest.mock import patch

from tests.test_model_adapters import AdapterFixture
from xuloom.core.engine import QueryEngine
from xuloom.core.run_result import PersistenceError


class RuntimeStateTests(AdapterFixture):
    async def test_rebinding_visible_before_checkpoint_and_after_parent_transfer(self):
        async with self.engine() as engine, self.engine() as child:
            context = engine.tool_context
            engine.messages = [{"role": "user", "content": "v1"}]
            for key in ("messages", "in_progress_tools", "recent_tool_activity", "loop_transition_history",
                        "post_sampling_history", "session_token_usage", "token_usage_history", "subagent_registry"):
                with self.subTest(key=key):
                    value = getattr(engine, key).copy()
                    setattr(engine, key, value)
                    self.assertIs(context[key], value)
                    self.assertIs(dict(context)[key], value)
                    self.assertIs(context.copy()[key], value)
            child.inherit_state_from_parent(parent_messages=engine.messages)
            self.assertIs(child.tool_context["messages"], child.messages)
            child.messages[0]["content"] = "v2"
            self.assertEqual(context["messages"][0]["content"], "v1")

    async def test_no_shadowing_and_plugin_slots_stay_mutable(self):
        async with self.engine() as engine:
            context = engine.tool_context
            context.update(example="value")
            self.assertEqual(context.pop("example"), "value")
            with self.assertRaises(TypeError):
                context["messages"] = []
            with self.assertRaises(TypeError):
                del context["in_progress_tools"]
            self.assertIs(context["messages"], engine.messages)
            self.assertNotIn("_api_key", context)
            self.assertNotIn("config", context)

    async def test_bulk_slot_restore_does_not_roll_back_live_session(self):
        async with self.engine() as engine:
            context = engine.tool_context
            callback = context["persist_pipeline"]
            with patch.dict(context, persist_pipeline=lambda: False):
                engine.messages = [{"role": "user", "content": "new"}]
                self.assertFalse(context["persist_pipeline"]())
            self.assertIs(context["persist_pipeline"], callback)
            self.assertIs(context["messages"], engine.messages)
            edited = context.copy()
            edited["messages"] = []
            with self.assertRaises(TypeError):
                context.update(edited)

    async def test_manager_views_fresh_detached_and_lazy(self):
        async with self.engine() as engine:
            context = engine.tool_context
            engine.permission_manager.always_deny_tools.add("private_tool")
            engine.artifact_tracker.attachments.append({"name": "proof"})
            engine.file_state_cache.entries["test"] = {"has_been_read": True}
            with patch.object(engine.artifact_tracker, "export_state", wraps=engine.artifact_tracker.export_state) as export:
                self.assertIn("artifact_tracker_state", context)
                engine._sync_message_context()
                self.assertEqual(export.call_count, 0)
                self.assertEqual(context["artifact_tracker_state"]["attachments"][0]["name"], "proof")
                self.assertEqual(export.call_count, 1)
            context["permission_state"]["always_deny_tools"].clear()
            context["artifact_tracker_state"]["attachments"].clear()
            context["file_state_cache_state"]["entries"].clear()
            self.assertIn("private_tool", context["permission_state"]["always_deny_tools"])
            self.assertIn("test", engine.file_state_cache.entries)
            self.assertEqual(len(engine.artifact_tracker.attachments), 1)
            self.assertTrue(context["read_file_state"]["test"])

    async def test_switch_rollback_restores_identity_and_context_extensions(self):
        async with self.engine() as engine:
            context = engine.tool_context
            marker = context["example"] = object()
            before = engine.messages = [{"role": "user", "content": "pending"}]
            def fail():
                self.assertIs(context["messages"], engine.messages)
                self.assertEqual(context["primary_model"], "other")
                return False
            with patch.object(engine, "persist_session_state", side_effect=fail):
                with self.assertRaises(PersistenceError):
                    engine.switch_model_runtime(model="other")
            self.assertIs(context, engine.tool_context)
            self.assertIs(context["messages"], before)
            self.assertIs(context["example"], marker)
            self.assertEqual(context["primary_model"], "m")
            engine.switch_model_runtime(model="new", persist=False)
            self.assertEqual(context["primary_model"], "new")
            self.assertIs(context["messages"], engine.messages)

    async def test_standalone_worker_releases_only_its_own_writer(self):
        async with self.engine() as parent:
            parent.require_writer()
            worker = self.engine(agent_depth=1)
            manager = worker.session_manager
            try:
                async with worker:
                    worker.require_writer()
                self.assertFalse(manager.owns_writer(worker.session_id))
            finally:
                manager.release_writer()
            async with self.engine(agent_depth=1) as child:
                child.session_manager = parent.session_manager
            self.assertTrue(parent.session_manager.owns_writer(parent.session_id))

            async with QueryEngine(parent.config.replace(agent_depth=1), _shared_managers={
                    "session_manager": parent.session_manager}) as borrowed:
                def restore(sid, _state):
                    borrowed.session_id = sid
                    return True
                with patch.object(parent.session_manager, "load_session_state", return_value={}), \
                        patch.object(borrowed, "_restore_session", side_effect=restore):
                    self.assertTrue(borrowed.load_session("borrowed-target"))
                self.assertTrue(parent.session_manager.owns_writer(parent.session_id))
            self.assertTrue(parent.session_manager.owns_writer(parent.session_id))

    async def test_restore_rollback_keeps_custom_context_and_manager_identity(self):
        async with self.engine() as engine:
            context = engine.tool_context
            custom = context["plugin_words"] = ["before"]
            saved = engine.messages
            def fail(*args):
                context["plugin_words"].append("after")
                context["injected"] = 42
                engine.messages = [{"role": "user", "content": "rejected"}]
                raise RuntimeError("rollback")

            with patch.object(engine, "_restore_session", side_effect=fail), \
                    patch.object(engine.session_manager, "load_session_state", return_value={}):
                with self.assertRaises(RuntimeError):
                    engine.load_session("rejected")
            self.assertIs(context, engine.tool_context)
            self.assertIs(context["messages"], saved)
            self.assertIs(context["plugin_words"], custom)
            self.assertEqual(custom, ["before"])
            self.assertNotIn("injected", context)
