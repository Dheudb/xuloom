"""Bind desktop input to an approved window and one current screenshot."""
import asyncio
import json
import logging
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from xuloom.context.tool_results import build_tool_result
from xuloom.core.model_inputs import UnsupportedInput, validate_media
from xuloom.security.execution import SandboxUnavailable
from xuloom.tools.base import BaseAgenticTool

from .plugin import enabled


class ComputerInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["list", "observe", "activate", "move", "click", "double_click", "right_click",
                    "middle_click", "drag", "type", "scroll", "key"]
    window: str | None = Field(None, description="Window ID from list, required for observe or activate.")
    snapshot: str | None = Field(None, description="Latest snapshot ID from observe, required for input.")
    x: int | None = Field(None, ge=0, strict=True, description="Start X pixel in the returned image.")
    y: int | None = Field(None, ge=0, strict=True, description="Start Y pixel in the returned image.")
    end_x: int | None = Field(None, ge=0, strict=True, description="Drag destination X pixel in the same image.")
    end_y: int | None = Field(None, ge=0, strict=True, description="Drag destination Y pixel in the same image.")
    text: str | None = Field(None, max_length=512, description="Plain text to type into the focused control.")
    steps: int | None = Field(None, ge=-8, le=8, strict=True, description="Wheel notches; positive scrolls up.")
    key: Literal["enter", "tab", "escape", "backspace", "delete", "left", "up", "right", "down", "home", "end"] | None = None


POINTER = {"move", "click", "double_click", "right_click", "middle_click", "drag", "scroll"}
NATIVE_STREAM_LIMIT = 16 * 1024 * 1024
NATIVE_STDERR_LIMIT = 4096
logger = logging.getLogger(__name__)


class NativeError(OSError):
    """A transport/helper failure, distinct from a user-correctable window state."""

    def __init__(self, message, category):
        super().__init__(message)
        self.category = category


async def collect_stderr(stream):
    """Keep a bounded diagnostic prefix while draining the pipe to prevent helper deadlock."""
    diagnostic = bytearray()
    while chunk := await stream.read(NATIVE_STDERR_LIMIT):
        remaining = NATIVE_STDERR_LIMIT + 1 - len(diagnostic)
        if remaining > 0:
            diagnostic.extend(chunk[:remaining])
    return bytes(diagnostic)


async def native(request, abort=None):
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-B", str(Path(__file__).with_name("windows.py")),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            limit=NATIVE_STREAM_LIMIT, creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except OSError as error:
        raise NativeError("Windows desktop helper could not start. Check the local installation before retrying.",
                          "helper_exit") from error
    process.stdin.write(json.dumps(request).encode() + b"\n")
    await process.stdin.drain()
    io = asyncio.create_task(process.stdout.readline())
    errors = asyncio.create_task(collect_stderr(process.stderr)) if process.stderr else None
    stop = asyncio.create_task(abort.wait()) if abort is not None else None
    cancel_sent = False

    async def release_input():
        nonlocal cancel_sent
        if cancel_sent:
            return
        cancel_sent = True
        try:
            process.stdin.write(b'{"cancel":true}\n')
            await process.stdin.drain()
            # A cancelled drag gets a bounded chance to release its held button before process teardown.
            await asyncio.wait_for(asyncio.shield(io), timeout=2)
        except (BrokenPipeError, ConnectionResetError, asyncio.TimeoutError, ProcessLookupError):
            pass

    try:
        done, _ = await asyncio.wait({io, stop} if stop else {io}, timeout=8,
                                     return_when=asyncio.FIRST_COMPLETED)
        if stop in done:
            await release_input()
            raise asyncio.CancelledError
        if io not in done:
            raise NativeError("Desktop operation timed out. Observe the window before any further input.", "timeout")
        try:
            output = io.result()
        except (OSError, ValueError) as error:
            raise NativeError("Windows desktop helper returned an unreadable response.", "protocol") from error
    except asyncio.CancelledError:
        await release_input()
        raise
    finally:
        if stop:
            stop.cancel()
        if not io.done():
            await release_input()
        if process.stdin:
            process.stdin.close()
        if not io.done() and process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await asyncio.gather(io, *([stop] if stop else []), return_exceptions=True)
        await process.wait()
    diagnostic = b""
    if errors is not None:
        try:
            diagnostic = await errors
        except (OSError, ValueError):
            pass
    if process.returncode:
        detail = diagnostic.decode("utf-8", errors="replace").strip()
        if len(diagnostic) > NATIVE_STDERR_LIMIT:
            detail += " [truncated]"
        logger.warning("Windows desktop helper exited with code %s%s", process.returncode,
                       ("\n" + detail) if detail else "")
        raise NativeError(f"Windows desktop helper exited with code {process.returncode}. "
                          "Check the local log before retrying.", "helper_exit")
    try:
        result = json.loads(output)
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise NativeError("Windows desktop helper returned an invalid response.", "protocol") from error
    if not isinstance(result, dict):
        raise NativeError("Windows desktop helper returned an invalid response.", "protocol")
    if result.get("error"):
        raise ValueError(result["error"])
    return result


