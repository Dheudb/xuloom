"""Disposable stdio language servers, with no external service or project files."""
import asyncio
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from xuloom.protocols.lsp_client import LSPBridge
from xuloom.protocols.lsp_manager import LSPManager
from xuloom.tools.lsp_tool import LspTool

_SERVER = r'''
import json, sys
source, sink = sys.stdin.buffer, sys.stdout.buffer
def receive():
    line = source.readline()
    if not line: sys.exit()
    count = int(line.split(b":")[1])
    while source.readline() not in (b"\r\n", b""): pass
    return json.loads(source.read(count))

def send(obj, header=b"Content-Length: "):
    body = json.dumps({"jsonrpc": "2.0", **obj}, ensure_ascii=False).encode()
    sink.write(header + str(len(body)).encode() + b"\r\n\r\n" + body)
    sink.flush()

opened = {}
changes = 0
while True:
    req = receive()
    method = req.get("method")
    params = req.get("params", {})
    if method == "exit": sys.exit()
    if method == "initialize":
        root = params["rootUri"]
        if "fail" in sys.argv:
            send({"id": req["id"], "error": {"code": -32000, "message": "failed"}})
            continue
        result = {"capabilities": {}}
    elif method == "textDocument/didOpen":
        opened = params["textDocument"]
        continue
    elif method == "textDocument/didChange":
        changes += 1
        opened.update(params["textDocument"])
        opened["text"] = params["contentChanges"][0]["text"]
        continue
    elif method == "hang": continue
    elif method == "drop": sys.exit()
    elif method == "flood":
        sink.write(b"Content-Length: -1\r\n\r\n" + b"x" * 1000000)
        sink.flush()
        continue
    elif method == "bad":
        sink.write(b"Content-Length: -1\r\n\r\n")
        sink.flush()
        continue
    elif method == "nested":
        send({"id": req["id"], "method": "workspace/configuration", "params": {"items": [{}]}})
        reply = receive()
        result = reply["result"]
    elif method == "large":
        sys.stderr.buffer.write(b"x"*400000)
        sys.stderr.flush()
        send({"id": req["id"], "result": "\u6587"*50000}, b"content-length:")
        continue
    elif method == "diagnostic":
        send({"method":"textDocument/publishDiagnostics", "params":{"uri":"file:///a", "diagnostics":[]}})
        result = "ok"
    elif method == "echo": result = params
    elif method == "shutdown": result = None
    elif method and method.startswith("textDocument/"):
        result = {"method": method, "document": opened, "root": root, "changes": changes}
    else: continue
    send({"id": req["id"], "result": result})
'''


class LanguageServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.args = ["-I", "-B", "-u", "-c", _SERVER]

    async def open(self, *extra):
        bridge = LSPBridge(sys.executable, self.args + list(extra))
        self.addAsyncCleanup(self.cleanup_bridge, bridge)
        self.assertTrue(await asyncio.wait_for(bridge.start(), 4))
        return bridge

    async def cleanup_bridge(self, bridge):
        process = bridge.process
        await bridge.stop()
        if process is not None and process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()

    async def test_offline_serialization_and_send_failures_remove_waiters(self):
        bridge = LSPBridge(sys.executable, self.args)
        with self.assertRaises(RuntimeError):
            await bridge.send_request("echo", {})
        self.assertFalse(bridge.pending_requests)
        bridge = await self.open()
        with self.assertRaises(TypeError):
            await bridge.send_request("echo", {"invalid": object()})
        self.assertFalse(bridge.pending_requests)
        with patch.object(bridge.process.stdin, "drain", new=AsyncMock(side_effect=BrokenPipeError)):
            with self.assertRaises(OSError):
                await bridge.send_request("hang", {})
        self.assertFalse(bridge.pending_requests)

    async def test_timeout_cancellation_and_next_request_are_independent(self):
        bridge = await self.open()
        with self.assertRaises(asyncio.TimeoutError):
            await bridge.send_request("hang", {}, timeout=.03)
        self.assertFalse(bridge.pending_requests)
        pending = asyncio.create_task(bridge.send_request("hang", {}))
        await asyncio.sleep(.02)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertFalse(bridge.pending_requests)
        self.assertEqual(await bridge.send_request("echo", {"n": 2}), {"n": 2})

    async def test_eof_and_invalid_framing_release_all_pending_requests(self):
        for action in ("drop", "bad"):
            with self.subTest(action=action):
                bridge = await self.open()
                results = await asyncio.wait_for(asyncio.gather(
                    bridge.send_request("hang", {}), bridge.send_request(action, {}), return_exceptions=True), 2)
                self.assertTrue(all(isinstance(error, ConnectionError) for error in results))
                self.assertFalse(bridge.pending_requests)

    async def test_server_request_cannot_satisfy_outgoing_request_with_same_id(self):
        bridge = await self.open()
        self.assertEqual(await bridge.send_request("nested", {}, timeout=2), [None])

    async def test_malformed_frame_followed_by_excess_output_cannot_block_reaping(self):
        bridge = await self.open()
        process = bridge.process
        with self.assertRaises(ConnectionError):
            await bridge.send_request("flood", {}, timeout=2)
        await asyncio.wait_for(bridge.stop(), 5)
        self.assertIsNotNone(process.returncode)
        self.assertTrue(process.stdout.at_eof())
        self.assertFalse(bridge.pending_requests)

    async def test_large_unicode_frame_after_stderr_burst(self):
        bridge = await self.open()
        self.assertEqual(len(await bridge.send_request("large", {}, timeout=3)), 50000)

    async def test_notification_callback_cannot_block_an_unrelated_result(self):
        bridge = await self.open()
        bridge.set_diagnostic_callback(Mock(side_effect=ValueError("bad diagnostic")))
        self.assertEqual(await bridge.send_request("diagnostic", {}, timeout=1), "ok")

    async def test_failed_start_does_not_write_rpc_stdout_or_leave_a_child(self):
        bridge = LSPBridge(sys.executable, self.args + ["fail"])
        self.addAsyncCleanup(self.cleanup_bridge, bridge)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertFalse(await bridge.start())
        self.assertEqual(out.getvalue(), "")
        self.assertIsNone(bridge.process)

    async def test_start_is_shared_and_dead_server_is_replaced(self):
        manager = LSPManager()
        manager.language_map[".ts"] = (sys.executable, self.args, "typescript")
        pairs = await asyncio.gather(*(manager.get_or_create_server("file.ts") for _ in range(4)))
        instances = {pair[0] for pair in pairs}
        for bridge in instances:
            self.addAsyncCleanup(self.cleanup_bridge, bridge)
        self.assertEqual(len(instances), 1)
        first = pairs[0][0]
        with self.assertRaises(ConnectionError):
            await first.send_request("drop", {})
        replacement, _ = await manager.get_or_create_server("file.ts")
        self.addAsyncCleanup(self.cleanup_bridge, replacement)
        self.assertIsNot(first, replacement)
        self.assertEqual(await replacement.send_request("echo", {"n": 2}), {"n": 2})

    async def test_document_uri_language_workspace_and_change_notifications(self):
        manager = LSPManager()
        manager.language_map[".ts"] = (sys.executable, self.args, "typescript")
        tool = LspTool()
        tool.context = {"lsp_manager": manager, "session_cwd": str(self.root)}
        path = self.root / "a # file.ts"
        path.write_text("one", encoding="utf8")
        try:
            for n, action in enumerate(("definition", "references", "hover")):
                if n == 1:
                    path.write_text("two", encoding="utf8")
                row = json.loads(await tool(action=action, absolute_path=str(path), line=0, character=0))
                self.assertEqual(row["document"]["languageId"], "typescript")
                self.assertEqual(row["document"]["uri"], path.as_uri())
                self.assertEqual(row["root"], self.root.as_uri())
                self.assertEqual(row["changes"], min(n, 1))
                self.assertEqual(row["document"]["version"], 1 + min(n, 1))
                self.assertEqual(row["document"]["text"], "two" if n else "one")
        finally:
            for bridge in manager.servers.values():
                await self.cleanup_bridge(bridge)

    async def test_unusable_diagnostics_do_not_break_valid_ones(self):
        manager = LSPManager()
        file = self.root / "a # file.py"
        manager._diagnostic_callback(file.as_uri(), [None, {"message": 12}, {"message": "valid", "range": {"start": {"line": 2}}}])
        report = manager.consume_diagnostics()
        self.assertIn("Line 3: valid", report)
        self.assertIn(str(file), report)
        self.assertFalse(manager.consume_diagnostics())

    async def test_close_interrupts_startup_and_rejects_new_requests(self):
        manager = LSPManager()
        manager.language_map[".ts"] = (sys.executable, self.args, "typescript")
        ready = asyncio.Event()

        async def hang(self):
            ready.set()
            await asyncio.Future()

        with patch.object(LSPBridge, "start", hang):
            query = asyncio.create_task(manager.get_or_create_server("a.ts"))
            await asyncio.wait_for(ready.wait(), timeout=2)
            try:
                await asyncio.wait_for(manager.close(), timeout=1)
                self.assertTrue(query.done())
                self.assertIsNone(await manager.get_or_create_server("b.ts"))
                self.assertFalse(manager.servers)
            finally:
                query.cancel()
                await asyncio.gather(query, return_exceptions=True)

    async def test_repeated_stop_settles_pending_calls_and_reaps_server(self):
        bridge = await self.open()
        process = bridge.process
        pending = asyncio.create_task(bridge.send_request("hang", {}))
        await asyncio.sleep(.02)
        await asyncio.gather(bridge.stop(), bridge.stop())
        with self.assertRaises(ConnectionError):
            await asyncio.wait_for(pending, timeout=1)
        self.assertFalse(bridge.pending_requests)
        self.assertIsNotNone(process.returncode)
        self.assertIsNone(bridge.process)

    async def test_request_timeout_covers_a_blocked_writer(self):
        bridge = await self.open()
        blocked = asyncio.Event()
        with patch.object(bridge.process.stdin, "drain", blocked.wait):
            with self.assertRaises(asyncio.TimeoutError):
                await bridge.send_request("hang", {}, timeout=.04)
        self.assertFalse(bridge.pending_requests)
        self.assertEqual(await bridge.send_request("echo", {"next": True}), {"next": True})

    async def test_invalid_parameters_rejected_before_start(self):
        manager = LSPManager()
        tool = LspTool()
        tool.context = {"lsp_manager": manager}
        path = self.root / "file.py"
        path.write_text("pass", encoding="utf8")
        with patch.object(manager, "get_or_create_server", new_callable=AsyncMock) as start:
            for action, line, character in (("other", 0, 0), ("hover", -1, 0), ("references", 0, False)):
                with self.assertRaises(ValueError):
                    await tool(action=action, absolute_path=str(path), line=line, character=character)
            start.assert_not_called()
