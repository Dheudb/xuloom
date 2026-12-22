"""Command feedback regressions using owned local processes, never model services."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from pydantic import ValidationError
from xuloom.tools.command_tool import CommandInput, CommandTool
from xuloom.utils.command_sessions import CommandSessions


class CommandDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="xuloom-command-")
        self.manager = CommandSessions(Path(self.temp.name) / "logs")
        self.tool = CommandTool()
        self.tool.context = {"command_sessions": self.manager, "agent_id": "diagnostic", "session_cwd": self.temp.name}

    async def asyncTearDown(self):
        await self.manager.close()
        self.temp.cleanup()

    async def run_python(self, code, **kwargs):
        return json.loads(await self.tool.execute(argv=[sys.executable, "-u", "-c", code], wait_ms=20000, **kwargs))

    async def test_failed_command_returns_stderr_without_an_extra_call(self):
        row = await self.run_python("import sys; print('root cause',file=sys.stderr);sys.exit(7)")
        self.assertEqual(row["exit_code"], 7)
        self.assertEqual(row["output"]["text"], "")
        self.assertIn("root cause", row["stderr"]["text"])
        self.assertGreater(row["streams"]["stderr"]["total_bytes"], 0)

    async def test_error_preview_keeps_the_end_and_preserves_full_pagination(self):
        row = await self.run_python("import sys;sys.stderr.write('前置日志'*3000+'\\nFINAL_ERROR');sys.exit(2)", max_bytes=128)
        self.assertIn("FINAL_ERROR", row["stderr"]["text"])
        self.assertGreater(row["stderr"]["offset"], 0)
        self.assertLessEqual(len(row["stderr"]["text"].encode()), 132)
        self.assertTrue(row["stderr"]["eof"])
        first = self.manager.read(row["id"], "diagnostic", "stderr", 0, 128)
        self.assertEqual(first["offset"], 0)
        self.assertIn("前置日志", first["text"])

    async def test_stdout_json_is_not_mixed_with_diagnostics(self):
        row = await self.run_python("import sys,json;print(json.dumps({'ok':True}));print('warning',file=sys.stderr)")
        self.assertEqual(json.loads(row["output"]["text"]), {"ok": True})
        self.assertIn("warning", row["stderr"]["text"])
        explicit = json.loads(await self.tool.execute(action="read", command_id=row["id"], stream="stderr"))
        self.assertIn("warning", explicit["output"]["text"])

    async def test_program_not_found_is_not_an_uncertain_execution(self):
        row = json.loads(await self.tool.execute(argv=[str(Path(self.temp.name)/"missing-xuloom-command")]))
        self.assertEqual(row["status"], "error")
        self.assertEqual(row["error"]["code"], "executable_not_found")
        self.assertFalse(row["executed"])
        self.assertEqual(self.manager.records, {})

    async def test_missing_cwd_is_reported_before_any_process_starts(self):
        row = json.loads(await self.tool.execute(argv=[sys.executable, "-c", "print(1)"], cwd=str(Path(self.temp.name)/"missing")))
        self.assertEqual(row["error"]["code"], "working_directory_unavailable")
        self.assertFalse(row["executed"])
        self.assertEqual(self.manager.records, {})

    async def test_literal_arguments_remain_literal_on_every_platform(self):
        values = ["a b", "中文", "|", ">", "2>&1", "$HOME", "`echo hidden`", 'a"b']
        row = json.loads(await self.tool.execute(argv=[sys.executable, "-c", "import sys,json;print(json.dumps(sys.argv[1:]))", *values], wait_ms=20000))
        self.assertEqual(json.loads(row["output"]["text"]), values)

    async def test_capabilities_expose_actual_platform_and_python(self):
        capabilities = json.loads(await self.tool.execute(action="capabilities"))
        self.assertEqual(capabilities["platform"], sys.platform)
        self.assertEqual(capabilities["python_executable"], sys.executable)
        self.assertEqual(capabilities["shell"], os.environ.get("COMSPEC", "cmd.exe") if os.name == "nt" else "/bin/sh")

    async def test_stderr_survives_restore_and_remains_owner_scoped(self):
        row = await self.run_python("import sys;print('saved diagnostic',file=sys.stderr);sys.exit(2)")
        restored = CommandSessions(self.manager.root)
        restored.restore()
        result = restored.feedback(row["id"], "diagnostic", restored.snapshot(restored.records[row["id"]]))
        self.assertIn("saved diagnostic", result["stderr"]["text"])
        with self.assertRaises(ValueError):
            restored.feedback(row["id"], "another-owner", {})

    async def test_unknown_command_id_returns_nonexecuted_error(self):
        row = json.loads(await self.tool.execute(action="poll", command_id="cmd-missing"))
        self.assertFalse(row["executed"])
        self.assertEqual(row["error"]["code"], "command_not_owned")

    async def test_partial_stdin_failure_keeps_the_started_command_receipt(self):
        original = self.manager.write

        async def reject_input(identity, owner, text="", eof=False):
            await original(identity, owner, "", eof=True)
            raise ValueError("fixture: child did not accept stdin")

        with patch.object(self.manager, "write", side_effect=reject_input):
            row = await self.run_python("import sys; print('REJECTED_INPUT',file=sys.stderr)", stdin="data")
        self.assertTrue(row["executed"])
        self.assertEqual(row["error"]["code"], "stdin_delivery_incomplete")
        self.assertIn(row["id"], self.manager.records)
        self.assertEqual(len(self.manager.records), 1)

    async def test_utf16_stderr_is_readable_and_paginates(self):
        row = await self.run_python("import sys;sys.stderr.buffer.write(('中文诊断'*100+'FINAL').encode('utf-16'));sys.exit(2)", max_bytes=127)
        self.assertIn("FINAL", row["stderr"]["text"])
        self.assertTrue(row["stderr"]["eof"])
        parts, offset = [], 0
        while True:
            page = self.manager.read(row["id"], "diagnostic", "stderr", offset, 127)
            parts.append(page["text"])
            offset = page["next_offset"]
            if page["eof"]:
                break
        self.assertEqual("".join(parts), "中文诊断"*100+"FINAL")


class CommandInputDiagnosticsTests(unittest.TestCase):
    def test_serialized_json_argv_is_normalized_without_shell_guessing(self):
        argv = ["python", "-c", "print('x y')"]
        self.assertEqual(CommandInput.model_validate({"argv": json.dumps(argv) }).argv, argv)
        for invalid in ["python -c print(1)", '{"command":"python"}', '["python", 1]']:
            with self.assertRaises(ValidationError):
                CommandInput.model_validate({"argv": invalid})

    def test_invalid_operations_are_rejected_before_dispatch(self):
        for value in [{"argv":["python"],"command":"python"},
                      {"action":"poll"},
                      {"action":"write","file_path":"x.py","content":"print(1)"}]:
            with self.assertRaises(ValidationError):
                CommandInput.model_validate(value)

    def test_shell_guidance_has_windows_and_shared_linux_macos_branches(self):
        from xuloom.utils.shell import shell_guidance
        for name, expected in [("nt", "cmd.exe"), ("posix", "/bin/sh")]:
            with self.subTest(name=name), patch("xuloom.utils.shell.os", SimpleNamespace(name=name)):
                self.assertIn(expected, shell_guidance())


from tests.test_model_adapters import AdapterFixture
from xuloom.models import ToolCall, model_response


class CommandEngineFeedbackTests(AdapterFixture):
    async def test_spilled_command_keeps_failure_and_diagnostic_inline(self):
        self.adapter.script = [model_response(tool_calls=[ToolCall("long-failure", "command_tool", {
            "argv":[sys.executable,"-c","import sys;print('O'*3500);sys.stderr.write('trace '*650+'FINAL_DIAGNOSTIC');sys.exit(2)"],
            "wait_ms":20000})]),model_response(text="The error is visible.")]
        async with self.engine() as engine:
            _ = [e async for e in engine.submit_message("Run the local diagnostic fixture",sys_print_callback=lambda _:None)]
        results = [b for m in self.adapter.requests[1].messages for b in m.get("content",[])
                   if isinstance(b,dict) and b.get("type")=="tool_result"]
        self.assertTrue(results[0]["is_error"])
        text = results[0]["content"]
        self.assertTrue(text.startswith("Status: error"),text[:200])
        self.assertIn("content_spilled: True",text)
        self.assertIn("FINAL_DIAGNOSTIC",text)
        self.assertLess(len(text),3000)
        archives = list((self.root/"data").rglob("tool-result-*.txt"))
        self.assertEqual(len(archives),1)
        complete = json.loads(archives[0].read_text(encoding="utf8"))
        self.assertEqual(complete["exit_code"],2)
        self.assertIn("O"*3500,complete["output"]["text"])
        self.assertIn("FINAL_DIAGNOSTIC",complete["stderr"]["text"])

    async def test_launch_error_reaches_model_as_failure(self):
        self.adapter.script = [model_response(tool_calls=[ToolCall("not-started", "command_tool", {
            "argv":[str(self.root/"missing-command")],"wait_ms":20000})]),model_response(text="Nothing started.")]
        async with self.engine() as engine:
            _ = [e async for e in engine.submit_message("Run the unavailable local fixture",sys_print_callback=lambda _:None)]
        results = [b for m in self.adapter.requests[1].messages for b in m.get("content",[])
                   if isinstance(b,dict) and b.get("type")=="tool_result"]
        self.assertTrue(results[0]["is_error"])
        self.assertIn("executable_not_found",results[0]["content"])

    async def test_explicit_unlimited_turns_preserves_real_completion(self):
        self.adapter.script = [model_response(tool_calls=[ToolCall("inspect", "command_tool", {"action":"capabilities"})]),
                               model_response(text="completed")]
        with patch.dict(os.environ, {"XULOOM_MAX_TURNS":"unlimited"}):
            async with self.engine() as engine:
                self.assertIsNone(engine._build_loop_state()["max_turns"])
                events = [e async for e in engine.submit_message("Inspect the local runtime",sys_print_callback=lambda _:None)]
                self.assertTrue(events[-1]["result"]["ok"])
                self.assertEqual(len(self.adapter.requests),2)
                with patch.dict(os.environ, {"XULOOM_MAX_TURNS":"3"}):
                    self.assertEqual(engine._build_loop_state()["max_turns"],3)
                with patch.dict(os.environ, {"XULOOM_MAX_TURNS":""}):
                    self.assertEqual(engine._build_loop_state()["max_turns"],1000)

    async def test_engine_receives_the_error_without_another_tool_call(self):
        self.adapter.script = [model_response(tool_calls=[ToolCall("failed-command", "command_tool", {
            "argv": [sys.executable,"-c","import sys;print('ORIGINAL_ERROR',file=sys.stderr);sys.exit(2)"], "wait_ms":20000})]),
            model_response(text="The command failed; its previous results remain.")]
        async with self.engine() as engine:
            events = [e async for e in engine.submit_message("Execute the diagnostic fixture",sys_print_callback=lambda _: None)]
            self.assertTrue(events[-1]["result"]["ok"])
        results = [b for m in self.adapter.requests[1].messages for b in m.get("content",[])
                   if isinstance(b,dict) and b.get("type")=="tool_result"]
        self.assertTrue(results[0]["is_error"])
        self.assertIn("ORIGINAL_ERROR", results[0]["content"])
        self.assertEqual(len(self.adapter.requests), 2)


if __name__ == "__main__":
    unittest.main()
