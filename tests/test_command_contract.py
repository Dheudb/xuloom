"""The model shell is a projection of the existing owned command executor."""

import copy
import json
import os
import shutil
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_model_adapters import AdapterFixture
from xuloom.core.command_contract import TASK_NAMES, definitions, normalize, project, shell_name, task_names
from xuloom.core.tool_catalog import compact_definition
from xuloom.models import ToolCall, model_response
from xuloom.tools.command_tool import CommandTool
from xuloom.utils.command_sessions import CommandSessions
from xuloom.utils.shell import shell_argv, shell_guidance


class CommandContractTests(AdapterFixture):
    def test_explicit_interpreter_controls_transport_and_guidance(self):
        path = os.path.abspath("bin/bash")
        with patch.dict(os.environ, XULOOM_SHELL=path):
            self.assertEqual(shell_argv("echo hello"), [path, "-c", "echo hello"])
            self.assertIn("Bash", shell_guidance())
            self.assertEqual(shell_name(), "Bash")
        path = os.path.abspath("bin/pwsh.exe")
        with patch.dict(os.environ, XULOOM_SHELL=path):
            self.assertEqual(shell_argv("Write-Output 1")[0], path)
            self.assertIn("-EncodedCommand", shell_argv("Write-Output 1"))
            self.assertIn("PowerShell", shell_guidance())
            self.assertEqual(shell_name(), "PowerShell")

    def test_os_isolation_uses_the_fixed_sandbox_interpreter(self):
        engine = SimpleNamespace(execution_sandbox=SimpleNamespace(enabled=True))
        with patch.dict(os.environ, XULOOM_SHELL=os.path.abspath("pwsh.exe")):
            self.assertEqual(shell_name(engine), "Cmd" if os.name == "nt" else "Sh")
            self.assertIn("cmd.exe" if os.name == "nt" else "/bin/sh", shell_guidance(isolated=True))

    async def test_restricted_role_without_discovery_can_still_use_argv(self):
        async with self.engine(disabled_tools={"tool_search_tool"}) as engine:
            self.assertNotIn("tool_search_tool", engine._get_effective_tools())
            advanced = definitions(engine, compact_definition(CommandTool.get_tool_definition()))[0]
            self.assertIn("argv", advanced["input_schema"]["properties"])

    async def test_three_fields_until_advanced_activation(self):
        async with self.engine() as engine:
            source = compact_definition(CommandTool.get_tool_definition())
            original = copy.deepcopy(source)
            (compact,) = definitions(engine, source)
            self.assertEqual(compact["name"], shell_name(engine))
            self.assertEqual(set(compact["input_schema"]["properties"]), {"command", "timeout", "run_in_background"})
            self.assertIn("milliseconds", compact["input_schema"]["properties"]["timeout"]["description"])
            engine.activate_tools(["command_tool"])
            advanced, *tasks = definitions(engine, source)
            self.assertTrue({"argv", "stdin", "cwd", "wait_ms", "keep_stdin_open"} <= set(advanced["input_schema"]["properties"]))
            self.assertEqual(tuple(t["name"] for t in tasks), TASK_NAMES)
            self.assertEqual(source, original)

    def test_projection_never_mutates_or_reinterprets_legacy_arguments(self):
        original = {"action": "start", "command": "print", "timeout_ms": 901, "wait_ms": 0}
        snapshot = copy.deepcopy(original)
        name, args = project(original)
        self.assertEqual(name, shell_name())
        self.assertEqual(args, {"command": "print", "timeout": 901, "run_in_background": True})
        self.assertEqual(original, snapshot)
        self.assertEqual(normalize(name, args), {k: v for k, v in original.items() if k != "action"})
        self.assertEqual(normalize("command_tool", original), snapshot)
        self.assertEqual(
            project({"action": "read", "command_id": "cmd-123", "offset": 11}), ("TaskOutput", {"command_id": "cmd-123", "offset": 11, "wait_ms": 0})
        )
        self.assertEqual(project({"action": "cancel", "command_id": "cmd-123"}), ("TaskStop", {"command_id": "cmd-123"}))
        self.assertEqual(project({"action": "list"}), ("TaskList", {}))

    def test_rejects_ambiguous_fields_and_action_injection(self):
        for name, args in [
            (shell_name(), {"timeout_ms": 1, "timeout": 5}),
            (shell_name(), {"run_in_background": "false"}),
            (shell_name(), {"run_in_background": True, "wait_ms": 10}),
            (shell_name(), {"action": "write", "stdin": "text"}),
            (shell_name(), {"command_id": "cmd-1", "command": "echo hi"}),
            (shell_name(), {"action": "capabilities", "command": "echo hi"}),
            (shell_name(), {"command": "echo hi", "timeout": None}),
            ("TaskInput", {"action": "start", "command": "whoami"}),
            ("TaskOutput", {"action": "write", "stdin": "text"}),
            ("TaskOutput", {"command_id": "cmd-1", "timeout": 24}),
            ("TaskList", {"command_id": "cmd-1"}),
            ("TaskStop", {"command_id": "cmd-1", "command": "echo hi"}),
            ("Unknown", {"command": "echo hi"}),
        ]:
            with self.subTest(name=name, args=args), self.assertRaises(ValueError):
                normalize(name, args)

    async def test_interactive_command_views_are_scoped_and_reuse_receipts(self):
        async with self.engine() as engine:
            handler = engine.available_tools["command_tool"]
            self.assertFalse(task_names(engine))
            argv = [sys.executable, "-u", "-c", "import sys; print(sys.stdin.read())"]
            receipt = json.loads(await handler(**normalize(shell_name(), {"argv": argv, "run_in_background": True, "keep_stdin_open": True, "timeout": 10000})))
            identity = receipt["id"]
            self.assertEqual(task_names(engine), TASK_NAMES)
            with patch.dict(engine.tool_context, agent_id="someone-else"):
                self.assertFalse(task_names(engine))
                other = json.loads(await handler(**normalize("TaskStop", {"command_id": identity})))
                self.assertFalse(other["executed"])
            rows = json.loads(await handler(**normalize("TaskList", {})))["commands"]
            self.assertEqual([row["id"] for row in rows], [identity])
            await handler(**normalize("TaskInput", {"command_id": identity, "stdin": "中文", "eof": True}))
            page = json.loads(await handler(**normalize("TaskOutput", {"command_id": identity, "offset": 3})))
            self.assertEqual(page["output"]["text"].strip(), "文")
            self.assertEqual(page["status"], "completed")
            self.assertEqual(len(engine.tool_context["command_sessions"].records), 1)

    async def test_restored_logs_are_available_only_to_the_owner(self):
        async with self.engine() as engine:
            manager = engine.tool_context["command_sessions"]
            handler = engine.available_tools["command_tool"]
            receipt = json.loads(await handler(argv=[sys.executable, "-c", "print('one')"]))
            self.assertFalse(task_names(engine))
            restored = CommandSessions(manager.root)
            restored.restore()
            with patch.dict(engine.tool_context, command_sessions=restored):
                self.assertEqual(task_names(engine), TASK_NAMES)
                page = json.loads(await handler(action="read", command_id=receipt["id"]))
                self.assertEqual(page["output"]["text"].strip(), "one")
                self.assertNotIn("process", restored.records[receipt["id"]])
                with patch.dict(engine.tool_context, agent_id="someone-else"):
                    self.assertFalse(task_names(engine))

    async def test_background_activates_task_views_without_restarting(self):
        async with self.engine() as engine:
            manager = engine.tool_context["command_sessions"]

            async def poll(request):
                (identity,) = manager.records
                return model_response(tool_calls=[ToolCall("out", "TaskOutput", {"command_id": identity})])

            self.adapter.script = [
                model_response(tool_calls=[ToolCall("run", shell_name(engine), {"command": "echo one", "run_in_background": True, "timeout": 10000})]),
                poll,
                model_response(text="Done."),
            ]
            result = await engine.run("Run a local background command and inspect its result.", sys_print_callback=lambda _: None)
            self.assertTrue(result.ok, result)
            self.assertEqual(len(manager.records), 1)
            self.assertFalse(set(TASK_NAMES) & {d["name"] for d in self.adapter.requests[0].tools})
            self.assertTrue(set(TASK_NAMES) <= {d["name"] for d in self.adapter.requests[1].tools})
            blocks = [b for m in self.adapter.requests[2].messages for b in m["content"] if isinstance(b, dict)]
            self.assertEqual([b["name"] for b in blocks if b["type"] == "tool_use"], [shell_name(engine), "TaskOutput"])
            self.assertEqual([b["tool_use_id"] for b in blocks if b["type"] == "tool_result"], ["run", "out"])
            self.assertFalse(any(b.get("is_error") for b in blocks))

    @unittest.skipUnless(shutil.which("pwsh"), "requires pwsh")
    async def test_powershell_multiline_reaches_the_selected_interpreter(self):
        with patch.dict(os.environ, XULOOM_SHELL=shutil.which("pwsh")):
            async with self.engine() as engine:
                handler = engine.available_tools["command_tool"]
                self.adapter.script = [
                    model_response(tool_calls=[ToolCall("discover", "ToolSearch", {"query": "PowerShell", "activate": ["PowerShell"]})]),
                    model_response(tool_calls=[ToolCall("run", "PowerShell", {"command": "$a = 42\nWrite-Output $a", "timeout": 20000})]),
                    model_response(text="Done."),
                ]
                result = await engine.run("Print a local marker.", sys_print_callback=lambda _: None)
                self.assertTrue(result.ok, result)
                for index, request in enumerate(self.adapter.requests[:2]):
                    shell = next(t for t in request.tools if t["name"] == "PowerShell")
                    self.assertEqual("argv" in shell["input_schema"]["properties"], index == 1)
                    self.assertIn("pwsh", request.system_prompt)
                manager = engine.tool_context["command_sessions"]
                (identity,) = manager.records
                self.assertEqual(manager.records[identity]["status"], "completed")
                self.assertEqual(manager.read(identity, engine.agent_id)["text"].strip(), "42")
                self.assertIn("pwsh", json.loads(await handler(action="capabilities"))["shell"])

    async def test_adapter_sees_shell_and_native_approval_still_denies_it(self):
        self.adapter.script = [
            model_response(tool_calls=[ToolCall("blocked", shell_name(), {"command": "echo harmless", "run_in_background": True, "timeout": 2000})]),
            model_response(text="Blocked."),
        ]
        async with self.engine() as engine:
            engine.permission_manager.always_deny_tools.add("command_tool")
            await engine.run("Inspect the requested command.", sys_print_callback=lambda _: None)
            self.assertFalse(engine.tool_context["command_sessions"].records)
            blocks = [b for m in self.adapter.requests[1].messages for b in m["content"] if isinstance(b, dict)]
            self.assertTrue(next(b for b in blocks if b.get("tool_use_id") == "blocked")["is_error"])
            self.assertEqual(next(b for b in blocks if b.get("id") == "blocked")["name"], shell_name())
