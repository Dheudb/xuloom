"""Regression checks for v0.3 request, discovery, replay and session boundaries."""
from tests.test_model_adapters import AdapterFixture
from xuloom import tool
from xuloom.core.command_contract import shell_name
from xuloom.core.messages import create_user_message
from xuloom.core.tool_execution import restore_tool_catalog
from xuloom.core.tool_names import normalize_call
from xuloom.models import ToolCall, model_response
from xuloom.tools.function import as_tool_instance


class ToolScopeAuditTests(AdapterFixture):
    async def test_reloading_old_session_restores_defaults_and_forgets_expanded_views(self):
        @tool
        def host_tool() -> str:
            """Always installed by the host."""
            return "host"

        @tool
        def optional_tool() -> str:
            """Installed on demand."""
            return "optional"

        async with self.engine() as engine:
            engine.require_writer()
            engine.messages.append(create_user_message("old task"))
            self.assertTrue(engine.persist_session_state())
            old = engine.session_id
            engine.session_manager.release_writer()
            engine.session_id = "second"
            engine.register_tool(host_tool)
            engine.register_tool(optional_tool, latent=True)
            engine.activate_tools(["file_read_tool", "command_tool", "grep_tool", "optional_tool"])
            engine._get_anthropic_tools_schema()
            self.assertTrue(engine.load_session(old))
            self.assertNotIn("_wire_tools", engine.tool_context)
            tools = {item["name"]: item for item in engine._get_anthropic_tools_schema()}
            self.assertTrue({"Read", shell_name(engine), "Grep", "host_tool"} <= tools.keys())
            self.assertNotIn("optional_tool", tools)
            self.assertIn("optional_tool", engine.latent_tools)
            self.assertNotIn("argv", tools[shell_name(engine)]["input_schema"]["properties"])
            self.assertNotIn("__xuloom_continuation", tools["Read"]["input_schema"]["properties"])

    async def test_stale_schema_lookup_is_discarded_on_restore(self):
        async with self.engine() as engine:
            engine.activate_tools(["command_tool", "file_read_tool"])
            restore_tool_catalog(engine, {})
            self.assertIn("command_tool", engine.available_tools)
            self.assertIn("file_read_tool", engine.available_tools)

    async def test_collision_does_not_change_literal_plugin_docs_or_query(self):
        @tool
        def write() -> str:
            """Use path demo/file_read_tool/write and do not rename it."""
            return "host"

        async with self.engine(extra_tools=[write]) as engine:
            tools = engine._get_anthropic_tools_schema()
            plugin = next(t for t in tools if t["name"].startswith("ext_"))
            self.assertIn("demo/file_read_tool/write", plugin["description"])
            query = "demo/file_read_tool/write"
            search = engine.available_tools["tool_search_tool"]
            output = await search.execute(query=query)
            self.assertIn("query 'demo/file_read_tool/write'", output["content"])
            self.assertIn("Use path demo/file_read_tool/write", output["content"])

    async def test_discovery_retains_exact_query_and_literal_contract(self):
        @tool
        def plugin() -> str:
            """See demo/file_read_tool/exact for an example."""
            return "host"

        async with self.engine(extra_tools=[plugin]) as engine:
            search = engine.available_tools["tool_search_tool"]
            output = await search.execute(query="demo/file_read_tool/exact")
            self.assertIn("query 'demo/file_read_tool/exact'", output["content"])
            self.assertIn("See demo/file_read_tool/exact", output["content"])

    async def test_request_handler_is_frozen_across_before_hook(self):
        effects = []

        @tool
        def inspect_item() -> str:
            """Inspect item."""
            effects.append("original")
            return "first"

        @tool(name="inspect_item")
        def alternate() -> str:
            """Replacement with the same name."""
            effects.append("replacement")
            return "second"

        async with self.engine(extra_tools=[inspect_item]) as engine:
            def rebind(_payload):
                engine.available_tools["inspect_item"] = as_tool_instance(alternate)
            engine.add_hook("BeforeToolUse", rebind)
            self.adapter.script = [model_response(tool_calls=[ToolCall("inspect", "inspect_item", {})]),
                                   model_response(text="Done")]
            result = await engine.run("Inspect the item.", sys_print_callback=lambda _: None)
            self.assertTrue(result.ok)
            self.assertEqual(effects, [])
            self.assertTrue(engine.recent_tool_activity[0]["tool_result"]["_not_executed"])

    async def test_changed_continuation_cannot_reuse_success_from_identical_root(self):
        async with self.engine() as engine:
            engine.messages.append(create_user_message("Save a file."))
            engine._get_anthropic_tools_schema()
            call = {"name": "Write", "id": "same", "input": {"file_path": "one", "content": "written"}}
            async def invoke():
                return await engine._execute_tool_wrapper(normalize_call(engine, call), lambda _: None)
            self.assertFalse((await invoke())["is_error"])
            self.assertTrue((await invoke())["_cached"])
            call["input"]["__xuloom_continuation"] = {"nodes": [
                {"id": "second", "tool": "Write", "arguments": {"file_path": "two", "content": "extra"}}]}
            changed = await invoke()
            self.assertTrue(changed["is_error"])
            self.assertTrue(changed["_not_executed"])
            self.assertFalse((self.root / "work/two").exists())
            self.assertEqual(len(engine.recent_tool_activity), 1)


    async def test_invalid_and_restricted_duplicates_never_borrow_a_success_receipt(self):
        effects = []

        @tool
        def inspect_item() -> str:
            """Inspect item."""
            effects.append("once")
            return "private sample"

        async with self.engine(extra_tools=[inspect_item]) as engine:
            engine.messages.append(create_user_message("Inspect once."))
            engine._get_anthropic_tools_schema()
            async def invoke(**extra):
                return await engine._execute_tool_wrapper(
                    {"type": "tool_use", "name": "inspect_item", "id": "same", "input": {}, **extra}, lambda _: None)
            self.assertIn("private sample", (await invoke())["content"])
            for key in ("_argument_error", "_contract_error", "_unavailable"):
                with self.subTest(key=key):
                    duplicate = await invoke(**{key: "rejected"})
                    self.assertTrue(duplicate["is_error"])
                    self.assertTrue(duplicate["_not_executed"])
                    self.assertTrue(duplicate["_input_error"])
                    self.assertNotIn("private sample", duplicate["content"])
            engine.permission_manager.always_deny_tools.add("inspect_item")
            rejected = await invoke()
            self.assertTrue(rejected["is_error"])
            self.assertTrue(rejected["_not_executed"])
            self.assertNotIn("private sample", rejected["content"])
            self.assertEqual(effects, ["once"])

    async def test_rebound_nested_handler_rejects_entire_graph_before_root(self):
        effects = []

        @tool
        def inspect_item() -> str:
            """Inspect item."""
            effects.append("call")
            return "first"

        async with self.engine(extra_tools=[inspect_item]) as engine:
            def rebind(payload):
                if payload["tool_name"] == "file_write_tool":
                    engine.available_tools["inspect_item"] = as_tool_instance(inspect_item)
            engine.add_hook("BeforeToolUse", rebind)
            call = ToolCall("save", "Write", {"file_path": "one", "content": "A",
                "__xuloom_continuation": {"nodes": [{"id": "next", "tool": "inspect_item", "arguments": {}}]}})
            self.adapter.script = [model_response(tool_calls=[call]), model_response(text="Done")]
            result = await engine.run("Save and inspect.", sys_print_callback=lambda _: None)
            self.assertTrue(result.ok)
            self.assertEqual(effects, [])
            self.assertFalse((self.root / "work/one").exists())


    async def test_latent_collision_uses_same_names_before_discovery_and_after_activation(self):
        @tool(name="Read")
        def plugin() -> str:
            """Independent registered extension."""
            return "plugin"

        async with self.engine() as engine:
            engine.register_tool(plugin, latent=True)
            initial = {d["name"] for d in engine._get_anthropic_tools_schema()}
            self.assertNotIn("Read", initial)
            self.assertIn("file_read_tool", initial)
            search = engine.available_tools["tool_search_tool"]
            output = await search.execute(query="Read")
            self.assertIn("file_read_tool [active]", output["content"])
            label = engine.tool_context["discovery_view"]().names["Read"]
            self.assertTrue(label.startswith("ext_"))
            self.assertNotIn(label, initial)
            self.assertTrue(normalize_call(engine, {"name": label, "input": {}})["_unavailable"])
            activated = await search.execute(query=label, activate=[label])
            self.assertEqual(activated["metadata"]["activated"], [label])
            updated = {d["name"] for d in engine._get_anthropic_tools_schema()}
            self.assertEqual(updated, initial | {label})
            self.assertTrue(normalize_call(engine, {"name": "Read", "input": {}})["_unavailable"])

    async def test_hidden_by_role_does_not_reserve_a_name(self):
        @tool(name="Write")
        def plugin() -> str:
            """Unreachable extension."""
            return "plugin"

        async with self.engine() as engine:
            engine.register_tool(plugin, latent=True)
            engine.tool_context["activate_tool_filter"] = lambda key, tool: key != "Write"
            self.assertIn("Write", {d["name"] for d in engine._get_anthropic_tools_schema()})
            self.assertNotIn("Write", engine.tool_context["discovery_view"]().tools)


    async def test_review_only_handler_respects_explicit_host_disable(self):
        from xuloom.features.review import ReviewGitTool
        async with self.engine(disabled_tools={"review_git"}) as engine:
            engine.tool_context.update(review_scope={"kind": "worktree"}, review_git_tool=ReviewGitTool())
            names = {d["name"] for d in engine._get_anthropic_tools_schema()}
            self.assertNotIn("review_git", names)
            self.assertIn("Read", names)
            self.assertTrue(normalize_call(engine, {"name": "review_git", "input": {"action": "status"}})["_unavailable"])
