"""Command control must retain evidence even when output or receipt storage fails."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from xuloom.tools.command_tool import CommandInput, CommandTool
from xuloom.utils.command_sessions import CommandSessions, CommandStartError


class ReceiptAuditTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.manager = CommandSessions(self.root / "logs")
        self.addAsyncCleanup(self.manager.close)
        self.tool = CommandTool()
        self.tool.context = {"agent_id": "main", "command_sessions": self.manager, "session_cwd": directory.name}

    async def launch(self, program="print('proof')", **kwargs):
        return json.loads(await self.tool(argv=[sys.executable, "-u", "-c", program], **kwargs))

    async def test_truncated_log_cannot_confirm_workflow_completion(self):
        result = await self.launch()
        ident = result["id"]
        (self.manager.root / (ident + ".stdout")).write_bytes(b"pro")
        completion = Mock(enabled=True)
        self.tool.context["workflow_completion"] = completion
        page = json.loads(await self.tool(action="poll", command_id=ident))
        self.assertEqual(page["status"], "output_incomplete")
        self.assertFalse(page["output_complete"])
        self.assertEqual(page["output"]["text"], "pro")
        self.assertIn("stdout", page["output_error"])
        completion.observe.assert_not_called()

    async def test_missing_stderr_is_reported_on_restore_without_replaying(self):
        ident = (await self.launch("import sys; print('evidence', file=sys.stderr)"))["id"]
        (self.manager.root / (ident + ".stderr")).unlink()
        restored = CommandSessions(self.manager.root)
        restored.restore()
        row = await restored.poll(ident, "main")
        self.assertEqual(row["status"], "output_incomplete")
        self.assertFalse(row["output_complete"])
        self.assertIn("stderr", row["output_error"])
        self.assertEqual(row["exit_code"], 0)
        self.assertFalse(restored.has_active())

    async def test_closed_input_after_restore_is_a_rejected_write(self):
        ident = (await self.launch())["id"]
        restored = CommandSessions(self.manager.root)
        restored.restore()
        with self.assertRaisesRegex(ValueError, "stdin is closed"):
            await restored.write(ident, "main", "ignored")
        self.tool.context["command_sessions"] = restored
        receipt = json.loads(await self.tool(action="write", command_id=ident, stdin="ignored"))
        self.assertEqual(receipt["status"], "error")
        self.assertFalse(receipt["executed"])
        self.assertEqual(receipt["id"], ident)

    async def test_restore_does_not_detach_live_commands(self):
        ident = (await self.launch("import time; time.sleep(20)", wait_ms=0))["id"]
        original = self.manager.records[ident]
        try:
            self.manager.restore()
            self.assertIs(self.manager.records[ident], original)
            self.assertTrue(self.manager.has_active())
        finally:
            self.manager.records[ident] = original
            await self.manager.cancel(ident, "main")

    async def test_bad_cursor_after_launch_preserves_id_and_real_effect(self):
        result = await self.launch("from pathlib import Path; Path('once').open('a').write('x'); print('done')", offset=100)
        self.assertEqual(result["status"], "error")
        self.assertTrue(result["executed"])
        self.assertEqual(result["process_status"], "completed")
        self.assertEqual(self.tool.context["_command_task_receipt"], result["id"])
        page = json.loads(await self.tool(action="read", command_id=result["id"]))
        self.assertEqual(page["output"]["text"].strip(), "done")
        self.assertEqual((self.root / "once").read_text(), "x")

    async def test_initial_storage_error_retains_execution_identity(self):
        with patch("xuloom.core.storage.atomic_json", side_effect=OSError("cannot save")):
            receipt = await asyncio.wait_for(self.launch("import time; time.sleep(20)"), 5)
        self.assertTrue(receipt["executed"])
        self.assertEqual(receipt["status"], "error")
        self.assertEqual(receipt["process_status"], "storage_error")
        self.assertEqual(self.tool.context["_command_task_receipt"], receipt["id"])
        self.assertFalse(self.manager.has_active())

    async def test_denied_target_suggests_only_declared_control(self):
        error = CommandStartError("protected_process_target", "fixture-only")
        for visible in (True, False):
            self.tool.context["_wire_tools"] = Mock(tasks={"TaskStop"} if visible else set())
            with patch.object(self.manager, "start", AsyncMock(side_effect=error)):
                result = json.loads(await self.tool(command="echo blocked"))
            self.assertFalse(result["executed"])
            self.assertNotIn("command_tool", str(result))
            self.assertEqual("TaskStop" in result["hint"], visible)
            self.assertIn("command_id", result["hint"])

    async def test_process_guard_diagnostics_never_advertise_old_action(self):
        self.tool.context["_wire_tools"] = Mock(tasks={"TaskStop"})
        with patch("xuloom.utils.command_sessions.spawn_owned", AsyncMock(side_effect=AssertionError("must not launch"))):
            for command in ("taskkill /IM fixture-only.exe", "taskkill /PID $unknown"):
                result = json.loads(await self.tool(command=command))
                self.assertFalse(result["executed"])
                self.assertNotIn("command_tool", str(result))
                self.assertIn("TaskStop", result["hint"])

    def test_empty_command_cannot_replace_literal_argv(self):
        with self.assertRaises(ValueError):
            CommandInput(command="", argv=[sys.executable, "-V"])
