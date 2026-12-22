"""Turn a typed Python function into a tool.

    from xuloom import tool

    @tool(read_only=True)
    async def lookup_ticket(ticket_id: str, include_history: bool = False) -> dict:
        \"\"\"Return the status of an internal ticket.

        Args:
            ticket_id: Ticket identifier such as "T-123".
            include_history: Also return past status changes.
        \"\"\"
        return {"id": ticket_id, "status": "open"}

    config = EngineConfig(..., extra_tools=(lookup_ticket,))   # or api.add_tool(lookup_ticket) in a plugin

The decorator returns a :class:`BaseAgenticTool` *subclass*; every engine that registers it
creates its own instance, so one decorated function can serve many engines. The input
schema comes from the type hints (anything Pydantic accepts, including ``Literal``,
``list[str]`` and ``Annotated[int, Field(ge=1)]``), the description from the docstring's
first paragraph, and per-argument descriptions from a Google-style ``Args:`` section.

Sync functions run in a worker thread. A parameter named ``context`` receives the tool
context (``session_cwd``, ``session_id`` ...) instead of a model argument. Strings are
returned as-is. ToolResult and complete historical tool envelopes keep their status;
other results are sent to the model as JSON.
"""
from __future__ import annotations

import asyncio
import contextvars
import inspect
import threading
import json
import re
import typing
from typing import Any, Callable, Dict, Optional, Tuple, Type

from pydantic import Field, create_model

from xuloom.tools.base import BaseAgenticTool
from xuloom.tools.result import ToolErrorBlocks, ToolResult, legacy_envelope

__all__ = ["tool", "function_tool"]

_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
_ARGS_HEADER = re.compile(r"^\s*(Args|Arguments|Parameters)\s*:\s*$")
_ARG_LINE = re.compile(r"^\s+(\*{0,2}\w+)\s*(?:\([^)]*\))?\s*:\s*(.*)$")


def _parse_docstring(doc: str) -> Tuple[str, Dict[str, str]]:
    """First paragraph, and ``{name: description}`` from a Google-style Args section."""
    lines = doc.splitlines()
    summary: list = []
    for line in lines:
        if not line.strip() or _ARGS_HEADER.match(line):
            break
        summary.append(line.strip())
    described: Dict[str, str] = {}
    start = next((index + 1 for index, line in enumerate(lines) if _ARGS_HEADER.match(line)), None)
    if start is None:
        return " ".join(summary).strip(), described
    current: Optional[str] = None
    entry_indent: Optional[int] = None
    for line in lines[start:]:
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        if indent == 0:
            break  # next section (Returns:, Raises: ...)
        if entry_indent is None:
            entry_indent = indent
        match = _ARG_LINE.match(line)
        if indent == entry_indent and match:
            current = match.group(1).lstrip("*")
            described[current] = match.group(2).strip()
        elif current is not None:  # continuation line of the current argument
            described[current] = (described[current] + " " + line.strip()).strip()
    return " ".join(summary).strip(), described


class _FunctionTool(BaseAgenticTool):
    """Pass the original validated Python objects to a typed function."""

    def _execution_fields(self, validated):
        return dict(validated)


async def _run_sync(context, fn, kwargs, *, executor=None):
    jobs = context.get("sync_tool_jobs")
    if jobs is None:
        if executor is None:
            return await asyncio.to_thread(fn, **kwargs)
        return await asyncio.get_running_loop().run_in_executor(executor, contextvars.copy_context().run, lambda: fn(**kwargs))

    cancelled = threading.Event()

    def invoke():
        if not cancelled.is_set():
            return fn(**kwargs)

    def settled(job):
        # Keep the runtime (including its writer lease) alive until the thread exits.
        context["sync_tool_jobs"].pop(job, None)
        if not job.cancelled():
            job.exception()  # A cancelled caller cannot consume a late worker exception.

    job = asyncio.get_running_loop().run_in_executor(executor, contextvars.copy_context().run, invoke)
    jobs[job] = context.get("agent_id")
    job.add_done_callback(settled)
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        cancelled.set()  # Skip work that is still queued in the executor.
        raise


def _native_result(result):
    return isinstance(result, (str, ToolResult, ToolErrorBlocks)) or (legacy_envelope(result) and len(result) == 4)