class ComputerUseTool(BaseAgenticTool):
    name = "computer_use_tool"
    description = (
        "Operate an approved local Windows window with screenshots and the system mouse/keyboard. "
        "List windows, activate one by ID when needed, observe it, then use its latest screenshot ID for one input action: "
        "move, click, double_click, right_click, middle_click, drag (with end_x/end_y), scroll, type or key. "
        "Observe again after activation or each input action to verify its effect."
    )
    input_schema = ComputerInput

    def __init__(self):
        self.reset()
        self._lock = asyncio.Lock()

    def reset(self, _event=None):
        self._windows = {}
        self._target = None
        self._snapshot = None
        self._native_failures = {}

    def unavailable(self):
        if not enabled():
            return "Computer Use is disabled or unavailable on this host."
        if self.context.get("agent_depth", 0) or self.context.get("delegation", {}).get("authority_required"):
            return "Computer Use is limited to the main local agent."
        abort = self.context.get("abort_event")
        if abort is not None and abort.is_set():
            return "The task stopped. No new desktop input was sent."
        return ""

    def is_read_only_call(self, **kwargs):
        return kwargs.get("action") in {"list", "observe"}

    def is_concurrency_safe_call(self, **kwargs):
        return False

    def check_permissions(self, request):
        blocked = self.unavailable()
        if blocked:
            return {"behavior": "deny", "reason": blocked}
        params = request["input_payload"]
        if params["action"] in {"observe", "activate"} and params.get("window") != self._target:
            return {"behavior": "ask", "reason": "Approve screenshots and mouse/keyboard input for this window in the current task."}
        return None if params["action"] in {"list", "observe"} else {"behavior": "allow"}

    def build_permission_summary(self, action, window=None, **_):
        if window in self._windows:
            target = self._windows[window]
            return (f"Windows Computer Use: {target['title']} (PID {target['pid']})\n"
                    "Screenshots may be sent to the selected model. Input uses the real mouse and keyboard.")
        return f"Windows Computer Use: {action}"

    def validate_input(self, action, window=None, snapshot=None, x=None, y=None, end_x=None, end_y=None,
                       text=None, steps=None, key=None):
        if action in {"observe", "activate"} and window not in self._windows:
            return "Observe or activate requires a window ID from the latest list."
        if action in POINTER and (x is None or y is None):
            return "This action requires both screenshot pixel coordinates."
        if action == "drag" and (end_x is None or end_y is None):
            return "Drag requires both end_x and end_y in the same screenshot."
        if action == "scroll" and not steps:
            return "Scroll requires nonzero steps."
        if action == "type" and (not text or not text.isprintable()):
            return "Type requires printable text. Use key for Enter or Tab."
        if action == "key" and not key:
            return "Key requires a named key."
        if action not in {"list", "observe", "activate"} and not snapshot:
            return "Input requires the latest screenshot ID."
        return None

    async def execute(self, action, window=None, snapshot=None, **params):
        async with self._lock:
            try:
                error = self.unavailable()
                if error:
                    raise ValueError(error)
                confinement = self.context.get("execution_sandbox")
                if confinement:
                    confinement.check_tool(self.name)
                return await self._perform(action, window, snapshot, params)
            except asyncio.CancelledError:
                self.reset()
                raise
            except (ValueError, OSError, SandboxUnavailable) as error:
                self._snapshot = None
                return build_tool_result(ok=False, content=str(error), is_error=True)

    async def _native(self, action, request, abort):
        pending = [stored for stored in self._native_failures if stored[0] == action]
        if any(self._native_failures[stored] >= 2 for stored in pending):
            category = next(stored[1] for stored in pending if self._native_failures[stored] >= 2)
            raise NativeError(f"Desktop {action} paused after two consecutive {category} failures. "
                              "Ask the user to inspect the window or local log before retrying.", category)
        try:
            result = await native(request, abort)
        except NativeError as error:
            key = (action, error.category)
            previous = self._native_failures.get(key, 0)
            self._native_failures = {stored: count for stored, count in self._native_failures.items()
                                     if stored[0] != action}
            self._native_failures[key] = previous + 1
            raise
        self._native_failures.clear()
        return result

    async def _perform(self, action, window, snapshot, params):
        abort = self.context.get("abort_event")
        if action == "list":
            self._windows, self._target, self._snapshot = {}, None, None
            listed = await self._native(action, {"action": "list"}, abort)
            self._windows = {uuid.uuid4().hex[:12]: item for item in listed["windows"]}
            if not self._windows:
                return build_tool_result(ok=True, content="No available windows. Ask the user to open the target application.")
            return build_tool_result(ok=True, content=json.dumps(
                [{"window": identity, "title": item["title"]} for identity, item in self._windows.items()],
                ensure_ascii=False))
        if action == "activate":
            if window not in self._windows:
                raise ValueError("List windows again before activating this target.")
            await self._native(action, {"action": "activate", "target": self._windows[window]}, abort)
            self._target, self._snapshot = window, None
            return build_tool_result(ok=True, content="Window is in the foreground. Observe it before sending input.")
        if action == "observe":
            self._snapshot = None
            if window not in self._windows:
                raise ValueError("List windows again before observing this target.")
            try:
                contract = self.context.get("model_input_contract")
                model = self.context.get("request_model", self.context.get("primary_model"))
                inputs = contract(model) if callable(contract) else None
                validate_media([{"type": "image"}], inputs)
            except UnsupportedInput:
                raise ValueError("Choose a model with image input to use desktop screenshots.") from None
            image = await self._native(action, {"action": "observe", "target": self._windows[window]}, abort)
            token = uuid.uuid4().hex
            self._target = window
            self._snapshot = (token, time.monotonic(), image["bounds"], image["size"], image["focus"])
            return build_tool_result(ok=True, content=[
                {"type": "text", "text": f"Snapshot {token}; image size {image['size'][0]} × {image['size'][1]}. "
                 "Use these image pixels for one action, then observe again."},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": image["png"]}},
            ], metadata={"snapshot": token, "width": image["size"][0], "height": image["size"][1]})
        previous, self._snapshot = self._snapshot, None
        if previous is None or previous[0] != snapshot or time.monotonic() - previous[1] > 180:
            raise ValueError("This screenshot is stale or was already used. Observe the selected window again.")
        await self._native(action, {"action": action, "target": self._windows[self._target],
                                    "bounds": previous[2], "size": previous[3], "focus": previous[4], **params}, abort)
        return build_tool_result(ok=True, content="Input sent. Observe the selected window again to verify its effect.")
