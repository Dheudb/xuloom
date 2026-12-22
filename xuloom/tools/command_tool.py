import asyncio
import json
import sys
from xuloom.utils.shell import shell_executable, shell_guidance
from typing import List, Literal, Optional
from pathlib import Path
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from xuloom.tools.base import BaseAgenticTool
from xuloom.tools.result import ExecutionStatus, ToolErrorText
from xuloom.utils.process_guard import UnscopedTerminationDenied
from xuloom.utils.command_sessions import CommandStartError, CommandInputDeliveryError, CommandReceiptStorageError

MAX_WAIT_MS = 120000


class CommandInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["start", "poll", "write", "read", "cancel", "list", "capabilities"] = "start"
    command: Optional[str] = Field(None, description="Preferred for ordinary shell commands, including pipes, redirects and globs")
    argv: Optional[List[str]] = Field(None, description="Literal executable/argument array; no shell interpolation")
    cwd: Optional[str] = Field(None, description="Defaults to this conversation's working directory")
    command_id: Optional[str] = Field(None, description="ID returned by the command launch, distinct from a subagent ID")
    stdin: Optional[str] = Field(None, max_length=1000000, description="Exact UTF-8 text; no shell quoting required")
    keep_stdin_open: bool = False
    eof: bool = False
    wait_ms: Optional[int] = Field(None, ge=0, le=MAX_WAIT_MS,
        description="Omit/null to await foreground exit; 0 yields background; positive waits are capped at 120000ms per response, separate from timeout_ms.")
    timeout_ms: Optional[int] = Field(None, ge=1, strict=True, description="Optional total runtime deadline in milliseconds; omit or null for no timeout")
    stream: str = Field("stdout", pattern="^(stdout|stderr)$")
    offset: int = Field(0, ge=0, description="Byte cursor returned by the previous read")
    max_bytes: int = Field(4000, ge=4, le=100000)

    @field_validator("wait_ms", mode="before")
    @classmethod
    def response_wait(cls, value):
        # A wait hint only controls this response, never the process deadline.
        return min(value, MAX_WAIT_MS) if type(value) is int else value

    @field_validator("action", mode="before")
    @classmethod
    def cosmetic_action(cls, value):
        if isinstance(value, str):
            clean = value.strip().strip("`*").rstrip(">").strip()
            if clean in {"start", "poll", "write", "read", "cancel", "list", "capabilities"}:
                return clean
        return value

    @field_validator("argv", mode="before")
    @classmethod
    def serialized_argv(cls, value):
        if isinstance(value, str):
            try:
                # Some providers put literal newlines inside the serialized
                # array's quoted program. Accept those control characters,
                # without evaluating code or guessing shell/argument syntax.
                decoded = json.loads(value, strict=False)
            except ValueError:
                return value
            if isinstance(decoded, list) and decoded and all(isinstance(item, str) for item in decoded):
                return decoded
        return value

    @model_validator(mode="after")
    def operation(self):
        if self.action == "start":
            if (self.argv is not None and self.command is not None) or self.argv == [] or self.command == "":
                raise ValueError("Provide exactly one of argv (a JSON string array) or command (shell text).")
        elif self.action not in {"list", "capabilities"} and not self.command_id:
            hint = ("write sends stdin to an existing command. Use a declared file writer for files."
                    if self.action == "write" else "Use action=list to inspect owned commands; no command was selected.")
            raise ValueError(f"action={self.action} requires command_id returned by start. {hint}")
        return self

    @field_validator("command_id")
    @classmethod
    def command_identity(cls, value):
        if value and value.startswith("subagent-"):
            raise ValueError("This is a subagent ID, not a command ID. Use agent_tool with action=wait and agent_ids=[this ID], or action=result with agent_id=this ID.")
        return value


def _command_json(snapshot, *, ensure_ascii=False):
    """Keep the public command JSON while carrying the operation outcome."""
    text = json.dumps(snapshot, ensure_ascii=ensure_ascii)
    status = snapshot["status"]
    if status in {"completed", "running"}:
        return text
    code = (snapshot.get("error") or {}).get("code")
    if snapshot.get("executed") is False:
        return ToolErrorText(text, execution_status="not_executed", error_code=code or "execution_failure")

    # Missing output is a delivery failure, not proof that the command failed.
    process = snapshot.get("process_status", status)
    delivery_error = (snapshot.get("output_complete") is False
                      or process in {"output_incomplete", "storage_error"}
                      or code in {"receipt_storage_failed", "output_page_unavailable"})
    if process in {"output_incomplete", "storage_error"}:
        exit_code = snapshot.get("exit_code")
        process = "interrupted" if exit_code is None else "completed" if exit_code == 0 else "failed"
    states: dict[str, ExecutionStatus] = {"cancelled": "cancelled", "interrupted": "interrupted",
                                          "running": "running", "completed": "success"}
    state: ExecutionStatus = states.get(process, "failed")
    if code == "stdin_delivery_incomplete":
        # Supplying only part of stdin can already have affected the process.
        state = "uncertain"
    if not code:
        code = {"timed_out": "timeout", "cancelled": "cancelled", "interrupted": "interrupted",
                "output_incomplete": "artifact_delivery_failure", "storage_error": "persistence_failure",
                "output_limit": "output_limit"}.get(status, "execution_failure")
    return ToolErrorText(text, execution_status=state, error_code=code,
                         delivery_status="failed" if delivery_error else "delivered")


