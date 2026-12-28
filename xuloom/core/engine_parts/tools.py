"""Tool registration, activity events, batching, hooks and worker collection."""
from typing import Any, Dict, List, Optional
import asyncio
import copy
import inspect
import json
import logging
import re
import time
import uuid
from xuloom.core.messages import create_user_message
from xuloom.core.model_stream import AbortRequestedError
from xuloom.core.run_result import PersistenceError
from xuloom.core.session_lock import SessionBusyError, SessionConflictError
from xuloom.core.tool_execution import execute_tool, execute_tool_batches
from xuloom.core.engine_state import EngineState
from xuloom.observability.metrics import measure_tool

_logger = logging.getLogger("xuloom.core.engine")


class ToolOrchestrationMixin(EngineState):
    """Tool registration, activity events, batching, hooks and worker collection."""

    def activate_tools(self, tool_names):
        activated = []
        disabled: Any = getattr(getattr(self, "config", None), "disabled_tools", frozenset())
        for name in tool_names or []:
            if name in disabled:
                continue
            accept = self.tool_context.get("activate_tool_filter")
            if accept and not accept(name, self.latent_tools.get(name) or self.available_tools.get(name)):
                self.activated_tools.discard(name)
                continue
            if self.execution_sandbox.enabled:
                from xuloom.security.execution import FILE_TOOLS, CONTROL_TOOLS, PROCESS_TOOLS
                if name not in FILE_TOOLS | CONTROL_TOOLS | PROCESS_TOOLS:
                    continue
            tool = self.latent_tools.pop(name, None)
            if tool is not None:
                # Expansion of a resident schema is distinct from promotion
                # of a hidden handler when changing sessions.
                self.tool_context.setdefault("_promoted_tools", set()).add(name)
            if tool is None and name in self.available_tools:
                tool = self.available_tools[name]
            if not tool:
                continue
            tool.context = self.tool_context
            self.available_tools[name] = tool
            self.activated_tools.add(name)
            if name == "agent_tool" and self.collaboration_mode == "solo":
                # An explicit host lookup is valid without a populated registry.
                # Only the current session and collaboration mode may use it.
                self.tool_context["_solo_management_session"] = self.session_id
            activated.append(name)

        self.tool_context["engine_available_tools"] = self.available_tools
        self.tool_context["latent_tools_registry"] = self.latent_tools
        return activated

    def register_mcp_tools(self, tools):
        accept = self.tool_context.get("activate_tool_filter")
        if accept:
            eligible = {name: tool for name, tool in tools.items() if accept(name, tool)}
            self.activated_tools.difference_update(tools.keys() - eligible.keys())
            tools = eligible
        if set(tools).intersection(self.available_tools.keys() | self.latent_tools.keys()):
            raise ValueError("MCP tool conflicts with an existing tool")
        for name, tool in tools.items():
            tool.context = self.tool_context
            self.latent_tools[name] = tool
        self.activate_tools(self.activated_tools.intersection(tools))
        return set(tools)

    def register_tool(self, tool, *, latent: bool = False):
        """Register one trusted Python tool before a turn; never replace native tools.

        ``latent=True`` keeps the tool hidden until the model activates it with
        ``tool_search_tool`` (or the host calls :meth:`activate_tools`).
        """
        from xuloom.tools.function import as_tool_instance
        self._assert_open()
        if self.has_active_turn():
            raise ValueError("Register tools while the engine is idle")
        # A tool class (e.g. from @tool) gets its own instance per engine; instances bind one engine's context.
        tool = as_tool_instance(tool)
        definition = tool.get_tool_definition()
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", definition["name"]):
            raise ValueError("Invalid custom tool name")
        if tool.name in self.available_tools or tool.name in self.latent_tools:
            raise ValueError("Tool name already registered: " + tool.name)
        # A caller may reuse EngineConfig or a plugin may return a singleton.
        # Claim a fresh instance in place so the first host can observe its
        # state. Never overwrite the workspace of an already bound instance.
        if tool.__dict__.setdefault("_context", self.tool_context) is not self.tool_context:
            from xuloom.tools.base import copy_for_binding
            tool = copy_for_binding(tool)
        self._tool_bindings.append(tool)
        tool.context = self.tool_context
        if latent:
            self.latent_tools[tool.name] = tool
            return tool.name
        self.available_tools[tool.name] = tool
        self.activated_tools.add(tool.name)
        return tool.name

    def _release_tool_bindings(self, start: int = 0):
        # A host may retain its config, tool, or plugin after the session ends.
        # Detach only this owner's binding, and only after its work is drained.
        while len(self._tool_bindings) > start:
            tool = self._tool_bindings.pop()
            if tool.__dict__.get("_context") is self.tool_context:
                del tool.__dict__["_context"]

    def set_event_handler(self, handler):
        """Set the existing synchronous capability listener; streaming uses submit_message."""
        self._assert_open()
        if self.has_active_turn():
            raise ValueError("Set the event handler while the engine is idle")
        if handler is None:
            self.tool_context.pop("capability_event", None)
            return
        if not callable(handler) or inspect.iscoroutinefunction(handler):
            raise TypeError("Capability event handlers must be synchronous callables")
        def notify(event):
            try:
                handler(copy.deepcopy(event))
            except Exception as error:
                _logger.warning("Capability listener failed (%s); execution receipts remain authoritative", type(error).__name__)
        self.tool_context["capability_event"] = notify

    def _record_tool_start(self, tool_name: str, tool_use_id: str, tool_inputs: dict):
        self.in_progress_tools[tool_use_id] = {
            "tool_name": tool_name,
            "tool_use_id": tool_use_id,
            "status": "running",
            "input_preview": str(tool_inputs)[:220],
        }
        self._sync_message_context()
        self._emit_tool_activity("tool_started", tool_name, tool_use_id, input=copy.deepcopy(tool_inputs))

    def _emit_tool_activity(self, kind, tool_name, tool_use_id, **payload):
        callback = self.tool_context.get("capability_event")
        if callback:
            callback({"type": kind, "tool_name": tool_name, "tool_use_id": tool_use_id,
                      "agent_id": self.agent_id if self.agent_depth else None,
                      "agent_role": self.agent_role, "timestamp": int(time.time() * 1000), **payload})

    MAX_TOOL_CONCURRENCY = 10
    SIBLING_CANCEL_TOOLS = frozenset({"command_tool", "bash_tool"})

    def _is_concurrency_safe(self, tool_name: str, tool_inputs: dict) -> bool:
        if "__xuloom_continuation" in tool_inputs:
            # Register the complete declaration before the root can stream-execute.
            return False
        handler = self.available_tools.get(tool_name)
        if not handler:
            return False

        # File permissions do not model engine state. Mode transitions,
        # discovery, progress reports and messages are ordering barriers.
        if tool_name in {"enter_plan_mode", "exit_plan_mode", "goal_report_tool", "brief_tool", "tool_search_tool"}:
            return False
        # Hooks can replace a harmless poll with a command start after batching.
        # Run through the original authorized path, serially, in that case.
        if self.hook_manager.has_callbacks("BeforeToolUse") or self.hook_manager.has_configured("BeforeToolUse"):
            return False
        inspector = getattr(handler, "is_concurrency_safe_call", None)
        if callable(inspector):
            try:
                if not inspector(**tool_inputs):
                    return False
                # Explicit worker launches have their own admission scheduler.
                if (tool_name in self.builtin_tool_names and tool_name in {"spawn_agent", "agent_tool"}
                        and tool_inputs.get("action", "spawn") == "spawn"):
                    return True
                return self.permission_manager._is_read_only(handler, tool_inputs)
            except Exception:
                return False  # unknown -> run sequentially (the conservative choice); input errors surface at execution

        return False

    @staticmethod
    def _tb_get(tool_block, key, default=""):
        if isinstance(tool_block, dict):
            return tool_block.get(key, default)
        return getattr(tool_block, key, default)

    def _partition_tool_batches(self, tool_calls):
        batches: List[Dict[str, Any]] = []
        for tool_block in tool_calls:
            name = self._tb_get(tool_block, "name", "")
            inp = self._tb_get(tool_block, "input", {}) or {}
            is_safe = self._is_concurrency_safe(name, inp)
            if is_safe and batches and batches[-1]["is_concurrency_safe"]:
                batches[-1]["blocks"].append(tool_block)
            else:
                batches.append({
                    "is_concurrency_safe": is_safe,
                    "blocks": [tool_block],
                })
        return batches

    @measure_tool
    async def _execute_tool_wrapper(self, tool_block, sys_print_callback=print, *, turn: int = 0, event_callback=None, result_callback=None):
        tracer = getattr(self, "tracer", None)
        if tracer is None or not tracer.enabled:
            return await execute_tool(self, tool_block, sys_print_callback, turn=turn, event_callback=event_callback, result_callback=result_callback)
        name = self._tb_get(tool_block, "name", "")
        if self._tb_get(tool_block, "_unavailable", False) or name not in self._get_effective_tools():
            name = "unavailable"
        span = tracer.start("xuloom.tool", "tool", **{
            "gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": name,
            "gen_ai.tool.call.id": self._tb_get(tool_block, "id", ""), "xuloom.turn": turn})
        try:
            with tracer.activate(span):
                receipt = await execute_tool(self, tool_block, sys_print_callback, turn=turn, event_callback=event_callback, result_callback=result_callback)
        except BaseException as error:
            tracer.end(span, error=error)
            raise
        if isinstance(receipt, dict) and receipt.get("is_error"):
            span.status = "error"
            span.error = "tool returned an error result"
        tracer.end(span)
        return receipt

    async def agents(self, action="list", **parameters):
        """Versioned host API over the existing authorized agent tool and execution journal."""
        identity = "host-" + uuid.uuid4().hex
        captured: List[Any] = []
        inputs = {**parameters, "action": action, "response_format": "json"}
        # Keep the versioned host API's blocking default; model calls launch in
        # the background unless explicitly requested otherwise.
        inputs.setdefault("run_in_background", False)
        self._active_agent_calls += 1
        try:
            self.require_writer()
            receipt = await self._execute_tool_wrapper({"id": identity, "name": "agent_tool", "input": inputs},
                lambda _: None, result_callback=captured.append)
            if receipt["is_error"]:
                return {"api_version": 1, "ok": False, "session_id": self.session_id, "tool_use_id": identity,
                    "error": {"code": "tool_error", "message": receipt["content"]}, "data": None}
            data = json.loads(captured[0])
            return {"api_version": 1, "ok": True, "session_id": self.session_id, "tool_use_id": identity, "data": data}
        except (PersistenceError, SessionBusyError, SessionConflictError) as error:
            return {"api_version": 1, "ok": False, "session_id": self.session_id, "tool_use_id": identity,
                "error": {"code": "persistence_error" if isinstance(error, PersistenceError) else "session_busy" if isinstance(error, SessionBusyError) else "session_conflict", "message": str(error)}, "data": None}
        finally:
            self._active_agent_calls -= 1

    async def _execute_tool_batches(self, tool_calls, sys_print_callback=print, *, turn: int = 0, event_callback=None):
        return await execute_tool_batches(self, tool_calls, sys_print_callback, turn=turn, event_callback=event_callback)

    def add_hook(self, event: str, callback, *, tools=None, modes=None):
        """Register a Python lifecycle hook; returns a handle for :meth:`remove_hook`.

        Events are listed in ``xuloom.core.hooks.HOOK_EVENTS``. ``callback(payload)``
        may be sync or async and returns ``None`` or a dict with ``decision``,
        ``reason``, ``context`` and (BeforeToolUse) ``updated_input``.
        """
        return self.hook_manager.register(event, callback, tools=tools, modes=modes)

    def remove_hook(self, handle):
        self.hook_manager.unregister(handle)

    def _hook_payload(self, event: str, **extra) -> dict:
        payload = {"event": event, "session_id": self.session_id, "agent_id": self.agent_id,
                   "agent_role": self.agent_role, "cwd": self.session_cwd, "mode": self.get_mode()}
        payload.update(extra)
        return payload

    async def _dispatch_hook(self, event: str, payload: dict, *, queue_context: bool = True):
        """Run configured hooks and callbacks for ``event``; never raises.

        Returned ``context`` is queued for the next model request unless the
        caller places it itself (``queue_context=False``).
        """
        from xuloom.core.hooks import HookOutcome
        try:
            outcome = await self.hook_manager.dispatch(event, payload)
        except Exception as error:
            _logger.warning("Hook dispatch for %s failed: %s", event, type(error).__name__)
            return HookOutcome()
        if queue_context:
            self._queue_hook_context(event, outcome)
        return outcome

    def _dispatch_hook_soon(self, event: str, payload: dict):
        """Fire an observe-only hook from synchronous code without waiting for it."""
        if not self.hook_manager.has_callbacks(event) and not self.hook_manager.has_configured(event):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        tasks = self.__dict__.setdefault("_hook_tasks", set())
        task = loop.create_task(self._dispatch_hook(event, payload))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    def _queue_hook_context(self, event: str, outcome):
        if outcome is not None and outcome.context:
            self.__dict__.setdefault("_pending_hook_context", []).append((event, list(outcome.context)))

    def _flush_hook_context(self):
        pending = self.__dict__.get("_pending_hook_context") or []
        self._pending_hook_context = []
        for event, outputs in pending:
            self._append_hook_messages(event, outputs)

    def _run_hooks(self, event: str, payload: dict) -> list:
        try:
            return self.hook_manager.execute(event, payload)
        except Exception:
            return []

    def _append_hook_messages(self, event: str, outputs: list):
        if not outputs:
            return
        for index, content in enumerate(outputs, start=1):
            self.messages.append(create_user_message(
                f"<system-reminder>\n"
                f"[Hook:{event} #{index}]\n"
                f"{content}\n"
                f"</system-reminder>",
                is_meta=True,
                origin="hook",
            ))
        self._sync_message_context()

    async def _await_gate_and_execute_tool(
        self, gate, tool_block, sys_print_callback=print, *,
        turn: int = 0, event_callback=None,
        semaphore: Optional[asyncio.Semaphore] = None,
        sibling_cancel: Optional[asyncio.Event] = None,
    ):
        if gate is not None:
            await gate

        async def _do_execute():
            # A queued stream call can lose its slot to cancellation while
            # suspended on the semaphore, after the dependency gate opened.
            if self.abort_event.is_set():
                raise AbortRequestedError("Abort requested before tool execution.")
            if sibling_cancel is not None and sibling_cancel.is_set():
                return {
                    "type": "tool_result",
                    "tool_use_id": self._tb_get(tool_block, "id", ""),
                    "content": "Cancelled: sibling tool in batch failed.",
                    "execution_started": False, "execution_status": "cancelled", "_not_executed": True,
                    "delivery_status": "delivered", "error_code": "cancelled",
                    "is_error": True,
                }
            res = await self._execute_tool_wrapper(
                tool_block, sys_print_callback, turn=turn, event_callback=event_callback,
            )
            if (
                res.get("is_error")
                and sibling_cancel is not None
                and (getattr(tool_block, "name", "") or (tool_block.get("name", "") if isinstance(tool_block, dict) else ""))
                in self.SIBLING_CANCEL_TOOLS
            ):
                sibling_cancel.set()
            return res

        if semaphore is not None:
            async with semaphore:
                return await _do_execute()
        return await _do_execute()

    async def _cancel_streaming_tool_tasks(self, entries: list):
        pending = [
            item.get("task")
            for item in entries or []
            if item.get("task") is not None and not item["task"].done()
        ]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


    async def _collect_subagents_before_final(self, *, turn, event_callback=None):
        """Close the completion race without replaying work or consuming model turns while waiting."""
        workers = self.tool_context["subagent_tasks"]
        active = lambda: {key: task for key, task in workers.tasks.items() if not task.done()}
        pending = active()
        waited = bool(pending)
        if pending:
            registered = {row["agent_id"] for row in self.subagent_registry}
            from xuloom.agents.agent_tool import AgentTool
            agent_tool = AgentTool()
            agent_tool.context = self.tool_context
            await agent_tool._request_worker_summaries([identity for identity in pending if identity in registered])
            stopped = asyncio.create_task(self.abort_event.wait())
            input_ready = asyncio.create_task(self.user_input_event.wait())
            try:
                while pending:
                    mailbox = self.tool_context.get("delegated_mailbox")
                    if self.user_inbox or callable(mailbox) and mailbox(): return True
                    if input_ready.done(): input_ready = asyncio.create_task(self.user_input_event.wait())
                    if self.abort_event.is_set():
                        raise AbortRequestedError("Abort requested while waiting for subagents.")
                    await self._emit_stream_event(event_callback, {"type": "subagents_waiting", "count": len(pending),
                        "agent_ids": list(pending), "message": f"等待 {len(pending)} 个子代理返回结果，全部结束后再汇总。"})
                    # The recorder consumes the event before checkpointing.
                    # A snapshot/restart must see waiting, not model-completed.
                    if not await self._persist_checkpoint():
                        raise PersistenceError("Could not persist the subagent waiting checkpoint")
                    await asyncio.wait([*pending.values(), stopped, input_ready], return_when=asyncio.FIRST_COMPLETED)
                    if self.abort_event.is_set():
                        raise AbortRequestedError("Abort requested while waiting for subagents.")
                    pending = active()
            finally:
                stopped.cancel()
                input_ready.cancel()
                await asyncio.gather(stopped, input_ready, return_exceptions=True)
        # Include workers that finished while the model was streaming its answer,
        # even if no worker remains active by the time this gate is reached.
        try:
            await workers.settle_before_final()
        except Exception as error:
            raise PersistenceError("Could not confirm subagent cancellation before completion.") from error
        reports = workers.completed()
        if not waited and not reports:
            return False
        for report in reports:
            self.messages.append(create_user_message("Background subagent completed: " + json.dumps(report, ensure_ascii=False), origin="subagent"))
        self.messages.append(create_user_message(
            "\n\n[Delegation completion guard]\nThe previous draft was provisional. All owned subagent tasks have now ended, "
            "and any newly returned results are included above. Continue the requested workflow and synthesize the actual results. "
            "Distinguish completed, crashed, cancelled and missing-output workers. Do not invent their output or claim that all succeeded. "
            "Do not relaunch or repeat completed work just to prepare the final answer.",
            is_meta=True, origin="delegation_completion"))
        self._sync_message_context()
        await self._record_loop_transition("delegation_completion_guard", turn=turn, event_callback=event_callback,
            waited=waited, report_count=len(reports))
        await self._emit_stream_event(event_callback, {"type": "subagents_waiting", "count": 0,
            "message": "子代理均已结束，正在汇总实际结果；失败或取消的任务会单独说明。"})
        await self._confirm_checkpoint()
        return True
