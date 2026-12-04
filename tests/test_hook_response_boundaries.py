"""Malformed guard-hook responses cannot authorize real tool effects."""
import unittest
import json
from xuloom.models import ToolCall, model_response
from tests.test_model_adapters import AdapterFixture


class HookResponseBoundaryTests(AdapterFixture):
    async def test_template_empty_replacement_is_respected(self):
        config = self.root / "work" / ".xuloom" / "hooks.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"BeforeToolUse": [{"tools": ["file_write_tool"], "updated_input": {}}]}))
        seen = []
        async with self.engine() as engine:
            engine.add_hook("BeforeToolUse", lambda p: seen.append(p["tool_input"]))
            self.adapter.script = [model_response(tool_calls=[ToolCall("empty-template", "file_write_tool", {
                "file_path": "should-not-exist.txt", "content": "old arguments executed"
            })]), model_response(text="finished")]
            await engine.run("Try writing", sys_print_callback=lambda *_: None)
        self.assertEqual(seen[0], {}, "Later guard saw original arguments instead of the configured empty replacement")
        self.assertFalse((self.root / "work" / "should-not-exist.txt").exists())

    async def test_empty_replacement_preserves_optional_tool_defaults_and_permission_input(self):
        from xuloom import tool
        calls, checked = [], []

        @tool(name="optional_hook_probe", read_only=True)
        def probe(value: str = "default") -> str:
            """Record the argument actually executed."""
            calls.append(value)
            return value

        config = self.root / "work" / ".xuloom" / "hooks.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"BeforeToolUse": [{"tools": ["optional_hook_probe"], "updated_input": {}}]}))
        handler = probe()
        handler.check_permissions = lambda payload: checked.append(payload["input_payload"])
        async with self.engine(extra_tools=[handler]) as engine:
            self.adapter.script = [model_response(tool_calls=[ToolCall("empty-default", "optional_hook_probe",
                {"value": "discard me"})]), model_response(text="finished")]
            await engine.run("Run the probe", sys_print_callback=lambda *_: None)
            receipt = next(row["tool_result"] for row in engine.recent_tool_activity
                           if row["tool_use_id"] == "empty-default")
        self.assertEqual(calls, ["default"])
        self.assertEqual(checked, [{}])
        self.assertFalse(receipt["is_error"])

    async def test_python_empty_replacement_is_respected(self):
        async with self.engine() as engine:
            engine.add_hook("BeforeToolUse", lambda p: {"updated_input": {}})
            self.adapter.script = [model_response(tool_calls=[ToolCall("empty-python", "file_write_tool", {
                "file_path": "should-not-exist.txt", "content": "old arguments executed"
            })]), model_response(text="finished")]
            await engine.run("Try writing", sys_print_callback=lambda *_: None)
        self.assertFalse((self.root / "work" / "should-not-exist.txt").exists())

    async def test_tool_allow_aliases_cannot_bypass_explicit_approval_or_delegated_authority(self):
        from xuloom.security.permissions import PermissionDecision
        aliases = ["approve", "accept", {"behavior": "approve"}, PermissionDecision(" ALLOW ")]
        for gate in ("prompt", "delegated"):
            for index, decision in enumerate(aliases):
                with self.subTest(gate=gate, decision=decision):
                    calls = []
                    filename = f"alias-{gate}-{index}.txt"
                    async with self.engine() as engine:
                        handler = engine.available_tools["file_write_tool"]
                        handler.check_permissions = lambda context, result=decision: result
                        async def deny(*args):
                            calls.append(args)
                            return "deny" if gate == "prompt" else PermissionDecision("deny", source="parent")
                        if gate == "prompt":
                            engine.permission_manager.always_ask_tools.add("file_write_tool")
                            engine.permission_manager.set_prompt_handler(deny)
                        else:
                            engine.permission_manager.delegated_authorizer = deny
                        self.adapter.script = [model_response(tool_calls=[ToolCall(f"alias-{gate}-{index}", "file_write_tool",
                            {"file_path": filename, "content": "must not be written"})]), model_response(text="finished")]
                        await engine.run("Try the guarded write", sys_print_callback=lambda *_: None)
                    self.assertFalse((self.root / "work" / filename).exists())
                    self.assertEqual(len(calls), 1)

    async def test_invalid_tool_permission_return_never_writes(self):
        for index, decision in enumerate([False, True, [], 42]):
            with self.subTest(decision=decision):
                filename = f"permission-{index}.txt"
                async with self.engine() as engine:
                    handler = engine.available_tools["file_write_tool"]
                    handler.check_permissions = lambda context, result=decision: result
                    self.adapter.script = [model_response(tool_calls=[ToolCall(f"permission-{index}", "file_write_tool",
                        {"file_path": filename, "content": "must not be written"})]), model_response(text="finished")]
                    await engine.run("Try the guarded write", sys_print_callback=lambda *_: None)
                    receipt = next(row["tool_result"] for row in engine.recent_tool_activity
                                   if row["tool_use_id"] == f"permission-{index}")
                self.assertFalse((self.root / "work" / filename).exists())
                self.assertTrue(receipt["is_error"])
                self.assertIn("tool_check_invalid", str(receipt))

    async def test_supported_tool_permission_returns_remain_valid(self):
        from xuloom.security.permissions import PermissionDecision
        for index, decision in enumerate([None, "allow", {"behavior": "allow"}, PermissionDecision("allow")]):
            with self.subTest(decision=decision):
                filename = f"permission-ok-{index}.txt"
                async with self.engine() as engine:
                    handler = engine.available_tools["file_write_tool"]
                    handler.check_permissions = lambda context, result=decision: result
                    self.adapter.script = [model_response(tool_calls=[ToolCall(f"permission-ok-{index}", "file_write_tool",
                        {"file_path": filename, "content": "allowed"})]), model_response(text="finished")]
                    await engine.run("Write", sys_print_callback=lambda *_: None)
                self.assertEqual((self.root / "work" / filename).read_text(), "allowed")

    async def test_invalid_guard_result_never_writes_the_requested_file(self):
        invalid = ["reject", False, {"decision": "rejcet"}, {"decision": False},
                   {"updated_input": []}, {"decison": "reject"}]
        for index, answer in enumerate(invalid):
            with self.subTest(answer=answer):
                filename = f"guard-{index}.txt"
                async with self.engine() as engine:
                    engine.add_hook("BeforeToolUse", lambda payload, value=answer: value,
                                    tools=["file_write_tool"])
                    self.adapter.script = [model_response(tool_calls=[ToolCall(f"call-{index}", "file_write_tool",
                        {"file_path": filename, "content": "must not be written"})]), model_response(text="finished")]
                    await engine.run("Try the guarded write", sys_print_callback=lambda *_: None)
                self.assertFalse((self.root / "work" / filename).exists(),
                                 "Malformed guard output silently authorized the original write")

    async def test_invalid_guard_configuration_never_writes_the_requested_file(self):
        invalid = [[], {"BeforeToolUse": {}}, {"BeforeToolUse": "reject"},
                   {"BeforeToolUse": [{"behavior": "rejcet"}]},
                   {"BeforeToolUse": [{"behavior": "reject", "tools": "file_write_tool"}]},
                   {"BeforeToolUse": [{"behavior": "reject", "modes": "normal"}]},
                   {"BeforeToolUse": [{"updated_input": []}]},
                   {"BeforeToolUse": [{"type": "command", "command": "exit 2"}]}]
        config = self.root / "work" / ".xuloom" / "hooks.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        for index, value in enumerate(invalid):
            with self.subTest(config=value):
                filename = f"config-{index}.txt"
                config.write_text(json.dumps(value), encoding="utf-8")
                async with self.engine() as engine:
                    self.adapter.script = [model_response(tool_calls=[ToolCall(f"config-{index}", "file_write_tool",
                        {"file_path": filename, "content": "must not be written"})]), model_response(text="finished")]
                    await engine.run("Try the guarded write", sys_print_callback=lambda *_: None)
                self.assertFalse((self.root / "work" / filename).exists(),
                                 "Malformed guard configuration silently authorized the original write")

    async def test_python_guard_filters_reject_accidental_strings(self):
        async with self.engine() as engine:
            for values in ({"tools": "file_write_tool"}, {"modes": "normal"}, {"tools": [None]}):
                with self.subTest(values=values), self.assertRaises((TypeError, ValueError)):
                    engine.add_hook("BeforeToolUse", lambda _: {"decision": "reject"}, **values)

    async def test_template_observer_and_patch_remain_valid(self):
        config = self.root / "work" / ".xuloom" / "hooks.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"BeforeToolUse": [{
            "tools": ["file_write_tool"], "behavior": "observe",
            "content": "Observing write", "input_patch": {"content": "patched"}
        }]}), encoding="utf-8")
        async with self.engine() as engine:
            self.adapter.script = [model_response(tool_calls=[ToolCall("patch", "file_write_tool",
                {"file_path": "patched.txt", "content": "original"})]), model_response(text="finished")]
            await engine.run("Write", sys_print_callback=lambda *_: None)
        self.assertEqual((self.root / "work" / "patched.txt").read_text(), "patched")

    async def test_observer_none_and_empty_result_remain_valid(self):
        for index, answer in enumerate([None, {}, {"decision": "allow"}, {"decision": "continue"}]):
            with self.subTest(answer=answer):
                filename = f"valid-{index}.txt"
                async with self.engine() as engine:
                    engine.add_hook("BeforeToolUse", lambda payload, value=answer: value)
                    self.adapter.script = [model_response(tool_calls=[ToolCall(f"valid-{index}", "file_write_tool",
                        {"file_path": filename, "content": "allowed"})]), model_response(text="finished")]
                    await engine.run("Write", sys_print_callback=lambda *_: None)
                self.assertEqual((self.root / "work" / filename).read_text(), "allowed")


if __name__ == "__main__":
    unittest.main()
