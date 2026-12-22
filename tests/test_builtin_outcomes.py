"""Built-in results keep explicit status even when display text lies."""
import asyncio
import json
import threading
import sys
from contextlib import nullcontext
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from xuloom.agents.agent_tool import AgentTool
from xuloom.protocols.mcp_bridge import MCP_AVAILABLE, MCPToolWrapper
from xuloom.tools.result import normalize_result
from xuloom.security.sandbox import SandboxManager
from xuloom.security.worker import execute as execute_confined
from xuloom.tools.command_tool import CommandTool
from xuloom.utils.command_sessions import CommandSessions
from xuloom.tools.file_read_tool import FileReadTool
from xuloom.tools.grep_tool import GrepTool
from xuloom.tools.plan_mode_tools import ExitPlanModeTool
from xuloom.tools.sandbox_tool import SandboxTool
from xuloom.tools.tool_sequence import execute_sequence


class BuiltinOutcomeTests(unittest.IsolatedAsyncioTestCase):
    async def test_confined_text_does_not_invent_error(self):
        text = "Error: a quoted search result"
        with patch.object(GrepTool, "execute", AsyncMock(return_value=text)):
            result = await execute_confined({"name": "grep_tool", "arguments": {"pattern": "quoted"}})
        self.assertEqual(result["result"], text)

    async def test_read_error_across_confined_boundary_and_routing(self):
        with tempfile.TemporaryDirectory() as root:
            path = str(Path(root) / "missing")
            message = await execute_confined({"name": "file_read_tool", "arguments": {"file_path": path}})
            result = json.loads(json.dumps(message))["result"]
            self.assertTrue(result["is_error"])
            self.assertEqual(result["metadata"]["code"], "file_not_found")
            tool = FileReadTool()
            tool.context = {"session_cwd": root, "sandbox_manager": SimpleNamespace(
                active_sandbox={"path": root, "branch": "sample"}, resolve_path=lambda p: p)}
            text = await tool(file_path=path)
            self.assertIsInstance(text, str)
            self.assertIn("Workspace routing", text)
            self.assertEqual(text.error_code, "file_not_found")

    async def test_disabled_sandbox_did_not_execute(self):
        tool = SandboxTool()
        tool.context = {}
        result = normalize_result(await tool.execute(action="create", branch_name="test"))
        self.assertEqual(result.execution_status, "not_executed")
        self.assertEqual(result.error_code, "dependency_unavailable")

    async def test_sandbox_create_failure_not_misreported(self):
        tool = SandboxTool()
        with tempfile.TemporaryDirectory() as root:
            manager = SandboxManager(cwd=root)
            tool.context = {"sandbox_manager": manager}
            with patch.object(manager, "_get_workspace_root", return_value=(root, False)), \
                    patch.object(manager, "_create_filesystem_sandbox", side_effect=OSError("storage failure")):
                result = await tool.execute(action="create", branch_name="example")
            self.assertTrue(result["is_error"])
            self.assertIn("storage failure", result["content"])
            outcome = normalize_result(result)
            self.assertEqual(outcome.execution_status, "uncertain")
            self.assertEqual(outcome.error_code, "uncertain_execution")

    async def test_command_json_keeps_execution_state(self):
        tool = CommandTool()
        tool.context = {"command_sessions": Mock(), "agent_id": "a"}
        result = await tool.execute()
        self.assertIsInstance(result, str)
        self.assertFalse(json.loads(result)["executed"])
        self.assertEqual(result.execution_status, "not_executed")
        self.assertFalse(result.execution_started)
        self.assertEqual(result.error_code, "invalid_command_input")

    async def test_timeout_and_dependency_errors_distinct(self):
        tool = GrepTool()
        tool.context = {}
        for exception, code in [(FileNotFoundError(), "dependency_unavailable"), (TimeoutError(), "timeout")]:
            with self.subTest(code=code), patch.object(asyncio, "create_subprocess_exec", side_effect=exception):
                response = await tool.execute(pattern="example")
                self.assertIsInstance(response, str)
                self.assertEqual(response.error_code, code)

    async def test_declined_approval_and_no_prompt_did_not_start(self):
        manager = SimpleNamespace(get_mode=lambda: "plan", get_plan=lambda: "draft", plan_file_path="plan")
        plan = ExitPlanModeTool()
        plan.context = {"plan_manager": manager, "plan_approval_callback": lambda _: "deny"}
        agent = AgentTool()
        agent.context = {}
        for result, code in ((await plan.execute(), "permission_denied"), (await agent.execute(), "invalid_arguments")):
            with self.subTest(code=code):
                self.assertIsInstance(result, str)
                self.assertFalse(result.execution_started)
                self.assertEqual(result.execution_status, "not_executed")
                self.assertEqual(result.error_code, code)

    async def test_incomplete_sequence_receipts_never_trigger_following_actions(self):
        for state in ({"execution_status": "uncertain"}, {"execution_status": "cancelled"},
                      {"execution_status": "success", "delivery_status": "failed"},
                      {"execution_status": "running", "delivery_status": "failed"},
                      {"execution_status": "not_executed"}, {"execution_status": "interrupted"}):
            with self.subTest(state=state):
                calls = []

                async def run(call, _, **kwargs):
                    calls.append(call["name"])
                    kwargs["result_callback"]({"ok": True})
                    return {"is_error": False, "content": "ok", **state}

                handler = SimpleNamespace(get_tool_definition=lambda: {})
                engine = SimpleNamespace(goal=None, abort_event=asyncio.Event(), tool_context={},
                    execution_sandbox=Mock(), _get_effective_tools=lambda: {"probe": handler},
                    _record_loop_transition=AsyncMock(), _execute_tool_wrapper=run)
                steps = [{"tool": "probe", "id": i, "arguments": {}} for i in ("a", "b")]
                with patch("xuloom.tools.tool_sequence.scope", return_value="same"):
                    result = await execute_sequence(engine, "batch", steps, turn=1,
                        event_callback=None, sys_print_callback=lambda _: None)
                self.assertEqual(calls, ["probe"])
                self.assertTrue(result["is_error"])
                if state["execution_status"] == "not_executed":
                    self.assertFalse(normalize_result(result).execution_started)
                self.assertEqual(engine._record_loop_transition.await_args.kwargs["call_status"], "error")
                self.assertEqual(json.loads(result["content"])["pending"], ["b"])
                self.assertEqual(result["metadata"]["successful_tool_calls"], 0)

    @unittest.skipUnless(MCP_AVAILABLE, "Optional MCP SDK unavailable")
    async def test_mcp_timeout_is_not_a_confirmed_failure(self):
        session = SimpleNamespace(call_tool=AsyncMock(side_effect=TimeoutError("secret-sentinel")))
        tool = MCPToolWrapper("test", session, SimpleNamespace(
            name="save", description="", inputSchema={"type": "object"}))
        outcome = normalize_result(await tool())
        self.assertEqual(outcome.execution_status, "uncertain")
        self.assertEqual(outcome.error_code, "timeout")
        self.assertNotIn("secret-sentinel", outcome.content)
        session.call_tool.assert_awaited_once()

    @unittest.skipUnless(MCP_AVAILABLE, "Optional MCP SDK unavailable")
    async def test_mcp_rendering_failure_keeps_remote_state(self):
        for failed in (False, True):
            result = SimpleNamespace(content=[], structuredContent=object(), isError=failed)
            session = SimpleNamespace(call_tool=AsyncMock(return_value=result))
            tool = MCPToolWrapper("test", session, SimpleNamespace(
                name="save", description="", inputSchema={"type": "object"}))
            outcome = normalize_result(await tool())
            self.assertEqual(outcome.execution_status, "failed" if failed else "success")
            self.assertEqual(outcome.delivery_status, "failed")
            session.call_tool.assert_awaited_once()

    async def test_pdf_reader_and_preview_use_one_worker_outside_engine_loop(self):
        from xuloom.features import document_preview
        threads = []
        tracker = Mock()
        tool = FileReadTool()
        tool.context = {"artifact_tracker": tracker, "sync_tool_jobs": {}}

        def read(*args, **kwargs):
            threads.append(threading.get_ident())
            return "PDF\npage 1"

        def preview(*args):
            threads.append(threading.get_ident())
            return nullcontext(SimpleNamespace(page_count=1))

        with tempfile.TemporaryDirectory() as root, patch.object(tool, "_pdf", read), \
                patch.object(document_preview, "open_pages", preview):
            path = Path(root) / "page.pdf"
            path.touch()
            await asyncio.gather(tool.execute(file_path=str(path)), tool.execute(file_path=str(path)))
            await asyncio.to_thread(document_preview.inspect, root, str(path), [], metadata=True)
            self.assertEqual(len(threads), 3)
            self.assertNotIn(threading.get_ident(), threads)
            self.assertEqual(len(set(threads)), 1)
            self.assertEqual(tracker.record_attachment.call_count, 2)
            self.assertFalse(tool.context["sync_tool_jobs"])

    async def test_partial_stdin_to_existing_command_is_uncertain(self):
        with tempfile.TemporaryDirectory() as root:
            for exc in (BrokenPipeError(), TimeoutError()):
                with self.subTest(exception=type(exc)):
                    manager = CommandSessions(root)
                    stream = SimpleNamespace(write=Mock(), drain=AsyncMock(side_effect=exc), close=Mock())
                    manager.records["cmd"] = dict(id="cmd", owner="agent", input_lock=asyncio.Lock(),
                        status="running", stdin_open=True, process=SimpleNamespace(stdin=stream))
                    tool = CommandTool()
                    tool.context = {"command_sessions": manager, "agent_id": "agent"}
                    response = await tool.execute(action="write", command_id="cmd", stdin="data")
                    self.assertEqual(response.execution_status, "uncertain")
                    self.assertEqual(response.error_code, "stdin_delivery_incomplete")
                    self.assertEqual(json.loads(response)["id"], "cmd")
                    self.assertEqual(tool.context["_command_task_receipt"], "cmd")
                    stream.write.assert_called_once()

    async def test_incomplete_output_is_independent_of_command_exit(self):
        for status, exit_code, expected in [("output_incomplete", 0, "success"), ("failed", 1, "failed")]:
            with self.subTest(status=status):
                manager = Mock()
                manager.poll = AsyncMock(return_value={"status": status, "exit_code": exit_code,
                                                       "output_complete": False})
                tool = CommandTool()
                tool.context = {"command_sessions": manager, "agent_id": "agent"}
                result = normalize_result(await tool.execute(action="poll", command_id="cmd"))
                self.assertEqual(result.execution_status, expected)
                self.assertEqual(result.delivery_status, "failed")

    async def test_cancelled_pdf_read_does_not_record_delivery(self):
        started = asyncio.Event()
        tracker = Mock()
        finished = threading.Event()
        loop = asyncio.get_running_loop()
        tool = FileReadTool()
        jobs = {}
        tool.context = {"artifact_tracker": tracker, "sync_tool_jobs": jobs}

        def scan(*args, stopped):
            loop.call_soon_threadsafe(started.set)
            if stopped.wait(3):
                finished.set()
            return "PDF\npage 1"

        with tempfile.TemporaryDirectory() as root, patch.object(tool, "_pdf", scan):
            path = Path(root) / "page.pdf"
            path.touch()
            pending = asyncio.create_task(tool.execute(file_path=str(path)))
            await asyncio.wait_for(started.wait(), 3)
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
            await asyncio.gather(*jobs)
            self.assertTrue(finished.is_set())
            tracker.record_attachment.assert_not_called()

    async def test_image_reads_share_a_dedicated_executor(self):
        tool = FileReadTool()
        tool.context = {"model_input_modalities": ["image"]}
        workers = []
        loop = asyncio.get_running_loop()
        submit = loop.run_in_executor

        def record(executor, *args):
            workers.append(executor)
            return submit(executor, *args)

        with tempfile.TemporaryDirectory() as root, patch.object(loop, "run_in_executor", record), \
                patch("xuloom.tools.file_read_tool._decode_image", return_value=((1, 1), 1, "AA==", "image/png", None)):
            path = Path(root) / "page.png"
            path.touch()
            results = await asyncio.gather(*(tool.execute(file_path=str(path)) for _ in range(3)))
            self.assertTrue(all(isinstance(item, list) for item in results))
            self.assertEqual(len(workers), 3)
            self.assertNotIn(None, workers)
            self.assertEqual(len(set(workers)), 1)

    async def test_confined_worker_does_not_import_asyncio(self):
        # Windows LPAC may deny Winsock initialization during the asyncio import.
        source = ("import sys;sys.modules['asyncio']=None;"
                  "from xuloom.security.worker import main;main()")
        with tempfile.TemporaryDirectory() as root:
            request = {"name": "file_read_tool", "arguments": {"file_path": str(Path(root) / "missing")}}
            child = await asyncio.create_subprocess_exec(
                sys.executable, "-c", source, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            stdout, stderr = await child.communicate(json.dumps(request).encode())
            self.assertEqual(child.returncode, 0, stderr)
            receipt = json.loads(stdout)
            self.assertTrue(receipt["ok"], receipt)
            self.assertEqual(receipt["result"]["metadata"]["code"], "file_not_found")