class CommandTool(BaseAgenticTool):
    workspace_paths = {"cwd": True}
    name = "command_tool"
    description = "Run owned commands with exact UTF-8 stdin, bounded polling and paged lossless stdout/stderr. Reuse command_id to write/read; pipe sessions, not PTYs."
    input_schema = CommandInput

    def is_read_only_call(self, action="start", **kwargs):
        return action in {"poll", "read", "list", "capabilities"}

    def is_concurrency_safe_call(self, action="start", **kwargs):
        return self.is_read_only_call(action=action)

    def _isolated(self):
        return bool(getattr(self.context.get("execution_sandbox"), "enabled", False))

    def build_permission_summary(self, **kwargs):
        summary = super().build_permission_summary(**kwargs)
        if kwargs.get("action", "start") == "start" and kwargs.get("command"):
            return f"Shell: {shell_executable(isolated=self._isolated())}\n{summary}"
        return summary

    def prompt(self):
        return (shell_guidance(isolated=self._isolated()) +
                "Activate this tool for argv, cwd, stdin, keep_stdin_open, wait_ms and paged output. "
                "Use command for shell syntax or argv for literal arguments. "
                "stdin sends exact UTF-8 and closes by default. keep_stdin_open=true enables later input/eof. "
                "Wait for foreground exit by default. run_in_background=true returns immediately. "
                "Alternatively wait_ms bounds this response only (0..120000 ms). timeout is a process deadline in ms. "
                "If running, reuse id as command_id to poll. Never restart a command just to wait. "
                "Page output with next_offset in bytes while has_more=true. Check completed and exit_code=0. "
                "action=capabilities reports support. Command IDs are agent-owned. No PTYs.")

    async def execute(self, action="start", argv=None, command=None, cwd=None, command_id=None, stdin=None,
                      keep_stdin_open=False, eof=False, wait_ms=None, timeout_ms=None,
                      stream="stdout", offset=0, max_bytes=4000):
        wait_ms = CommandInput.response_wait(wait_ms)
        manager = self.context["command_sessions"]
        owner = self.context["agent_id"]
        if action == "capabilities":
            return json.dumps({"stdin": True, "interactive_pipes": True, "pty": False, "paged_output": True,
                               "max_wait_ms": MAX_WAIT_MS, "foreground_wait": True, "default_timeout_ms": None, "max_timeout_ms": None, "output_limit_bytes_per_stream": manager.OUTPUT_LIMIT,
                               "platform": sys.platform, "shell": shell_executable(isolated=self._isolated()),
                               "python_executable": sys.executable})
        if action == "list":
            return json.dumps({"commands": [manager.snapshot(r) for r in manager.records.values() if r["owner"] == owner]}, ensure_ascii=False)
        if action not in {"start", "list", "capabilities"}:
            try:
                manager._get(command_id, owner)
            except ValueError:
                return _command_json({"status": "error", "executed": False, "error": {
                    "code": "command_not_owned", "message": "Unknown command in this agent session. Use the command_id returned by this agent's start call; restored commands are not replayed."}})
        if action == "start":
            if (argv is not None and command is not None) or not (argv or command):
                return _command_json({"status": "error", "executed": False, "error": {
                    "code": "invalid_command_input", "message": "Provide exactly one of argv or command. argv runs literal arguments; command runs shell text."}})
            directory = Path(cwd or self.context["session_cwd"]).resolve()
            sandbox = self.context.get("sandbox_manager")
            if sandbox and sandbox.active_sandbox:
                directory = Path(sandbox.resolve_working_directory(str(directory)))
            try:
                command_id = await manager.start(argv=argv, command=command, cwd=str(directory), owner=owner,
                    stdin=stdin, keep_stdin_open=keep_stdin_open, timeout_ms=timeout_ms)
            except (CommandInputDeliveryError, CommandReceiptStorageError) as error:
                return await self._started_error(manager, owner, error, stream, max_bytes)
            except (CommandStartError, UnscopedTerminationDenied) as error:
                if error.code in {"protected_process_target", "unscoped_process_target"}:
                    tasks = getattr(self.context.get("_wire_tools"), "tasks", ())
                    control = "Use TaskStop" if "TaskStop" in tasks else "Use the owned command stop control"
                    hint = f"No process was started. {control} with the command_id returned for your own command."
                else:
                    hint = ("No process was started. argv is a literal executable/argument array; shell builtins and operators require command. "
                            "Check the working directory, executable path and active Python environment.")
                return _command_json({"status": "error", "executed": False,
                    "error": {"code": error.code, "message": str(error)}, "platform": sys.platform,
                    "hint": hint}, ensure_ascii=False)
        elif action == "write":
            if not manager._get(command_id, owner).get("stdin_open"):
                return _command_json({"id": command_id, "status": "error", "executed": False,
                    "error": {"code": "stdin_closed", "message": "Command stdin is closed. Inspect its output."}})
            try:
                await manager.write(command_id, owner, stdin or "", eof=eof)
            except CommandInputDeliveryError as error:
                return await self._started_error(manager, owner, error, stream, max_bytes)
        elif action == "cancel":
            snapshot = await manager.cancel(command_id, owner)
            return _command_json(manager.feedback(command_id, owner, snapshot, stream, offset, max_bytes), ensure_ascii=False)
        elif action not in {"poll", "read"}:
            raise ValueError("Unknown command action")
        snapshot = await self._wait(manager, command_id, owner, 0 if action == "read" else wait_ms)
        try:
            manager.feedback(command_id, owner, snapshot, stream, offset, max_bytes)
        except (ValueError, OSError) as error:
            # An invalid page is not evidence that a start/write failed.
            self.context["_command_task_receipt"] = command_id
            snapshot.update(status="error", process_status=snapshot["status"], executed=True,
                error={"code": "output_page_unavailable", "message": str(error)},
                hint="Inspect output with this command_id and a valid byte cursor. Do not repeat the original action.")
            return _command_json(snapshot)
        completion = self.context.get("workflow_completion")
        if completion and completion.enabled:
            completion.observe_command(manager, owner, snapshot)
        if (snapshot.get("status") == "running" or wait_ms == 0 or snapshot.get("stderr_bytes")
                or (snapshot.get("output") or {}).get("has_more") or stream != "stdout"):
            # Keep the common foreground success path small. This ID carries no authority.
            self.context["_command_task_receipt"] = command_id
        return _command_json(snapshot)

    async def _started_error(self, manager, owner, error, stream, max_bytes):
        self.context["_command_task_receipt"] = error.identity
        snapshot = await manager.poll(error.identity, owner, 0)
        if isinstance(error, CommandInputDeliveryError):
            code = "stdin_delivery_incomplete"
            try:
                manager.feedback(error.identity, owner, snapshot, stream, 0, max_bytes)
            except (ValueError, OSError):
                # Preserve the owned command and primary error if even the page is unavailable.
                snapshot.update(output_complete=False, output_error="Cannot read command output")
        else:
            code = "receipt_storage_failed"
        snapshot.update(status="error", process_status=snapshot["status"], executed=True,
            error={"code": code, "message": str(error)},
            hint="The process started. Inspect this command_id and existing results before any retry.")
        return _command_json(snapshot)

    async def _wait(self, manager, command_id, owner, wait_ms):
        """Wait in code, yielding only for explicit background/interaction or host input."""
        snapshot = await manager.poll(command_id, owner, 0)
        if snapshot.get("status") != "running" or wait_ms == 0 or (wait_ms is None and snapshot.get("stdin_open")):
            return snapshot
        events = [("user_input", self.context.get("user_input_event")), ("stop", self.context.get("abort_event"))]
        signals = {asyncio.create_task(event.wait()): name for name, event in events if event is not None}
        if not signals:
            return await manager.poll(command_id, owner, wait_ms)
        waiting = asyncio.create_task(manager.poll(command_id, owner, wait_ms))
        try:
            await asyncio.wait([waiting, *signals], return_when=asyncio.FIRST_COMPLETED)
            if waiting.done():
                return waiting.result()
            snapshot = await manager.poll(command_id, owner, 0)
            snapshot["wait_interrupted"] = next(name for task, name in signals.items() if task.done())
            return snapshot
        finally:
            # Cancelling a wait never cancels the owned command/monitor.
            for task in [waiting, *signals]:
                if not task.done():
                    task.cancel()
            await asyncio.gather(waiting, *signals, return_exceptions=True)