def _business_json(result):
    if result is None:
        return ""
    try:
        return json.dumps(result, ensure_ascii=False, default=str)
    except Exception:
        # The Python function returned normally, even if serialization failed.
        return ToolResult("Tool execution succeeded but its return value could not be encoded as JSON. "
                          "Inspect existing effects; do not repeat the operation automatically.",
                          delivery_status="failed", error_code="artifact_delivery_failure")


def function_tool(fn: Callable, *, name: Optional[str] = None, description: Optional[str] = None,
                  read_only: bool = False, risk_level: Optional[str] = None,
                  workspace_paths: Optional[Dict[str, bool]] = None) -> Type[BaseAgenticTool]:
    """Build a :class:`BaseAgenticTool` subclass from ``fn`` (see the module docstring)."""
    if not callable(fn):
        raise TypeError("tool() expects a function")
    tool_name: str = str(name or getattr(fn, "__name__", "") or "")
    if not _NAME.fullmatch(tool_name):
        raise ValueError(f"Invalid tool name {tool_name!r}: use letters, digits, '_' or '-' (max 64), starting with a letter")
    summary, argument_docs = _parse_docstring(inspect.getdoc(fn) or "")
    tool_description = (description or summary or "").strip()
    if not tool_description:
        raise ValueError(f"Tool {tool_name!r} needs a description: add a docstring or pass description=")
    if risk_level is not None and risk_level not in {"low", "medium", "high"}:
        raise ValueError("risk_level must be 'low', 'medium' or 'high'")
    signature = inspect.signature(fn)
    hints = typing.get_type_hints(fn, include_extras=True)
    fields: Dict[str, Any] = {}
    wants_context = False
    for parameter in signature.parameters.values():
        if parameter.kind in (parameter.VAR_POSITIONAL, parameter.VAR_KEYWORD):
            raise TypeError(f"Tool {tool_name!r}: *args/**kwargs cannot be described to a model")
        if parameter.kind is parameter.POSITIONAL_ONLY:
            raise TypeError(f"Tool {tool_name!r}: positional-only parameters are not supported")
        if parameter.name == "context":
            wants_context = True
            continue
        annotation = hints.get(parameter.name, Any)
        default = ... if parameter.default is parameter.empty else parameter.default
        fields[parameter.name] = (annotation, Field(default, description=argument_docs.get(parameter.name)))
    class_name = "".join(part.capitalize() for part in re.split(r"[_-]+", tool_name)) or "Function"
    input_model = create_model(f"{class_name}Input", **fields)
    is_async = inspect.iscoroutinefunction(fn)

    def invoke_sync(**kwargs):
        result = fn(**kwargs)
        return result if _native_result(result) else _business_json(result)

    async def execute(self, **kwargs):
        if wants_context:
            kwargs["context"] = self.context
        if not is_async:
            return await _run_sync(self.context, invoke_sync, kwargs)
        result = await fn(**kwargs)
        if _native_result(result):
            return result
        if isinstance(result, (dict, list, tuple)):
            return await _run_sync(self.context, _business_json, {"result": result})
        return _business_json(result)

    attributes = {
        "name": tool_name,
        "description": tool_description,
        "input_schema": input_model,
        "is_read_only": bool(read_only),
        "risk_level": risk_level or ("low" if read_only else "high"),
        "workspace_paths": dict(workspace_paths or {}),
        "execute": execute,
        "function": staticmethod(fn),
        "__doc__": tool_description,
        "__module__": getattr(fn, "__module__", __name__),
        "__qualname__": f"{class_name}Tool",
    }
    return type(f"{class_name}Tool", (_FunctionTool,), attributes)


def tool(fn: Optional[Callable] = None, *, name: Optional[str] = None, description: Optional[str] = None,
         read_only: bool = False, risk_level: Optional[str] = None, workspace_paths: Optional[Dict[str, bool]] = None):
    """Decorator form of :func:`function_tool`: ``@tool`` or ``@tool(read_only=True, name=...)``."""
    def build(target: Callable) -> Type[BaseAgenticTool]:
        return function_tool(target, name=name, description=description, read_only=read_only,
                             risk_level=risk_level, workspace_paths=workspace_paths)
    return build(fn) if fn is not None else build


def as_tool_instance(candidate) -> BaseAgenticTool:
    """Accept a tool instance or a tool class (instantiated per engine)."""
    if isinstance(candidate, type) and issubclass(candidate, BaseAgenticTool):
        return candidate()
    if isinstance(candidate, BaseAgenticTool):
        return candidate
    raise TypeError("Custom tools must be BaseAgenticTool instances or subclasses (for example from @tool)")
