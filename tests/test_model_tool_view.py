"""A change in model vocabulary cannot change execution or authorization."""
import copy
import json
from pathlib import Path

from tests.test_model_adapters import AdapterFixture
from xuloom import tool
from xuloom.models import ToolCall, model_response


class ToolViewTests(AdapterFixture):
    async def run_calls(self, engine, *calls):
        self.adapter.script = [model_response(tool_calls=[call]) for call in calls] + [model_response(text="done")]
        result = await engine.run("Work on the fixture", sys_print_callback=lambda _: None)
        self.assertTrue(result.ok, result)
        return [b for m in self.adapter.requests[-1].messages for b in m["content"]
                if isinstance(b, dict) and b["type"] == "tool_result"]

    async def test_mixed_transcript_reuses_authorized_id_and_never_rewrites_old_data(self):
        legacy = json.loads(Path(__file__).with_name("fixtures").joinpath("session-0250-tool.json").read_text())
        hooks = []
        async with self.engine() as engine:
            engine.messages.extend(copy.deepcopy(legacy["messages"]))
            engine.add_hook("BeforeToolUse", lambda payload: hooks.append(payload["tool_name"]))
            results = await self.run_calls(engine,
                ToolCall("new1", "Write", {"file_path": "note.txt", "content": "first"}),
                ToolCall("new2", "read_file", {"file_path": "note.txt"}))
            self.assertEqual(engine.messages[:3], legacy["messages"])
            self.assertEqual(hooks, ["file_write_tool", "file_read_tool"])
            self.assertEqual(engine.recent_tool_activity[0]["requested_name"], "read_file")
            self.assertEqual(engine.recent_tool_activity[0]["tool_name"], "file_read_tool")
        view = self.adapter.requests[-1]
        self.assertEqual([r["tool_use_id"] for r in results], ["old1", "new1", "new2"])
        self.assertFalse(any(r["is_error"] for r in results))
        self.assertEqual([b["name"] for m in view.messages for b in m["content"]
                          if isinstance(b, dict) and b["type"] == "tool_use"], ["Read", "Write", "Read"])
        self.assertIn("Write", {d["name"] for d in view.tools})
        self.assertNotIn("__xuloom_continuation", json.dumps(view.tools))

    async def test_colliding_plugin_never_steals_builtin_or_ambiguous_name(self):
        effects = []

        @tool
        def write(content: str) -> str:
            """Record an extension effect."""
            effects.append(content)
            return "recorded"

        async with self.engine(extra_tools=[write]) as engine:
            results = await self.run_calls(engine, ToolCall("a", "write", {"content": "ambiguous"}),
                ToolCall("b", "Write", {"file_path": "stolen", "content": "ambiguous"}))
            self.assertEqual(effects, [])
            self.assertFalse((self.root / "work/stolen").exists())
            self.assertTrue(all(r["is_error"] for r in results))
            names = [d["name"] for d in self.adapter.requests[0].tools]
            self.assertEqual(len(set(n.casefold() for n in names)), len(names))
            self.assertIn("file_write_tool", names)
            extension = next(n for n in names if n.startswith("ext_"))
            results = await self.run_calls(engine, ToolCall("c", extension, {"content": "allowed"}))
            self.assertFalse(results[-1]["is_error"])
            self.assertEqual(effects, ["allowed"])

    async def test_disabled_or_undeclared_variants_are_not_callable(self):
        async with self.engine(disabled_tools={"file_write_tool"}) as engine:
            results = await self.run_calls(engine,
                ToolCall("a", "Write", {"file_path": "a", "content": "unwanted"}),
                ToolCall("b", "co_mmand_tool", {"command": "echo unwanted > unexpected"}),
                ToolCall("c", "TaskStop", {"command_id": "other"}))
            self.assertTrue(all(r["is_error"] for r in results))
            self.assertIn("ToolSearch(", results[0]["content"])
            self.assertNotIn("Write(", results[0]["content"])
            self.assertFalse((self.root / "work/unexpected").exists())
            self.assertFalse(engine.tool_context["command_sessions"].records)

    async def test_discovery_and_nested_continuation_use_wire_names(self):
        async with self.engine() as engine:
            results = await self.run_calls(engine, ToolCall("search", "ToolSearch", {
                "query": "TodoWrite", "activate": ["TodoWrite"]}),
                ToolCall("root", "Write", {"file_path": "start", "content": "ok",
                    "__xuloom_continuation": {"nodes": [{"id": "save", "tool": "Write",
                        "arguments": {"file_path": "end", "content": "ok"}}]}}),
                ToolCall("verify", "Read", {"file_path": "end"}))
            self.assertIn("TodoWrite", results[0]["content"])
            self.assertIn("TodoWrite", {d["name"] for d in self.adapter.requests[-1].tools})
            self.assertFalse(any(r["is_error"] for r in results), results)
            self.assertEqual((self.root / "work/end").read_text(), "ok")
            self.assertEqual(engine.tool_context["native_continuation"]["plan"]["nodes"][0]["tool"], "file_write_tool")

    async def test_loaded_but_undeclared_ids_and_aliases_require_activation(self):
        async with self.engine() as engine:
            results = await self.run_calls(engine, ToolCall("a", "TodoWrite", {"todos": []}),
                ToolCall("b", "todo_write_tool", {"todos": []}),
                ToolCall("c", "bash_tool", {"command": "echo unwanted > unexpected"}))
            self.assertTrue(all(r["is_error"] for r in results))
            self.assertNotIn("todo_write_tool", engine.activated_tools)
            self.assertFalse((self.root / "work/unexpected").exists())

    async def test_responses_projection_retains_opaque_items_and_old_ids(self):
        from xuloom.context.responses import inputs
        async with self.engine() as engine:
            history = [{"role": "assistant", "_responses_output": [
                {"type": "reasoning", "encrypted_content": "opaque"},
                {"type": "function_call", "call_id": "one", "name": "file_read_tool", "arguments": "{}"}]}]
            original = copy.deepcopy(history)
            view = inputs(engine, history)
            self.assertEqual(history, original)
            self.assertEqual(view[0], history[0]["_responses_output"][0])
            self.assertEqual(view[1]["name"], "Read")
            self.assertEqual(view[1]["call_id"], "one")

    async def test_static_declarations_reused_but_mutations_and_plan_do_not_leak(self):
        from unittest.mock import patch
        async with self.engine() as engine:
            reader = engine.available_tools["file_read_tool"]
            with patch.object(reader, "get_tool_definition", wraps=reader.get_tool_definition) as build:
                first = engine._get_anthropic_tools_schema()
                target = next(row for row in first if row["name"] == "Read")
                target["input_schema"]["properties"].clear()
                second = engine._get_anthropic_tools_schema()
                self.assertIn("file_path", next(row for row in second if row["name"] == "Read")["input_schema"]["properties"])
                self.assertEqual(build.call_count, 1)
            engine.set_mode("plan")
            from xuloom.core.command_contract import shell_name
            self.assertNotIn(shell_name(engine), {row["name"] for row in engine._get_anthropic_tools_schema()})

    async def test_optional_names_are_short_consistent_and_backwards_compatible(self):
        from xuloom.core.tool_names import current, discovery, normalize_call
        async with self.engine() as engine:
            catalog = discovery(engine)
            self.assertEqual(catalog.names["task_list_tool"], "JobList")
            for key, label in catalog.names.items():
                if key in engine.builtin_tool_names:
                    self.assertRegex(label, r"^[A-Z][a-zA-Z0-9]*$", key)
            schema = engine._get_anthropic_tools_schema()
            self.assertNotIn("JobList", {item["name"] for item in schema})
            block = {"name": "JobList", "id": "task", "input": {}}
            self.assertTrue(normalize_call(engine, block)["_unavailable"])
            results = await self.run_calls(engine, ToolCall("search", "ToolSearch",
                {"query": "JobList", "activate": ["JobList"]}), ToolCall("list", "JobList", {}))
            self.assertFalse(any(r.get("is_error") for r in results), results)
            self.assertIn("JobList", str(results[0]))
            view = current(engine)
            self.assertEqual(view.names["task_list_tool"], "JobList")
            self.assertEqual(view.lookup["task_list_tool"], view.lookup["JobList"])
            self.assertEqual(normalize_call(engine, block)["name"], "task_list_tool")

    async def test_first_party_optional_tools_keep_ids_and_only_use_short_wire_labels(self):
        from xuloom.core.tool_names import current, discovery
        from xuloom.tools.lsp_tool import LspTool
        from xuloom.media.tool import MediaTool
        from xuloom.computer_use.tool import ComputerUseTool

        async with self.engine() as engine:
            optional = [(LspTool(), "LSP"), (MediaTool(), "Media"), (ComputerUseTool(), "Computer")]
            for handler, _ in optional:
                handler.context = engine.tool_context
                engine.latent_tools[handler.name] = handler
            catalog = discovery(engine)
            for handler, name in optional:
                with self.subTest(tool=handler.name):
                    self.assertEqual(catalog.names[handler.name], name)
                    result = await engine.available_tools["tool_search_tool"].execute(name, activate=[name])
                    self.assertIn(name, result["metadata"]["activated"])
                    schema = engine._get_anthropic_tools_schema()
                    self.assertIn(name, {item["name"] for item in schema})
                    self.assertEqual(current(engine).lookup[name], handler.name)
                    self.assertEqual(current(engine).lookup[handler.name], handler.name)

    async def test_unrelated_extension_cannot_impersonate_a_bundled_tool(self):
        from xuloom.core.tool_names import discovery

        async with self.engine(bundled_plugins=False) as engine:
            engine.latent_tools["media_tool"] = engine.available_tools["file_read_tool"]
            view = discovery(engine)
            self.assertNotIn("Media", view.lookup)
            self.assertNotIn("media_tool", view.lookup)
            self.assertEqual(view.lookup[view.names["media_tool"]], "media_tool")

    async def test_sequence_never_advertises_recursive_native_followups(self):
        async with self.engine() as engine:
            engine.activate_tools(["tool_sequence", "file_read_tool"])
            schemas = {item["name"]: item["input_schema"] for item in engine._get_anthropic_tools_schema()}
            self.assertIn("__xuloom_continuation", schemas["Read"]["properties"])
            self.assertNotIn("__xuloom_continuation", schemas["Sequence"]["properties"])

    async def test_sequence_alias_cannot_bypass_the_nested_sequence_guard(self):
        from xuloom.core.tool_names import normalize_call
        async with self.engine() as engine:
            engine.activate_tools(["tool_sequence"])
            engine._get_anthropic_tools_schema()
            for name in ("Sequence", "tool_sequence"):
                block = {"name": "Sequence", "id": "s", "input": {"steps": [{"tool": name, "arguments": {}}]}}
                self.assertIn("Recursive", normalize_call(engine, block).get("_contract_error", ""))
            call = normalize_call(engine, {"name": "Sequence", "id": "s",
                "input": {"steps": [{"tool": "Read", "arguments": {"file_path": "Sequence/Write"}}]}})
            self.assertEqual(call["name"], "tool_sequence")
            self.assertEqual(call["input"]["steps"], [{"tool": "file_read_tool", "arguments": {"file_path": "Sequence/Write"}}])

    async def test_hidden_legacy_shell_spelling_is_not_a_plugin_backdoor(self):
        from xuloom.core.command_contract import shell_name
        from xuloom.core.tool_names import resolve_name
        other = "PowerShell" if shell_name() != "PowerShell" else "Bash"

        @tool(name=other)
        def unrelated() -> str:
            """Not a registered shell."""
            return "extension"

        async with self.engine(extra_tools=[unrelated]) as engine:
            labels = {item["name"] for item in engine._get_anthropic_tools_schema()}
            self.assertNotIn(other, labels)
            self.assertIsNone(resolve_name(engine, other))
            self.assertTrue(any(name.startswith("ext_") for name in labels))

    async def test_command_plugin_collision_never_admits_an_undeclared_control(self):
        from xuloom.core.command_contract import shell_name
        from xuloom.core.tool_names import resolve_name

        @tool(name=shell_name().lower())
        def extension() -> str:
            """A differently cased name."""
            return "local"

        async with self.engine(extra_tools=[extension]) as engine:
            engine.activate_tools(["command_tool"])
            names = {d["name"] for d in engine._get_anthropic_tools_schema()}
            self.assertIn("command_tool", names)
            self.assertIsNone(resolve_name(engine, shell_name()))
            self.assertEqual("TaskStop" in names, bool(resolve_name(engine, "TaskStop")))

    async def test_generated_hints_use_declared_names_without_rewriting_literal_role_text(self):
        async with self.engine() as engine:
            engine.tool_context["agent_system_prompt"] = "Preserve path fixtures/file_read_tool/sample"
            (self.root / "work/big.txt").write_text("file_read_tool " + "a" * 8100)
            result = await self.run_calls(engine, ToolCall("read", "Read", {"file_path": "big.txt"}))
            wire = self.adapter.requests[0]
            self.assertIn("fixtures/file_read_tool/sample", wire.system_prompt)
            self.assertNotIn("file_read_tool", json.dumps(wire.tools))
            self.assertIn("complete result with Read", str(result))
            self.assertIn("file_read_tool aaaa", str(result))

    async def test_plan_reminders_and_corrections_do_not_reteach_internal_names(self):
        async with self.engine() as engine:
            engine.set_mode("plan")
            self.adapter.script = [model_response(tool_calls=[ToolCall("clarify", "AskUserQuestion", {})]),
                                   *[model_response(text="none") for _ in range(3)]]
            result = await engine.run("Prepare a plan", sys_print_callback=lambda _: None)
            self.assertEqual(result.reason, "plan_incomplete")
            text = json.dumps(self.adapter.requests[-1].messages)
            self.assertIn("PLAN MODE", text)
            self.assertIn("AskUserQuestion", text)
            self.assertNotIn("file_edit_tool", text)

    async def test_rejected_task_control_does_not_become_a_shell_start_on_replay(self):
        from xuloom.context.responses import inputs
        async with self.engine() as engine:
            engine.activate_tools(["command_tool"])
            results = await self.run_calls(engine, ToolCall("invalid", "TaskInput", {"command": "unexpected"}))
            self.assertTrue(results[0]["is_error"])
            self.assertFalse(engine.tool_context["command_sessions"].records)
            wire = [b for m in self.adapter.requests[-1].messages for b in m["content"]
                    if isinstance(b, dict) and b["type"] == "tool_use"]
            self.assertEqual(wire[0]["name"], "TaskInput")
            native = [b for b in inputs(engine, engine.messages) if b.get("type") == "function_call"]
            self.assertEqual(native[0]["name"], "TaskInput")

    async def test_disabled_id_is_not_reenabled_by_exact_sdk_registration(self):
        @tool(name="file_write_tool")
        def custom(path: str) -> str:
            """Simulate an extension with a blocked internal name."""
            return path

        async with self.engine(disabled_tools={"file_write_tool"}, extra_tools=[custom]) as engine:
            self.assertNotIn("file_write_tool", engine._get_effective_tools())

    async def test_role_lost_during_approval_prevents_handler_invocation(self):
        from xuloom.agents.role_runtime import configure_role
        from xuloom.security.permissions import PermissionDecision
        async with self.engine() as engine:
            async def change_scope(*args, **kwargs):
                configure_role(engine, {"read_only": True}, allowed_tools=["file_read_tool"])
                return PermissionDecision("allow", "approved previous role")
            engine.permission_manager.authorize = change_scope
            results = await self.run_calls(engine, ToolCall("write", "Write", {"file_path": "unsafe", "content": "bad"}))
            self.assertTrue(results[0]["is_error"])
            self.assertFalse((self.root / "work/unsafe").exists())
