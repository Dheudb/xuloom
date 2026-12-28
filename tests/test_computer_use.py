import asyncio
import json
import os
import sys
import threading
import unittest
import uuid
from unittest.mock import AsyncMock, Mock, patch

from tests.test_model_adapters import AdapterFixture
from xuloom.computer_use.tool import NATIVE_STREAM_LIMIT, ComputerUseTool, NativeError, native
from xuloom.models import ToolCall, model_response
from xuloom.plugins import default_plugin_names, set_plugin_enabled


class ComputerUseTests(AdapterFixture):
    async def test_opt_in_is_latent_and_local_only(self):
        self.assertNotIn("computer-use", default_plugin_names())
        set_plugin_enabled("computer-use", True)
        self.assertIn("computer-use", default_plugin_names())
        self.assertNotIn("computer-use", default_plugin_names(bundled=False))
        with patch.dict(os.environ, {"XULOOM_REMOTE": "1"}):
            async with self.engine(load_enabled_plugins=True) as engine:
                self.assertNotIn("computer_use_tool", engine.latent_tools)
        if sys.platform == "win32":
            async with self.engine(load_enabled_plugins=True) as engine:
                self.assertIn("computer_use_tool", engine.latent_tools)
                self.assertNotIn("computer_use_tool", engine.available_tools)
                found = await engine.available_tools["tool_search_tool"](query="移动鼠标光标")
                self.assertIn("Computer [latent]", found["content"])
        set_plugin_enabled("computer-use", False)
        self.assertNotIn("computer-use", default_plugin_names())

    async def test_native_helper_exits_cleanly_after_response(self):
        if sys.platform != "win32" or os.environ.get("XULOOM_NATIVE_DESKTOP_TESTS") != "1":
            self.skipTest("Explicit interactive Windows desktop test")
        result = await native({"action": "list"})
        self.assertIsInstance(result.get("windows"), list)

    @staticmethod
    def native_process(output, *, returncode=0, stderr=b""):
        stdout = asyncio.StreamReader(limit=NATIVE_STREAM_LIMIT)
        stdout.feed_data(output)
        stdout.feed_eof()
        errors = asyncio.StreamReader()
        errors.feed_data(stderr)
        errors.feed_eof()
        process = Mock()
        process.stdin = Mock()
        process.stdin.drain = AsyncMock()
        process.stdout, process.stderr = stdout, errors
        process.returncode = returncode
        process.wait = AsyncMock()
        return process

    async def test_native_reads_large_json_and_bounds_stderr_diagnostics(self):
        process = self.native_process(b'{"payload":"' + b"x" * 70000 + b'"}\n')
        with patch("xuloom.computer_use.tool.asyncio.create_subprocess_exec",
                   new=AsyncMock(return_value=process)) as spawn:
            result = await native({"action": "observe"})
        self.assertEqual(len(result["payload"]), 70000)
        self.assertEqual(spawn.await_args.kwargs["limit"], NATIVE_STREAM_LIMIT)

        process = self.native_process(b"", returncode=23, stderr=b"local-diagnostic-secret" + b"x" * 5000)
        with patch("xuloom.computer_use.tool.asyncio.create_subprocess_exec",
                   new=AsyncMock(return_value=process)):
            with self.assertLogs("xuloom.computer_use.tool", level="WARNING") as logs:
                with self.assertRaises(NativeError) as raised:
                    await native({"action": "list"})
        self.assertEqual(raised.exception.category, "helper_exit")
        self.assertIn("code 23", str(raised.exception))
        self.assertNotIn("secret", str(raised.exception))
        self.assertIn("local-diagnostic-secret", "\n".join(logs.output))
        self.assertIn("[truncated]", "\n".join(logs.output))

    async def test_normal_turn_asks_even_with_full_access_and_returns_image(self):
        if sys.platform != "win32":
            self.skipTest("Windows plugin registration")
        set_plugin_enabled("computer-use", True)
        selected = {}

        async def observe(request):
            receipt = self.result_content(request, "list")
            selected["id"] = json.loads(receipt[receipt.index("[{"):])[0]["window"]
            return model_response(tool_calls=[ToolCall("observe", "computer_use_tool",
                                                      {"action": "observe", "window": selected["id"]})])

        async def click(request):
            blocks = self.result_content(request, "observe")
            self.assertTrue(any(block.get("type") == "image" for block in blocks))
            token = next(block["text"].split()[1].rstrip(";") for block in blocks
                         if block.get("text", "").startswith("Snapshot "))
            selected["token"] = token
            return model_response(tool_calls=[ToolCall("click", "computer_use_tool",
                                                      {"action": "click", "x": 20, "y": 5, "snapshot": token})])

        self.adapter.script = [
            model_response(tool_calls=[ToolCall("list", "computer_use_tool", {"action": "list"})]),
            observe, click, model_response(text="done"),
        ]
        approve = AsyncMock(return_value="allow")
        backend = AsyncMock(side_effect=[
            {"windows": [{"title": "Owned test app", "pid": 42}]},
            {"bounds": [100, 100, 50, 30], "size": [50, 30], "focus": 12,
             "png": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/xk0AAAAASUVORK5CYII="},
            {},
        ])
        with patch("xuloom.computer_use.tool.native", backend):
            async with self.engine(load_enabled_plugins=True) as engine:
                engine.set_permission_handler(approve)
                self.assertEqual(engine.activate_tools(["computer_use_tool"]), ["computer_use_tool"])
                result = await engine.run("Inspect and click the test app", sys_print_callback=lambda _: None)
                self.assertTrue(result.ok, result)
                self.assertEqual([call.args[0]["action"] for call in backend.await_args_list], ["list", "observe", "click"])
                self.assertIn("Owned test app", approve.call_args.args[0].summary)
                approve.assert_awaited_once()
                tool = engine.available_tools["computer_use_tool"]
                replay = await tool(action="click", x=20, y=5, snapshot=selected["token"])
                self.assertTrue(replay["is_error"])
                self.assertEqual(backend.await_count, 3)

    @staticmethod
    def result_content(request, call_id):
        return next(block["content"] for msg in request.messages for block in msg.get("content", [])
                    if isinstance(block, dict) and block.get("tool_use_id") == call_id)

    def test_new_pointer_actions_require_a_complete_drag(self):
        tool = ComputerUseTool()
        for action in ("click", "double_click", "right_click", "middle_click"):
            self.assertIsNone(tool.validate_input(action, snapshot="current", x=1, y=2))
        self.assertIn("end_x", tool.validate_input("drag", snapshot="current", x=1, y=2))
        self.assertIsNone(tool.validate_input("drag", snapshot="current", x=1, y=2, end_x=3, end_y=4))
        self.assertIn("coordinates", tool.validate_input("drag", snapshot="current", end_x=3, end_y=4))

    async def test_failed_input_consumes_snapshot_and_disable_stops_existing_tool(self):
        tool = ComputerUseTool()
        abort = asyncio.Event()
        tool.context = {"abort_event": abort}
        backend = AsyncMock(side_effect=[
            {"windows": [{"title": "Test", "pid": 42}]},
            {"bounds": [0, 0, 100, 100], "size": [100, 100], "focus": 12, "png": "fixture"},
            ValueError("Window changed"),
        ])
        with patch("xuloom.computer_use.tool.enabled", return_value=True), patch(
                "xuloom.computer_use.tool.native", backend):
            listing = await tool(action="list")
            window = json.loads(listing["content"])[0]["window"]
            observation = await tool(action="observe", window=window)
            request = {"action": "click", "snapshot": observation["metadata"]["snapshot"], "x": 5, "y": 5}
            self.assertIn("Window changed", (await tool(**request))["content"])
            self.assertIn("stale", (await tool(**request))["content"])
            abort.set()
            self.assertIn("stopped", (await tool(action="list"))["content"])
        self.assertEqual(backend.await_count, 3)

        with patch("xuloom.computer_use.tool.enabled", return_value=False), patch(
                "xuloom.computer_use.tool.native", backend):
            self.assertIn("disabled", (await tool(action="list"))["content"])
        self.assertEqual(backend.await_count, 3)

    async def test_repeated_native_failures_pause_only_the_same_action(self):
        tool = ComputerUseTool()
        backend = AsyncMock(side_effect=NativeError("helper failed", "helper_exit"))
        with patch("xuloom.computer_use.tool.enabled", return_value=True), patch(
                "xuloom.computer_use.tool.native", backend):
            for _ in range(2):
                self.assertIn("helper failed", (await tool(action="list"))["content"])
            blocked = await tool(action="list")
            self.assertIn("paused after two consecutive helper_exit failures", blocked["content"])
            self.assertEqual(backend.await_count, 2)

        tool = ComputerUseTool()
        backend = AsyncMock(side_effect=[
            NativeError("first", "helper_exit"), {"windows": []},
            NativeError("second", "helper_exit"), {"windows": []},
        ])
        with patch("xuloom.computer_use.tool.enabled", return_value=True), patch(
                "xuloom.computer_use.tool.native", backend):
            self.assertTrue((await tool(action="list"))["is_error"])
            self.assertFalse((await tool(action="list"))["is_error"])
            self.assertTrue((await tool(action="list"))["is_error"])
            self.assertFalse((await tool(action="list"))["is_error"])
        self.assertEqual(backend.await_count, 4)

    async def test_window_activation_sets_authorization_only_after_success(self):
        tool = ComputerUseTool()
        backend = AsyncMock(side_effect=[
            {"windows": [{"title": "Test", "pid": 42}]}, {},
            {"bounds": [0, 0, 10, 10], "size": [10, 10], "focus": None, "png": "fixture"},
        ])
        with patch("xuloom.computer_use.tool.enabled", return_value=True), patch(
                "xuloom.computer_use.tool.native", backend):
            listing = await tool(action="list")
            window = json.loads(listing["content"])[0]["window"]
            request = {"input_payload": {"action": "activate", "window": window}}
            self.assertEqual(tool.check_permissions(request)["behavior"], "ask")
            self.assertFalse((await tool(action="activate", window=window))["is_error"])
            self.assertEqual(tool.check_permissions(request)["behavior"], "allow")
            self.assertIsNone(tool.check_permissions({"input_payload": {"action": "observe", "window": window}}))
            self.assertFalse((await tool(action="observe", window=window))["is_error"])

        failed = ComputerUseTool()
        backend = AsyncMock(side_effect=[{"windows": [{"title": "Test", "pid": 42}]}, ValueError("not foreground")])
        with patch("xuloom.computer_use.tool.enabled", return_value=True), patch(
                "xuloom.computer_use.tool.native", backend):
            listing = await failed(action="list")
            window = json.loads(listing["content"])[0]["window"]
            self.assertTrue((await failed(action="activate", window=window))["is_error"])
            request = {"input_payload": {"action": "activate", "window": window}}
            self.assertEqual(failed.check_permissions(request)["behavior"], "ask")

    async def test_stop_during_startup_does_not_dispatch_input(self):
        abort = asyncio.Event()
        process = self.native_process(b'{}\n')

        async def spawn(*args, **kwargs):
            abort.set()
            return process

        with patch("xuloom.computer_use.tool.asyncio.create_subprocess_exec", new=spawn):
            with self.assertRaises(asyncio.CancelledError):
                await native({"action": "click"}, abort)
        process.stdin.write.assert_not_called()
        process.stdin.close.assert_called_once()
        process.wait.assert_awaited_once()

    async def test_helper_exit_stall_is_bounded_even_after_reply(self):
        process = self.native_process(b'{}\n', returncode=None)
        killed = asyncio.Event()
        process.kill.side_effect = killed.set
        process.wait.side_effect = killed.wait
        with patch("xuloom.computer_use.tool.asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)), \
                patch("xuloom.computer_use.tool.NATIVE_CLOSE_TIMEOUT", 0.02, create=True):
            with self.assertRaises(NativeError) as caught:
                await asyncio.wait_for(native({"action": "drag"}), timeout=1)
        self.assertEqual(caught.exception.category, "timeout")
        process.kill.assert_called_once()

    async def test_disable_during_spawn_discards_pending_input(self):
        process = self.native_process(b'{}\n')
        tool = ComputerUseTool()
        tool._windows = {"a": {"title": "fixture", "pid": 42}}
        with patch("xuloom.computer_use.tool.enabled", return_value=True) as available:
            async def spawn(*args, **kwargs):
                available.return_value = False
                return process
            with patch("xuloom.computer_use.tool.asyncio.create_subprocess_exec", new=spawn):
                result = await tool(action="activate", window="a")
                self.assertTrue(result["is_error"])
        process.stdin.write.assert_not_called()
        process.stdin.close.assert_called_once()
        self.assertIsNone(tool._target)

    async def test_broken_initial_pipe_reaps_helper_and_reports_error(self):
        for operation in ("write", "drain"):
            with self.subTest(operation=operation):
                process = self.native_process(b"", returncode=1)
                getattr(process.stdin, operation).side_effect = BrokenPipeError()
                with patch("xuloom.computer_use.tool.asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)):
                    with self.assertRaises(NativeError) as caught:
                        await native({"action": "observe"})
                self.assertEqual(caught.exception.category, "helper_exit")
                process.stdin.close.assert_called_once()
                process.wait.assert_awaited_once()

    async def test_late_observation_after_reset_cannot_restore_snapshot(self):
        tool = ComputerUseTool()
        tool.context = {}
        tool._windows = {"a": {"title": "fixture", "pid": 123}}

        async def observe(*args):
            tool.reset()
            return {"bounds": [0, 0, 10, 10], "size": [10, 10], "focus": None, "png": "fixture"}

        with patch("xuloom.computer_use.tool.enabled", return_value=True), patch(
                "xuloom.computer_use.tool.native", new=observe):
            result = await tool(action="observe", window="a")
            self.assertTrue(result["is_error"])
            self.assertIsNone(tool._target)
            self.assertIsNone(tool._snapshot)

    async def test_invalid_helper_payload_never_authorizes_input(self):
        for payload in ({"size": []}, {"size": [1, 2], "bounds": [], "focus": None, "png": ""}):
            tool = ComputerUseTool()
            tool.context = {}
            tool._windows = {"a": {"title": "fixture", "pid": 123}}
            with patch("xuloom.computer_use.tool.enabled", return_value=True), patch(
                    "xuloom.computer_use.tool.native", new=AsyncMock(return_value=payload)):
                result = await tool(action="observe", window="a")
                self.assertTrue(result["is_error"])
                self.assertIsNone(tool._target)
                self.assertIsNone(tool._snapshot)
                self.assertEqual(tool._native_failures.get(("observe", "protocol")), 1)

    async def test_abort_asks_helper_to_release_input_before_teardown(self):
        from xuloom.computer_use.tool import native
        response = asyncio.Event()
        writes = []

        def write(data):
            writes.append(data)
            if data == b'{"cancel":true}\n':
                response.set()

        stdin = Mock()
        stdin.write.side_effect = write
        stdin.drain = AsyncMock()

        async def readline():
            await response.wait()
            return b'{}\n'

        process = Mock()
        process.stdin = stdin
        process.stdout.readline.side_effect = readline
        process.stderr = None
        process.returncode = None

        async def wait():
            process.returncode = 0

        process.wait.side_effect = wait
        abort = asyncio.Event()
        with patch("xuloom.computer_use.tool.asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)):
            running = asyncio.create_task(native({"action": "drag"}, abort))
            while not writes:
                await asyncio.sleep(0)
            abort.set()
            with self.assertRaises(asyncio.CancelledError):
                await running
        self.assertEqual(writes[1], b'{"cancel":true}\n')
        process.kill.assert_not_called()
        stdin.close.assert_called_once()

    async def test_voice_gate_holds_desktop_input_until_final_command(self):
        if sys.platform != "win32":
            self.skipTest("Windows plugin registration")
        from xuloom.voice_input.gate import close, gate
        set_plugin_enabled("computer-use", True)
        selected = {}

        async def observe(request):
            receipt = self.result_content(request, "voice-list")
            selected["window"] = json.loads(receipt[receipt.index("[{"):])[0]["window"]
            return model_response(tool_calls=[ToolCall("voice-observe", "computer_use_tool",
                                                      {"action": "observe", "window": selected["window"]})])

        async def double_click(request):
            blocks = self.result_content(request, "voice-observe")
            token = next(block["text"].split()[1].rstrip(";") for block in blocks
                         if block.get("text", "").startswith("Snapshot "))
            return model_response(tool_calls=[ToolCall("voice-double", "computer_use_tool",
                                                      {"action": "double_click", "x": 8, "y": 9, "snapshot": token})])

        self.adapter.script = [
            model_response(tool_calls=[ToolCall("voice-list", "computer_use_tool", {"action": "list"})]),
            observe, double_click, model_response(text="desktop command finished"),
        ]
        backend = AsyncMock(side_effect=[
            {"windows": [{"title": "Voice owned test app", "pid": 42}]},
            {"bounds": [0, 0, 100, 100], "size": [100, 100], "focus": 12, "png": "fixture"},
            {},
        ])
        with patch("xuloom.computer_use.tool.native", backend):
            async with self.engine(load_enabled_plugins=True) as engine:
                engine.set_permission_handler(AsyncMock(return_value="allow"))
                engine.activate_tools(["computer_use_tool"])
                current = gate(engine.session_id)
                identity = str(uuid.uuid4())
                current.begin(identity, asyncio.Event())
                running = asyncio.create_task(engine.run("双击测试窗口", sys_print_callback=lambda _: None))
                for _ in range(50):
                    if self.adapter.requests:
                        break
                    await asyncio.sleep(0)
                await asyncio.sleep(0)
                self.assertEqual(backend.await_count, 0, "Voice onset holds the pending desktop tool")
                current.end(identity)
                result = await asyncio.wait_for(running, 5)
                self.assertTrue(result.ok, result)
                self.assertEqual([call.args[0]["action"] for call in backend.await_args_list],
                                 ["list", "observe", "double_click"])
                close({"session_id": engine.session_id})

    async def test_takeover_cancels_a_voice_held_desktop_action(self):
        if sys.platform != "win32":
            self.skipTest("Windows plugin registration")
        from xuloom.voice_input.gate import close, gate
        set_plugin_enabled("computer-use", True)
        self.adapter.script = [
            model_response(tool_calls=[ToolCall("old-mouse", "computer_use_tool", {"action": "list"})]),
        ]
        backend = AsyncMock(return_value={"windows": []})
        with patch("xuloom.computer_use.tool.native", backend):
            async with self.engine(load_enabled_plugins=True) as engine:
                engine.activate_tools(["computer_use_tool"])
                current = gate(engine.session_id)
                identity = str(uuid.uuid4())
                current.begin(identity, engine.abort_event)
                running = asyncio.create_task(engine.run("旧鼠标任务", sys_print_callback=lambda _: None))
                for _ in range(50):
                    if self.adapter.requests:
                        break
                    await asyncio.sleep(0)
                await asyncio.sleep(0)
                await engine.request_abort()
                result = await asyncio.wait_for(running, 5)
                self.assertFalse(result.ok)
                self.assertEqual(result.reason, "cancelled")
                backend.assert_not_awaited()
                close({"session_id": engine.session_id})


@unittest.skipUnless(sys.platform == "win32", "Windows native input")
class WindowsInputTests(unittest.TestCase):
    def test_pointer_dispatch_matches_screenshot_and_rejects_overlay(self):
        from ctypes import cast
        from xuloom.computer_use import windows
        target = {"hwnd": 15}
        request = {"action": "click", "target": target, "bounds": [100, 200, 800, 600],
                   "size": [400, 300], "x": 20, "y": 10}

        def cursor(ptr):
            point = cast(ptr, windows.c.POINTER(windows.w.POINT)).contents
            point.x, point.y = 141, 221
            return True

        with patch.object(windows, "verify_input_target"), patch.object(windows, "point_window"), patch.object(
            windows, "ancestor", side_effect=[15, 17, 15, 15]
        ), patch.object(windows, "move_pointer", return_value=True) as move, patch.object(
            windows, "cursor_position", cursor
        ), patch.object(windows, "send_input", return_value=2) as send:
            with self.assertRaisesRegex(ValueError, "pointer or window changed"):
                windows.act(request)
            send.assert_not_called()
            self.assertEqual(windows.act(request), {})
            move.assert_called_with(141, 221)
            self.assertEqual([event.data.mouse.flags for event in send.call_args.args[1]], [2, 4])

    def test_right_middle_and_double_click_use_native_button_pairs(self):
        from ctypes import cast
        from xuloom.computer_use import windows
        expected = {"right_click": [8, 16], "middle_click": [32, 64], "double_click": [2, 4, 2, 4]}
        for action, flags in expected.items():
            with self.subTest(action=action):
                request = {"action": action, "target": {"hwnd": 15}, "bounds": [0, 0, 100, 100],
                           "size": [100, 100], "x": 20, "y": 10}

                def cursor(ptr):
                    point = cast(ptr, windows.c.POINTER(windows.w.POINT)).contents
                    point.x, point.y = 20, 10
                    return True

                with patch.object(windows, "verify_input_target"), patch.object(windows, "point_window"), patch.object(
                        windows, "ancestor", return_value=15), patch.object(windows, "move_pointer", return_value=True), patch.object(
                        windows, "cursor_position", cursor), patch.object(
                        windows, "send_input", return_value=len(flags)) as send:
                    self.assertEqual(windows.act(request), {})
                    self.assertEqual([event.data.mouse.flags for event in send.call_args.args[1]], flags)

    def test_cancelled_drag_releases_button_without_more_movement(self):
        from ctypes import cast
        from xuloom.computer_use import windows
        request = {"action": "drag", "target": {"hwnd": 15}, "bounds": [0, 0, 100, 100],
                   "size": [100, 100], "x": 0, "y": 0, "end_x": 96, "end_y": 96}
        stopped = threading.Event()
        actual = windows.w.POINT()
        moves = []

        def move(x, y):
            moves.append((x, y))
            actual.x, actual.y = x, y
            if len(moves) == 4:  # Initial positioning followed by three drag frames.
                stopped.set()
            return True

        def cursor(ptr):
            point = cast(ptr, windows.c.POINTER(windows.w.POINT)).contents
            point.x, point.y = actual.x, actual.y
            return True

        with patch.object(windows, "verify_input_target"), patch.object(windows, "point_window"), patch.object(
                windows, "ancestor", return_value=15), patch.object(windows, "move_pointer", side_effect=move), patch.object(
                windows, "cursor_position", cursor), patch.object(windows, "send_input", return_value=1) as send:
            with self.assertRaisesRegex(ValueError, "stopped"):
                windows.act(request, stopped)
        self.assertEqual(len(moves), 4)
        self.assertEqual([call.args[1][0].data.mouse.flags for call in send.call_args_list], [2, 4])

    def test_pre_cancelled_action_sends_no_native_input(self):
        from xuloom.computer_use import windows
        stopped = threading.Event()
        stopped.set()
        with patch.object(windows, "verify_input_target") as verify, patch.object(windows, "send_input") as send:
            with self.assertRaisesRegex(ValueError, "stopped"):
                windows.act({"action": "click", "target": {"hwnd": 15}, "bounds": [0, 0, 1, 1],
                             "size": [1, 1], "x": 0, "y": 0}, stopped)
            verify.assert_not_called()
            send.assert_not_called()

    def test_pointer_allows_empty_focus_but_keyboard_still_requires_it(self):
        from xuloom.computer_use import windows
        target = {"hwnd": 15, "thread": 3}

        def no_focus(_thread, pointer):
            info = windows.c.cast(pointer, windows.c.POINTER(windows.GuiThreadInfo)).contents
            info.focus, info.flags, info.capture = None, 0, None
            return True

        with patch.object(windows, "foreground", return_value=15), patch.object(
                windows, "target_bounds", return_value=[0, 0, 100, 100]), patch.object(
                windows, "gui_info", side_effect=no_focus), patch.object(
                windows, "key_state", return_value=0):
            self.assertIsNone(windows.verify_input_target(target, [0, 0, 100, 100], require_focus=False))
            with self.assertRaisesRegex(ValueError, "keyboard focus"):
                windows.verify_input_target(target, [0, 0, 100, 100], require_focus=True)

    def test_activate_requires_verified_foreground_without_restoring(self):
        from xuloom.computer_use import windows
        target = {"hwnd": 15}
        with patch.object(windows, "target_bounds", return_value=[0, 0, 100, 100]), patch.object(
                windows, "set_foreground", return_value=False) as activate, patch.object(
                windows, "foreground", side_effect=[0, 15, 15]):
            with self.assertRaisesRegex(ValueError, "did not foreground"):
                windows.activate(target)
            self.assertEqual(windows.activate(target), {})
        self.assertEqual(activate.call_count, 2)

    def test_unicode_dispatch_requires_same_keyboard_focus(self):
        from xuloom.computer_use import windows
        request = {"action": "type", "target": {"hwnd": 15}, "bounds": [0, 0, 100, 100],
                   "size": [100, 100], "focus": 7, "text": "中🙂"}
        with patch.object(windows, "verify_input_target", side_effect=[8, 7, 7]), patch.object(
                windows, "send_input", return_value=6) as send:
            with self.assertRaisesRegex(ValueError, "focus changed"):
                windows.act(request)
            send.assert_not_called()
            self.assertEqual(windows.act(request), {})
            events = [event.data.keyboard for event in send.call_args.args[1]]
            self.assertEqual([event.scan for event in events[::2]], [0x4E2D, 0xD83D, 0xDE42])
            self.assertEqual([event.flags for event in events], [4, 6] * 3)
