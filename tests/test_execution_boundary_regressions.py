"""Replay observed command/empty-final failures without a remote model."""
import asyncio
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic import ValidationError
from test_model_adapters import AdapterFixture
from xuloom.models import ToolCall, model_response
from xuloom.tools.command_tool import CommandInput, CommandTool


class ExecutionBoundaryTests(AdapterFixture):
    async def test_multiline_serialized_argv_executes_once_in_engine(self):
        # Actual failed shape: an outer JSON argument contains an array string
        # whose quoted Python program has literal, not escaped, newlines.
        program = "\nfrom pathlib import Path\np=Path('once.txt')\np.write_text(p.read_text()+'x' if p.exists() else 'x')\n"
        serialized = json.dumps([sys.executable, "-c", program]).replace("\\n", "\n")
        self.adapter.script = [model_response(tool_calls=[ToolCall("write-once", "command_tool", {
            "argv": serialized, "wait_ms": 20000})]), model_response(text="Saved.")]
        async with self.engine() as engine:
            result = await engine.run("Write the local fixture once.", sys_print_callback=lambda _: None)
        self.assertTrue(result.ok)
        self.assertEqual((self.root / "work" / "once.txt").read_text(), "x")
        blocks = [b for m in self.adapter.requests[1].messages for b in m.get("content", [])
                  if isinstance(b, dict) and b.get("type") == "tool_result"]
        self.assertFalse(blocks[0].get("is_error"), blocks[0])

    async def test_empty_final_after_tool_is_failure_and_resume_does_not_replay(self):
        self.adapter.script = [model_response(tool_calls=[ToolCall("saved", "file_write_tool", {
            "file_path": "kept.txt", "content": "keep"})]), model_response(text=" \n\t"), model_response(text="Continued from saved work.")]
        async with self.engine() as engine:
            first = await engine.run("Complete the original task.", sys_print_callback=lambda _: None)
            self.assertFalse(first.ok)
            self.assertEqual(first.reason, "empty_response")
            self.assertNotEqual(first.status, "completed")
            self.assertTrue(first.persisted)
            session = engine.session_id
        async with self.engine() as restored:
            self.assertTrue(restored.load_session(session))
            with patch.object(restored, "_execute_tool_wrapper", wraps=restored._execute_tool_wrapper) as execute:
                second = await restored.run("Continue using existing results.", sys_print_callback=lambda _: None)
                execute.assert_not_called()
            self.assertTrue(second.ok)
        self.assertEqual((self.root / "work" / "kept.txt").read_text(), "keep")
        self.assertEqual(len(self.adapter.requests), 3)
        history = str(self.adapter.requests[2].messages)
        self.assertIn("Complete the original task.", history)
        self.assertIn("saved", history)

    async def test_empty_first_response_is_not_success_or_an_automatic_paid_retry(self):
        self.adapter.script = [model_response()]
        async with self.engine() as engine:
            result = await engine.run("Hello.", sys_print_callback=lambda _: None)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "empty_response")
        self.assertEqual(len(self.adapter.requests), 1)

    async def test_misspelled_tool_suggests_available_name_without_dispatch(self):
        self.adapter.script = [model_response(tool_calls=[ToolCall("typo", "file_read_world", {
            "file_path": "kept.txt"})]), model_response(text="The incorrect tool did not run.")]
        async with self.engine() as engine:
            result = await engine.run("Inspect existing work.", sys_print_callback=lambda _: None)
        self.assertTrue(result.ok)
        blocks = [b for m in self.adapter.requests[1].messages for b in m.get("content", [])
                  if isinstance(b, dict) and b.get("type") == "tool_result"]
        self.assertTrue(blocks[0]["is_error"])
        self.assertIn("file_read_tool", blocks[0]["content"])
        self.assertFalse((self.root / "work" / "kept.txt").exists())

    async def test_default_wait_finishes_a_short_command_without_model_polling(self):
        self.adapter.script = [model_response(tool_calls=[ToolCall("short", "command_tool", {
            "argv": [sys.executable, "-c", "import time;time.sleep(1.3);print('finished')"]})]), model_response(text="Finished.")]
        async with self.engine() as engine:
            result = await engine.run("Run one short local process.", sys_print_callback=lambda _: None)
        self.assertTrue(result.ok)
        blocks = [b for m in self.adapter.requests[1].messages for b in m.get("content", [])
                  if isinstance(b, dict) and b.get("type") == "tool_result"]
        receipt = json.loads(blocks[0]["content"])
        self.assertEqual(receipt["status"], "completed")
        self.assertIn("finished", receipt["output"]["text"])
        self.assertEqual(len(self.adapter.requests), 2)

    async def test_waiting_command_can_still_be_cancelled(self):
        started = asyncio.Event()
        manager = SimpleNamespace(start=AsyncMock(return_value="cmd-local"), poll=AsyncMock())

        async def pending(*args):
            started.set()
            await asyncio.Event().wait()

        manager.poll.side_effect = pending
        tool = CommandTool()
        tool.context = {"command_sessions": manager, "agent_id": "local", "session_cwd": str(self.root / "work")}
        task = asyncio.create_task(tool(argv=[sys.executable, "-c", "print(1)"]))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_shell_pipeline_and_redirection_use_command_through_engine(self):
        shell = "echo PIPE_OK | findstr PIPE_OK > shell.txt" if os.name == "nt" else "printf 'PIPE_OK\\n' | grep PIPE_OK > shell.txt"
        self.adapter.script = [model_response(tool_calls=[ToolCall("shell", "command_tool", {
            "command": shell, "wait_ms": 20000})]), model_response(text="Pipeline complete.")]
        async with self.engine() as engine:
            result = await engine.run("Run the local shell pipeline.", sys_print_callback=lambda _: None)
        self.assertTrue(result.ok)
        self.assertIn("PIPE_OK", (self.root / "work" / "shell.txt").read_text())

    async def test_literal_argv_never_becomes_shell_and_failure_explains_operators(self):
        self.adapter.script = [model_response(tool_calls=[ToolCall("literal", "command_tool", {
            "argv": [sys.executable, "-c", "import sys;print(repr(sys.argv[1:]));sys.exit(2)", "|", "2>&1", "*.csv"],
            "wait_ms": 20000})]), model_response(text="Use the shell field for shell syntax.")]
        async with self.engine() as engine:
            result = await engine.run("Inspect the local literal-argument fixture.", sys_print_callback=lambda _: None)
        self.assertTrue(result.ok)
        blocks = [b for m in self.adapter.requests[1].messages for b in m.get("content", [])
                  if isinstance(b, dict) and b.get("type") == "tool_result"]
        self.assertTrue(blocks[0]["is_error"])
        self.assertIn("shell_syntax_hint", blocks[0]["content"])
        self.assertIn("*.csv", blocks[0]["content"])

    async def test_array_compatibility_does_not_accept_shell_strings_or_mixed_types(self):
        for value in ("echo x | other", '["python", 1]', "['python', '-c', 'print(1)']"):
            with self.assertRaises(ValidationError):
                CommandInput(argv=value)

    async def test_large_failed_receipt_keeps_shell_hint_visible(self):
        self.adapter.script = [model_response(tool_calls=[ToolCall("large", "command_tool", {
            "argv": [sys.executable, "-c", "import sys;print('x'*6000);sys.exit(2)", "|", "*.csv"],
            "max_bytes": 10000, "wait_ms": 20000})]), model_response(text="Inspect before retrying.")]
        async with self.engine() as engine:
            await engine.run("Run the local large-receipt fixture.", sys_print_callback=lambda _: None)
        blocks = [b for m in self.adapter.requests[1].messages for b in m.get("content", [])
                  if isinstance(b, dict) and b.get("type") == "tool_result"]
        self.assertTrue(blocks[0]["is_error"])
        self.assertIn("content_spilled: True", blocks[0]["content"])
        self.assertIn("shell_syntax_hint", blocks[0]["content"])
