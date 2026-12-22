"""The engine's single authorized tool-execution path, shared by streaming and batch calls."""
import asyncio
import copy
import hashlib
import json
import os
from pydantic import ValidationError
from xuloom.context.tool_results import build_tool_result, serialize_tool_result
from xuloom.core.storage import artifact_directory
from xuloom.core.run_result import PersistenceError
from xuloom.protocols.dsml import ToolProtocolError
from xuloom.tools.function import _FunctionTool


def _human_turn(message):
    return (message.get("role") == "user" and message.get("_origin", "human") == "human"
        and not message.get("_is_meta") and not message.get("_is_tool_result"))


def _input_digest(tool_name, tool_inputs):
    return hashlib.sha256(json.dumps([tool_name, tool_inputs], sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def tool_identity(engine, tool_name, tool_inputs):
    turn_id = next((m.get("_uuid", "") for m in reversed(engine.messages) if _human_turn(m)), "")
    return turn_id, _input_digest(tool_name, tool_inputs)


def restore_tool_catalog(engine, metadata):
    names = metadata.get("activated_tools", [])
    if not isinstance(names, list) or any(not isinstance(name, str) for name in names):
        raise ValueError("Invalid activated tool checkpoint")
    promoted = engine.tool_context.pop("_promoted_tools", set())
    declared = engine.tool_context.get("role_declared_tools", ())
    for name in promoted.intersection(engine.activated_tools).difference(declared):
        tool = engine.available_tools.pop(name, None)
        if tool is not None:
            engine.latent_tools[name] = tool
    engine.activated_tools.clear()
    # Only the current role/host's eligible catalog can be activated. Stored
    # names are visibility, never authority or arbitrary import instructions.
    engine.activated_tools.update(name for name in names if name not in engine.available_tools)
    engine.activate_tools(names)


INTERRUPTED_RESULTS = "[Interrupted stream: already executed tool results; inspect before continuing, do not replay]\n"


RECOVERY_NOTICE = "Recovery checkpoint: completed results are saved; uncertain operations were NOT replayed. Inspect current state before any new mutation.\n"


def _saved_receipts(message):
    text = message.get("content")
    if not (message.get("_is_meta") and message.get("_origin") == "tool_recovery"
            and isinstance(text, str) and text.startswith(RECOVERY_NOTICE)):
        return ()
    try:
        payload = json.loads(text[len(RECOVERY_NOTICE):])
    except (ValueError, RecursionError):
        return ()
    rows = payload.get("saved_results") if isinstance(payload, dict) else None
    return rows if isinstance(rows, list) else ()


def _interrupted_receipts(message):
    """Read only the engine's own stream checkpoint, including pre-upgrade sessions."""
    text = message.get("content")
    if not (message.get("_is_meta") and message.get("_origin") == "stream_interrupted"
            and isinstance(text, str) and text.startswith(INTERRUPTED_RESULTS)):
        return ()
    try:
        results = json.loads(text[len(INTERRUPTED_RESULTS):])
    except (ValueError, RecursionError):
        return ()
    return results if isinstance(results, list) else ()


def reconcile_tool_results(engine, identities=None):
    """Repair missing result blocks only for the owning call. IDs can repeat across turns."""
    linked = _linked_receipts(engine, engine.messages, identities, repair=True)
    return [row for row in engine.recent_tool_activity
            if row.get("tool_result") and not row.get("compacted") and id(row) not in linked]


def _linked_receipts(engine, messages, identities=None, *, repair=False):
    """Match a receipt to its own turn and call. Archive scans never insert missing results."""
    from collections import Counter, defaultdict
    from xuloom.core.continuation import FIELD
    from xuloom.core.messages import create_tool_result_message

    recent = defaultdict(list)
    for row in engine.recent_tool_activity:
        if row.get("tool_result"):
            recent[row.get("tool_use_id")].append(row)
    calls = []
    counts = Counter()
    owner = ""
    by_source = {}
    linked = set()
    for index, message in enumerate(messages):
        content = message.get("content")
        if message.get("_source_assistant_uuid") and isinstance(content, list):
            by_source[message["_source_assistant_uuid"]] = message
        if _human_turn(message):
            owner = message.get("_uuid", "")
        if not repair and message.get("_origin") == "tool_recovery":
            for saved in _saved_receipts(message):
                if not isinstance(saved, dict) or not isinstance(saved.get("tool_use_id"), str):
                    continue
                for row in recent.get(saved["tool_use_id"], ()):
                    if (row.get("user_turn_id") == saved.get("user_turn_id")
                            and row.get("input_digest") == saved.get("input_digest")
                            and row["tool_result"] == saved.get("tool_result")):
                        linked.add(id(row))
        if identities is None and message.get("_origin") == "stream_interrupted":
            for result in _interrupted_receipts(message):
                if not isinstance(result, dict) or not isinstance(result.get("tool_use_id"), str):
                    continue
                for row in recent.get(result["tool_use_id"], ()):
                    if row.get("user_turn_id") == owner and row["tool_result"] == result:
                        linked.add(id(row))
        if message.get("role") == "assistant" and isinstance(content, list):
            blocks = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_use"
                      and (identities is None or b.get("id") in identities)]
            if blocks:
                counts.update(b.get("id") for b in blocks)
                calls.append((index, message, owner, blocks))

    # Reverse order keeps insertion points stable. Older transcripts lack source UUIDs.
    for index, message, owner, blocks in reversed(calls):
        source = message.get("_uuid")
        target = by_source.get(source)
        if target is None and index + 1 < len(messages):
            following = messages[index + 1]
            if following.get("_is_tool_result") and not following.get("_source_assistant_uuid"):
                target = following
        present = {r.get("tool_use_id") for r in target["content"] if isinstance(r, dict)} if target else set()
        recovered = []
        for block in blocks:
            tool_id = block.get("id")
            candidates = recent.get(tool_id, ())
            pending = engine.in_progress_tools.get(tool_id) if identities is None else None
            if not candidates and not pending:
                continue
            inputs = block.get("input") or {}
            if isinstance(inputs, dict) and FIELD in inputs:
                inputs = {k: v for k, v in inputs.items() if k != FIELD}
            digest = _input_digest(block.get("name"), inputs)

            def matches(row):
                if not row.get("user_turn_id") and counts[tool_id] > 1:
                    return False
                return (row.get("user_turn_id", owner) == owner and row.get("input_digest", digest) == digest)

            if not repair and tool_id not in present:
                continue
            rows = [row for row in candidates if matches(row)]
            if len(rows) == 1:
                linked.add(id(rows[0]))
            if tool_id in present:
                continue
            if len(rows) == 1:
                recovered.append(copy.deepcopy(rows[0]["tool_result"]))
            elif pending and matches(pending):
                if pending.get("phase") == "preparing":
                    detail = "Interrupted before dispatch. The tool was not executed."
                elif pending.get("read_only") is True:
                    detail = "Interrupted read-only call. No result was saved."
                else:
                    detail = "Interrupted during execution. Effects are uncertain; this operation was not replayed. Inspect existing state before requesting approval for a new attempt."
                recovered.append({"type": "tool_result", "tool_use_id": tool_id, "is_error": True, "content": detail})
            present.add(tool_id)
        if recovered:
            if target:
                target["content"].extend(recovered)
            else:
                messages.insert(index + 1, create_tool_result_message(recovered, source_assistant_uuid=source))
    return linked


def compacted_receipts(engine, history):
    """Keep replay protection without expanding archived output on resume."""
    linked = _linked_receipts(engine, history)
    return [{**row, "compacted": True} if id(row) in linked else row for row in engine.recent_tool_activity]


def restore_tool_activity(engine, metadata):
    from xuloom.core.messages import create_user_message
    activity = metadata.get("tool_activity", {})
    engine.in_progress_tools = copy.deepcopy(activity.get("in_progress", {}))
    for row in engine.in_progress_tools.values():
        if row.get("phase") == "executing":
            row["recovery_uncertain"] = True
    engine.recent_tool_activity = copy.deepcopy(activity.get("recent", []))
    missing = reconcile_tool_results(engine)
    if missing and metadata.get("last_compaction") and not activity.get("compaction_tracked"):
        from xuloom.core.steering import archived_histories
        for history in archived_histories(metadata, cwd=engine.session_cwd, session_id=engine.session_id):
            try:
                linked = _linked_receipts(engine, history)
            except (TypeError, ValueError, AttributeError, KeyError):
                # An unreadable legacy archive cannot prove delivery.
                continue
            for row in missing:
                if id(row) in linked:
                    row["compacted"] = True
            missing = [row for row in missing if not row.get("compacted")]
            if not missing:
                break
    unlinked = [{k: v for k, v in row.items() if k != "result_preview"} for row in missing]
    for key, row in list(engine.in_progress_tools.items()):
        if row.get("phase") == "preparing" or row.get("read_only") is True:
            del engine.in_progress_tools[key]
    uncertain = list(engine.in_progress_tools.values())
    if unlinked or uncertain:
        text = (RECOVERY_NOTICE +
            json.dumps({"saved_results": unlinked, "uncertain_operations": uncertain}, ensure_ascii=False))
        if not any(m.get("_is_meta") and m.get("_origin") == "tool_recovery" and m.get("content") == text for m in reversed(engine.messages)):
            engine.messages.append(create_user_message(text, is_meta=True, origin="tool_recovery"))


def _stop_pending(engine):
    cleanup = getattr(engine, "_abort_task", None)
    turn = engine.active_run_task
    return (cleanup is not None and (not cleanup.done() or cleanup.cancelled() or cleanup.exception() is not None)
            or engine.abort_event.is_set() and turn is not None and not turn.done())


async def _check_tool_writer(engine):
    # Parallel siblings can share the same preflight. Every actual publication
    # still checks the current file digest under the writer lease.
    manager = engine.session_manager
    if engine.agent_depth or not manager.owns_writer(engine.session_id) or not manager.large_session(engine.session_id):
        engine.require_writer()
        return
    session_id = engine.session_id
    check = getattr(engine, "_tool_writer_check", None)
    if check is None:
        loop = asyncio.get_running_loop()
        check = engine._tool_writer_check = loop.create_future()

        def verify():
            engine._tool_writer_check = None
            try:
                engine.require_writer()
            except Exception as error:
                check.set_result(error)
            else:
                check.set_result(None)

        loop.call_soon(verify)
    error = await asyncio.shield(check)
    if error is not None:
        raise error
    engine._assert_open()
    if engine.session_id != session_id or not manager.owns_writer(session_id):
        from xuloom.core.session_lock import SessionConflictError
        raise SessionConflictError("Session changed during tool preparation.")


async def execute_tool(self, tool_block, sys_print_callback=print, *, turn: int = 0, event_callback=None, result_callback=None):
    from xuloom.core.session_lock import SessionBusyError, SessionConflictError
    tool_id = self._tb_get(tool_block, "id", "")
    try:
        await _check_tool_writer(self)
    except (SessionBusyError, SessionConflictError) as error:
        return {"type": "tool_result", "tool_use_id": tool_id, "content": str(error), "is_error": True}
    prior = self.in_progress_tools.get(tool_id)
    if prior is not None and not prior.get("recovery_uncertain"):
        return {"type": "tool_result", "tool_use_id": tool_id, "is_error": True, "_not_executed": True,
            "content": "This tool call ID is already in progress. The duplicate was not executed."}
    try:
        return await _execute_tool(self, tool_block, sys_print_callback, turn=turn,
            event_callback=event_callback, result_callback=result_callback)
    except BaseException:
        # Hooks and approval can suspend before dispatch. Only an invoked handler can have effects.
        row = self.in_progress_tools.get(tool_id)
        if prior is None and row is not None:
            if row.get("phase") == "executing" and row.get("read_only") is not True:
                row["recovery_uncertain"] = True
            else:
                self.in_progress_tools.pop(tool_id, None)
        raise


def _checkpoint(engine, detail):
    try:
        if engine.persist_session_state():
            return
    except Exception as exc:
        raise PersistenceError(detail) from exc
    raise PersistenceError(detail + " " + (engine.session_manager.last_save_error or ""))


def _receipt_turn(engine, row):
    return (engine.tool_context.get("delegation") or {}).get("owner_turn_id") or row["user_turn_id"] or "host"


class _ReceiptStage:
    """Rollback the displayed results and summary counters together on a failed write."""

    def __init__(self, engine, rows):
        self.activity = engine.recent_tool_activity
        self.memory = engine.session_memory_manager.export_state()
        references = engine.artifact_tracker.references
        self.references = {turn: copy.deepcopy(references.get(turn))
                           for turn in {_receipt_turn(engine, row) for row in rows}}

    def rollback(self, engine):
        engine.recent_tool_activity = self.activity
        engine.tool_context["recent_tool_activity"] = self.activity
        engine.session_memory_manager.load_state(self.memory, cancel_pending=False)
        for turn, saved in self.references.items():
            if saved is None:
                engine.artifact_tracker.references.pop(turn, None)
            else:
                engine.artifact_tracker.references[turn] = saved
        engine.tool_context["artifact_tracker_state"] = engine.artifact_tracker.export_state()


def _stage_result(engine, row, raw_result):
    from xuloom.features.session_summary import record_receipt
    user_turn_id = row["user_turn_id"]
    # Keep every receipt in the active turn, including batches larger than the UI preview.
    current = [item for item in engine.recent_tool_activity if item.get("user_turn_id") == user_turn_id]
    older = [item for item in engine.recent_tool_activity if item.get("user_turn_id") != user_turn_id]
    engine.recent_tool_activity = [row] + current + older[:12]
    record_receipt(engine.artifact_tracker.references,
        turn_id=_receipt_turn(engine, row),
        agent_id=engine.agent_id, tool_name=row["tool_name"], tool_use_id=row["tool_use_id"],
        result=raw_result, status=row["status"])
    engine.session_memory_manager.record_tool_call()


async def _read_checkpoint(engine, row=None, raw_result=None):
    """Share a flush among ordinary reads ready in this event-loop tick."""
    loop = asyncio.get_running_loop()
    queue = getattr(engine, "_read_checkpoints", None)
    if queue is None:
        queue = engine._read_checkpoints = []
        loop.call_soon(_flush_read_checkpoints, engine, queue)
    waiter = loop.create_future()
    queue.append((waiter, row, raw_result))
    await waiter


def _flush_read_checkpoints(engine, queue):
    # Stage and publish in one synchronous section. No sibling can see an
    # uncommitted receipt, and cancelling one waiter cannot cancel the others.
    engine._read_checkpoints = None
    active = [item for item in queue if not item[0].cancelled()]
    if not active:
        return
    receipts = [(row, raw) for _, row, raw in active if row is not None]
    stage = None
    try:
        if receipts:
            stage = _ReceiptStage(engine, [row for row, _ in receipts])
            for row, raw in receipts:
                _stage_result(engine, row, raw)
                engine.in_progress_tools.pop(row["tool_use_id"])
            engine._sync_message_context()
        _checkpoint(engine, "Could not persist the read-only tool checkpoint.")
    except Exception as error:
        try:
            if stage is not None:
                stage.rollback(engine)
        finally:
            for waiter, _, _ in active:
                waiter.set_exception(PersistenceError(str(error)))
    else:
        for waiter, _, _ in active:
            waiter.set_result(None)


def _request_handlers_current(engine, view, name, inputs, declaration):
    """A hook or approval may change the catalog after a whole batch was parsed."""
    if view is None or name not in view.tools:
        return True  # Host operations have a separate native admission path.
    effective = engine._get_effective_tools()
    if effective.get(name) is not view.tools[name]:
        return False
    groups = []
    if isinstance(declaration, dict):
        groups.append(declaration.get("nodes"))
    if name == "tool_sequence":
        groups.append(inputs.get("steps"))
    for group in groups:
        for item in group if isinstance(group, list) else ():
            key = item.get("tool") if isinstance(item, dict) else None
            if isinstance(key, str) and (key not in view.tools or view.tools[key] is not effective.get(key)):
                return False
    return True


async def _execute_tool(self, tool_block, sys_print_callback, *, turn, event_callback, result_callback):
    tool_name = self._tb_get(tool_block, "name", "")
    requested_name = self._tb_get(tool_block, "requested_name", tool_name)
    literal = self._tb_get(tool_block, "_literal_input", False) or "__xuloom_continuation" in (self._tb_get(tool_block, "input", {}) or {})
    unavailable = self._tb_get(tool_block, "_unavailable", False)
    tool_id = self._tb_get(tool_block, "id", "")
    if (self.tool_context.get("review_scope") or self.tool_context.get("side_chat")) and tool_name not in self._get_effective_tools():
        reason = ("This tool is unavailable in a side conversation." if self.tool_context.get("side_chat")
                  else "This tool is outside the read-only review scope.")
        await self._emit_stream_event(event_callback, {"type": "tool_result", "tool_name": tool_name,
            "tool_use_id": tool_id, "result": reason, "is_error": True, "status": "error"})
        return {"type": "tool_result", "tool_use_id": tool_id, "content": reason, "is_error": True, "_not_executed": True}
    from xuloom.core.steering import pending, deferred_result
    if pending(self):
        receipt = {**deferred_result(tool_id), "_not_executed": True}
        await self._emit_stream_event(event_callback, {"type":"tool_result", "tool_name":tool_name,
            "tool_use_id":tool_id, "result":receipt['content'], "is_error":True, "status":"cancelled"})
        return receipt
    tool_inputs = copy.deepcopy(self._tb_get(tool_block, "input", {}) or {})
    from xuloom.core.continuation import FIELD, KEY, register, observe, current
    has_declaration = FIELD in tool_inputs
    declaration = tool_inputs.pop(FIELD, None)
    input_error = bool(self._tb_get(tool_block, "_argument_error", ""))
    input_code = "invalid_json_arguments" if input_error else "invalid_tool_input"
    command_receipt = None
    handler_invoked = False
    batch_read = False
    raw_result = None
    native_content = None
    native_errors = []
    status = "error"
    from xuloom.core.tool_feedback import scope
    view = self.tool_context.get("_wire_tools") if self._tb_get(tool_block, "type") == "tool_use" else None
    user_turn_id, digest = tool_identity(self, tool_name, tool_inputs)
    declaration_digest = _input_digest(FIELD, declaration) if has_declaration else None
    receipt_scope = scope(self)
    for row in self.recent_tool_activity:
        if user_turn_id and row.get("tool_use_id") == tool_id and row.get("user_turn_id") == user_turn_id and row.get("tool_result"):
            if unavailable or input_error or self._tb_get(tool_block, "_contract_error", ""):
                return {"type": "tool_result", "tool_use_id": tool_id, "is_error": True, "_not_executed": True,
                    "_input_error": True, "_input_error_code": "unavailable_tool" if unavailable else input_code,
                    "content": "Invalid call with an existing ID. No action was repeated. Inspect the original receipt."}
            if (row.get("input_digest") == digest and row.get("declaration_digest") == declaration_digest
                    and row.get("receipt_scope") == receipt_scope and tool_name in self._get_effective_tools()
                    and _request_handlers_current(self, view, tool_name, tool_inputs, declaration)):
                return {**copy.deepcopy(row["tool_result"]), "_cached": True}
            return {"type": "tool_result", "tool_use_id": tool_id, "is_error": True, "_not_executed": True,
                "content": "Tool call ID already has a durable result for different arguments or scope; it was not executed again."}
    if self.in_progress_tools.get(tool_id, {}).get("recovery_uncertain"):
        return {"type": "tool_result", "tool_use_id": tool_id, "is_error": True, "_not_executed": True,
            "content": "This interrupted tool call has uncertain effects and cannot be automatically replayed. Inspect existing state and request approval for a new attempt."}
    spill_recorder = self._build_spill_recorder(tool_name=tool_name, tool_use_id=tool_id)

    sys_print_callback(f"  [dim cyan]↳ calling {tool_name}[/dim cyan]")
    self._record_tool_start(tool_name, tool_id, tool_inputs)
    self.in_progress_tools[tool_id].update(requested_name=requested_name, user_turn_id=user_turn_id, input_digest=digest, phase="preparing")
    before_tool_decision = self.hook_manager.evaluate_before_tool_hooks({
        "tool_name": tool_name,
        "tool_use_id": tool_id,
        "tool_input": tool_inputs,
        "mode": self.get_mode(),
        "agent_id": self.agent_id,
        "agent_role": self.agent_role,
    })
    before_tool_prefix = ""
    if before_tool_decision.outputs:
        before_tool_prefix = "\n".join(
            f"[Hook:BeforeToolUse #{index}] {content}"
            for index, content in enumerate(before_tool_decision.outputs, start=1)
        )
        before_tool_prefix += "\n\n"
    tool_inputs = copy.deepcopy(before_tool_decision.updated_input)
    if before_tool_decision.behavior != "reject" and self.hook_manager.has_callbacks("BeforeToolUse"):
        # Python hooks fail closed: an exception rejects the call instead of running it unchecked.
        hooked = await self.hook_manager.run_callbacks("BeforeToolUse", self._hook_payload(
            "BeforeToolUse", tool_name=tool_name, tool_use_id=tool_id, tool_input=tool_inputs), fail_closed=True)
        if hooked.context:
            before_tool_prefix += "".join(f"[Hook:BeforeToolUse] {text}\n" for text in hooked.context) + "\n"
        if hooked.updated_input is not None:
            before_tool_decision.history = list(before_tool_decision.history or []) + [{
                "hook_index": "callback", "behavior": hooked.decision, "tool_name": tool_name, "tool_use_id": tool_id,
                "rendered": "", "input_changed": hooked.updated_input != tool_inputs, "updated_input": copy.deepcopy(hooked.updated_input)}]
            tool_inputs = copy.deepcopy(hooked.updated_input)
        if hooked.decision == "reject":
            before_tool_decision.behavior = "reject"
            before_tool_decision.reason = hooked.reason or f"Tool '{tool_name}' rejected by BeforeToolUse hook."
            before_tool_decision.history = list(before_tool_decision.history or []) + [{
                "hook_index": "callback", "behavior": "reject", "tool_name": tool_name, "tool_use_id": tool_id,
                "rendered": before_tool_decision.reason, "input_changed": False, "updated_input": None}]

    if before_tool_decision.history:
        await self._record_loop_transition(
            "before_tool_hook",
            turn=turn,
            event_callback=event_callback,
            tool_name=tool_name,
            tool_use_id=tool_id,
            behavior=before_tool_decision.behavior,
            hook_count=len(before_tool_decision.history),
            input_changed=any(item.get("input_changed") for item in before_tool_decision.history),
            reason=before_tool_decision.reason,
        )

    if unavailable or (tool_name not in self.available_tools and not self.tool_context.get("review_scope")):
        from xuloom.core.tool_names import correction
        input_error = True
        input_code = "unavailable_tool"
        res_text = serialize_tool_result(build_tool_result(ok=False,
            content=correction(self, requested_name),
            metadata={"code": input_code, "executed": False}, is_error=True))
    elif self._tb_get(tool_block, "_contract_error", ""):
        input_error = True
        res_text = serialize_tool_result(build_tool_result(ok=False, is_error=True,
            content=self._tb_get(tool_block, "_contract_error") + " This call was not executed. Correct only this call.",
            metadata={"code": input_code, "executed": False}))
    elif self._tb_get(tool_block, "_argument_error", ""):
        res_text = serialize_tool_result(build_tool_result(
            ok=False, content=(self._tb_get(tool_block, "_argument_error", "") +
                "\nThis call was not executed. Correct the arguments using the tool schema and resubmit only this call; do not repeat completed operations."),
            metadata={"tool_name": tool_name, "executed": False, "code": "invalid_json_arguments"}, is_error=True))
    elif not _request_handlers_current(self, view, tool_name, tool_inputs, declaration):
        res_text = serialize_tool_result(build_tool_result(ok=False, is_error=True,
            content="A declared tool changed before authorization. This call was not executed.",
            metadata={"executed": False, "code": "tool_scope_changed"}))
    elif (has_declaration or self._tb_get(tool_block, "_literal_input", False)) and tool_inputs != {key: value for key, value in self._tb_get(tool_block, "input", {}).items() if key != FIELD}:
        res_text = serialize_tool_result(build_tool_result(ok=False, is_error=True,
            content="A hook changed a literal sequence action. Return to the model before executing it.",
            metadata={"executed": False, "code": "literal_action_changed"}))
    elif before_tool_decision.behavior == "reject":
        res_text = serialize_tool_result(
            build_tool_result(
                ok=False,
                content=before_tool_decision.reason or f"Tool '{tool_name}' rejected by BeforeToolUse hook.",
                metadata={
                    "tool_name": tool_name,
                    "tool_use_id": tool_id,
                    "hook_behavior": before_tool_decision.behavior,
                    "hook_count": len(before_tool_decision.history or []),
                    "hook_updated_input": tool_inputs,
                },
                is_error=True,
            ),
            artifact_dir=str(artifact_directory(self.session_cwd) / self.session_id),
            spill_recorder=spill_recorder,
        )
    else:
        effective_tools = {}
        try:
            effective_tools = self._get_effective_tools()
            if tool_name not in effective_tools:
                raise KeyError(f"Tool '{tool_name}' is not available in current mode.")
            handler = effective_tools[tool_name]
            from xuloom.core.tool_catalog import CORE_TOOLS
            if tool_name in getattr(self, 'builtin_tool_names', ()) and tool_name not in CORE_TOOLS:
                self.activated_tools.add(tool_name)
            confinement = self.execution_sandbox
            if tool_name != "review_git" or not self.tool_context.get("review_scope"):
                confinement.check_tool(tool_name)
            normalized_input = tool_inputs
            if hasattr(handler, "input_schema"):
                validated_input = handler.input_schema(**tool_inputs)
                normalized_input = validated_input.model_dump()
                if literal and normalized_input.get("action") != tool_inputs.get("action", normalized_input.get("action")):
                    raise ToolProtocolError("A literal action must use its exact declared operation; it was not executed.")
                tool_inputs = validated_input.model_dump(exclude_unset=True)
            prepare_input = getattr(handler, "prepare_input", None)
            if callable(prepare_input):
                # Permissions inspect exactly the paths that will execute.
                normalized_input = prepare_input(normalized_input)
                tool_inputs = prepare_input(tool_inputs)
            validate_input = getattr(handler, "validate_input", None)
            validation_error = validate_input(**normalized_input) if callable(validate_input) else None
            if isinstance(validation_error, str) and validation_error.strip():
                raise ToolProtocolError(validation_error)
            if has_declaration and not self.tool_context.get("review_scope"):
                register(self, tool_block, declaration)
            # Hooks and permission checks can suspend while a concurrent mutation loses its receipt.
            for _ in range(2):
                uncertain_operations = {key: row for key, row in self.in_progress_tools.items()
                                        if row.get("recovery_uncertain")}
                permission = await self.permission_manager.authorize(
                    handler,
                    tool_inputs,
                    context={
                        "turn": turn,
                        "tool_use_id": tool_id,
                        "agent_id": self.agent_id,
                        "agent_role": self.agent_role,
                        "recovery_uncertain": bool(uncertain_operations),
                        **({"side_chat": True} if self.tool_context.get("side_chat") else {}),
                        "delegated_authority_required": bool(self.tool_context.get("delegation", {}).get("authority_required")),
                    },
                )
                if permission.behavior != "allow":
                    break
                read_only = self.permission_manager._is_read_only(handler, tool_inputs)
                if read_only or not any(row.get("recovery_uncertain") and uncertain_operations.get(key) is not row
                           for key, row in self.in_progress_tools.items()):
                    break
            else:
                from xuloom.security.permissions import PermissionDecision
                permission = PermissionDecision("deny", "Another operation became uncertain during reapproval. "
                    "Inspect current state before retrying. This action did not run.", source="recovery_changed")
            graph = self.tool_context.get(KEY)
            needs_guard = self._tb_get(tool_block, "_continuation_guard", None) or (has_declaration and graph and graph.get("id") == tool_id)
            if needs_guard and (not graph or graph.get("status") != "active" or not current(self, graph, tool_name)):
                from xuloom.security.permissions import PermissionDecision
                permission = PermissionDecision("deny", "The continuation input, tool or execution scope changed; no action was executed.", source="continuation_scope_changed")
            expected_scope = self._tb_get(tool_block, "_literal_scope", None)
            if permission.behavior == "allow" and expected_scope is not None:
                from xuloom.tools.tool_sequence import sequence_current
                if not sequence_current(self, expected_scope, tool_name, self._tb_get(tool_block, "_literal_contract", None)):
                    from xuloom.security.permissions import PermissionDecision
                    permission = PermissionDecision("deny", "New input or execution scope changed while authorizing this sequence. The action was not executed.", source="sequence_scope_changed")
            batch_read = (permission.behavior == "allow" and read_only and not literal
                          and not needs_guard and expected_scope is None and not graph
                          and self._is_concurrency_safe(tool_name, tool_inputs)
                          and not _stop_pending(self) and not pending(self))
            if batch_read:
                self.in_progress_tools[tool_id].update(phase="executing", read_only=True,
                    execution_digest=_input_digest(tool_name, tool_inputs))
                await _read_checkpoint(self)
                # Stop and steering may have arrived while waiting for the shared flush.
            if permission.behavior != "allow":
                await self._record_loop_transition(
                    "permission_denied",
                    turn=turn,
                    event_callback=event_callback,
                    tool_name=tool_name,
                    tool_use_id=tool_id,
                    source=permission.source,
                    reason=permission.reason,
                    denial_count=(permission.metadata or {}).get("denial_count_after"),
                )
                res_text = serialize_tool_result(
                    build_tool_result(
                        ok=False,
                        content=(
                            permission.reason
                            or f"Permission denied for tool '{tool_name}'."
                        ),
                        metadata={
                            "tool_name": tool_name,
                            "tool_use_id": tool_id,
                            "permission_behavior": permission.behavior,
                            "permission_source": permission.source,
                            **dict(permission.metadata or {}),
                        },
                        is_error=True,
                    ),
                    artifact_dir=str(artifact_directory(self.session_cwd) / self.session_id),
                    spill_recorder=spill_recorder,
                )
            elif (self._get_effective_tools().get(tool_name) is not handler
                    or not _request_handlers_current(self, view, tool_name, tool_inputs, declaration)):
                res_text = serialize_tool_result(build_tool_result(ok=False, is_error=True,
                    content="The authorized tool or its scope changed during approval. This call was not executed.",
                    metadata={"executed": False, "code": "tool_scope_changed"}))
            elif _stop_pending(self):
                res_text = serialize_tool_result(build_tool_result(ok=False, is_error=True,
                    content="Tool cancelled before execution; no operation was started.",
                    metadata={"executed": False, "code": "cancelled"}))
            elif pending(self):
                res_text = serialize_tool_result(build_tool_result(ok=False, is_error=True,
                    content=deferred_result(tool_id)['content'], metadata={'executed':False,'code':'user_input_pending'}))
            else:
                if not batch_read:
                    self.in_progress_tools[tool_id].update(phase="executing", read_only=read_only,
                        execution_digest=_input_digest(tool_name, tool_inputs))
                    try:
                        _checkpoint(self, "Could not persist execution intent; tool was not executed.")
                    except PersistenceError:
                        self.in_progress_tools.pop(tool_id, None)
                        raise
                handler_invoked = True
                from xuloom.security.execution import FILE_TOOLS
                if tool_name in {'ultra_answer','ultra_prepare'}:
                    from xuloom.agents.ultra_execution import execute
                    raw_result = await execute(self, tool_name, tool_inputs, turn=turn,
                        event_callback=event_callback, sys_print_callback=sys_print_callback)
                elif tool_name == "tool_sequence":
                    from xuloom.tools.tool_sequence import execute_sequence
                    raw_result = await execute_sequence(self, tool_id, **tool_inputs, turn=turn,
                        event_callback=event_callback, sys_print_callback=sys_print_callback)
                elif confinement.enabled and tool_name in FILE_TOOLS:
                    raw_result = await confinement.tool(tool_name, tool_inputs, self.tool_context)
                elif isinstance(handler, _FunctionTool):
                    # Re-validating a recursive dump loses aliases and reapplies validators.
                    # Keep authorization and the receipt digest on the serialized inputs.
                    raw_result = await handler._invoke_validated(validated_input)
                else:
                    raw_result = await handler(**tool_inputs)
                from xuloom.core.model_inputs import filter_tool_media
                raw_result = filter_tool_media(raw_result, self._input_contract(self.tool_context.get("request_model", self.primary_model)))
                from xuloom.context.tool_results import native_tool_content
                native_content = native_tool_content(raw_result, errors=native_errors,
                    artifact_dir=str(artifact_directory(self.session_cwd) / self.session_id), spill_recorder=spill_recorder)
                command_failed = None
                serialized_result = raw_result
                if tool_name == "command_tool" and isinstance(raw_result, str):
                    command_receipt = json.loads(raw_result)
                    if isinstance(command_receipt, dict):
                        command_failed = command_receipt.get("status") in {
                            "error", "failed", "cancelled", "interrupted", "timed_out", "output_limit", "storage_error", "output_incomplete"}
                        if len(raw_result) > 5000:
                            # The full control receipt stays in the normal archive;
                            # its error must not disappear behind the head preview.
                            metadata = {key: command_receipt[key] for key in ("id", "status", "exit_code", "executed", "shell_syntax_hint",
                                "wait_interrupted", "recovery_hint", "cleanup_error", "same_failure_count", "output_complete") if key in command_receipt}
                            tails = [label + ": " + block["text"][-600:]
                                for label, block in (("stderr", command_receipt.get("stderr") or {}),
                                                     ("stdout", command_receipt.get("stdout_tail") or {})) if block.get("text")]
                            diagnostic = (command_receipt.get("error") or {}).get("message") or command_receipt.get("output_error")
                            if not diagnostic and command_failed:
                                diagnostic = (command_receipt.get("output") or {}).get("text")
                            if tails:
                                metadata["diagnostic_tail"] = "\n".join(tails)
                            elif diagnostic:
                                metadata["diagnostic_tail"] = str(diagnostic)[-600:]
                            serialized_result = build_tool_result(ok=not command_failed, is_error=command_failed,
                                content=raw_result, metadata=metadata)
                from xuloom.core.tool_names import current as current_view
                res_text = serialize_tool_result(
                    "\n".join(part["text"] for part in native_content if part.get("type") == "text") + "\n[Media blocks retained in tool receipt.]" if native_content is not None else serialized_result,
                    spill_threshold_chars=tool_inputs.get("max_chars", 100000) if tool_name == "skill_tool" else 5000,
                    artifact_dir=str(artifact_directory(self.session_cwd) / self.session_id),
                    spill_recorder=spill_recorder,
                    reader=current_view(self).names.get("file_read_tool", "an authorized file reader"),
                )
                if isinstance(raw_result, dict) and {"ok", "is_error"}.issubset(raw_result):
                    failed = not raw_result["ok"] or raw_result["is_error"] or res_text.startswith("Status: error")
                else:
                    # Legacy string tools use a leading error marker; ordinary result text is not a status protocol.
                    failed = str(res_text).lstrip().startswith(("Permission denied", "Error:", "Error reading file:",
                        "Sub-agent spawn denied:", "Status: error", "Tool Exception Caught"))
                    if isinstance(raw_result, list):
                        failed = any(isinstance(block, dict) and block.get("type") == "text" and block.get("text", "").startswith("Error:") for block in raw_result)
                if command_failed is not None:
                    failed = command_failed or res_text.startswith("Status: error")
                status = "error" if failed or native_errors else "ok"
        except asyncio.CancelledError:
            # The outer execution boundary reconciles the intent on every exceptional exit.
            self._emit_tool_activity("tool_result", tool_name, tool_id, result="操作已取消。", is_error=True, status="cancelled")
            raise
        except (ValidationError, ToolProtocolError) as e:
            detail = json.dumps(e.errors(include_input=False, include_url=False, include_context=False), ensure_ascii=False, default=str) if isinstance(e, ValidationError) else str(e)
            if handler_invoked:
                res_text = "Tool Exception Caught: " + detail + "\nExecution may have begun. Inspect the existing operation and its durable result before retrying; do not blindly repeat it."
            else:
                input_error = True
                errors = e.errors(include_input=False, include_url=False, include_context=False) if isinstance(e, ValidationError) else []
                hint_builder = getattr(effective_tools.get(tool_name), "input_error_hint", None)
                hint = str(hint_builder() or "").strip() if callable(hint_builder) else ""
                res_text = serialize_tool_result(build_tool_result(ok=False,
                    content="Invalid tool input: " + detail + "\nCorrect the parameters using the tool schema. This call was not executed; do not repeat completed operations." + ("\n" + hint if hint else ""),
                    metadata={"code": "invalid_tool_input", "tool_name": tool_name, "executed": False,
                        **({"validation_errors": errors} if errors else {})}, is_error=True))
        except PersistenceError:
            raise
        except Exception as e:
            res_text = serialize_tool_result(build_tool_result(ok=False,
                content=f"Tool Exception Caught: {str(e)}" + (
                    "\nExecution may have begun. Inspect existing state and saved results before retrying; do not blindly repeat the operation."
                    if handler_invoked else "\nThe handler was not invoked."),
                metadata={"code": "tool_execution_error", "handler_invoked": handler_invoked,
                    "effects": "uncertain" if handler_invoked else "none"}, is_error=True))

    if before_tool_prefix:
        res_text = before_tool_prefix + str(res_text)
        if native_content is not None:
            native_content.insert(0, {"type": "text", "text": before_tool_prefix})

    extra_context = self.tool_context.get("tool_result_context")
    if callable(extra_context):
        extra_context = extra_context()
        if extra_context:
            res_text = str(res_text) + extra_context
            if native_content is not None: native_content.append({"type":"text","text":extra_context})
    receipt = {"type": "tool_result", "tool_use_id": tool_id, "content": native_content if native_content is not None else res_text,
               "is_error": status == "error", **({"_input_error": True, "_input_error_code": input_code} if input_error else {}),
               **({"_not_executed": True} if not handler_invoked else {})}
    from xuloom.context.tool_media import archive_images, artifact_owner
    media_owner = artifact_owner(self.tool_context)
    media = archive_images(native_content, artifact_directory(self.session_cwd) / media_owner,
        name=os.path.basename(str(tool_inputs.get("file_path") or tool_inputs.get("path") or ""))) if native_content is not None else []
    from xuloom.agents.progress import observation_fields
    observation = observation_fields(self, tool_name, tool_inputs, raw_result, status) if handler_invoked else {}
    result_row = {"requested_name": requested_name, "tool_name": tool_name, "tool_use_id": tool_id, "status": status,
        "result_preview": str(res_text)[:280], "tool_result": receipt, "user_turn_id": user_turn_id, "input_digest": digest, "media": media, **observation}
    result_row["receipt_scope"] = receipt_scope
    if has_declaration:
        result_row["declaration_digest"] = declaration_digest
    if handler_invoked and tool_name == "command_tool" and isinstance(command_receipt, dict):
        result_row["command_status"] = {key: command_receipt[key] for key in ("id", "status", "exit_code") if key in command_receipt}
    if batch_read and not self.tool_context.get(KEY):
        await _read_checkpoint(self, result_row, raw_result)
    else:
        stage = _ReceiptStage(self, [result_row])
        _stage_result(self, result_row, raw_result)
        node_id = observe(self, tool_id, raw_result, receipt)
        intent = self.in_progress_tools.pop(tool_id)
        # Approval for another operation cannot resolve a previous interruption.
        # A successful, separately authorized retry closes only its matching intent.
        retired = {}
        if status == "ok" and handler_invoked and not intent["read_only"]:
            matches = [row for row in uncertain_operations.values() if row.get("tool_name") == tool_name
                and row.get("input_digest") == digest and row.get("execution_digest", digest) == intent["execution_digest"]
                and self.in_progress_tools.get(row["tool_use_id"]) is row]
            if len(matches) == 1:
                old = matches[0]
                old_id = old["tool_use_id"]
                retired[old_id] = self.in_progress_tools.pop(old_id)
                detail = "The original call was interrupted. A separate retry succeeded. Do not replay this call."
                self.recent_tool_activity.append({"tool_name": tool_name, "tool_use_id": old_id,
                    "user_turn_id": old.get("user_turn_id"), "input_digest": digest, "status": "cancelled",
                    "result_preview": detail,
                    "tool_result": {"type": "tool_result", "tool_use_id": old_id, "is_error": True, "content": detail}})
        self._sync_message_context()
        try:
            _checkpoint(self, "Tool may have executed but its result could not be persisted; do not replay it automatically."
                if handler_invoked else "Tool was not executed and its error could not be persisted.")
        except PersistenceError:
            stage.rollback(self)
            self.in_progress_tools.update(retired)
            if handler_invoked and not intent["read_only"]:
                intent["recovery_uncertain"] = True
                self.in_progress_tools[tool_id] = intent
            if node_id is not None:
                graph = self.tool_context[KEY]
                graph["states"][node_id] = "failed"
                graph["receipts"].pop(node_id, None)
                graph["observations"].pop(node_id, None)
                graph.update(status="deferred", reason="receipt_not_saved")
            self._sync_message_context()
            raise
    self.attachment_collector.track_tool_use(tool_name)
    self._emit_tool_activity("tool_result", tool_name, tool_id, result=str(res_text)[:16000], is_error=receipt["is_error"], status=status, media=media)
    sys_print_callback(f"    [dim]{tool_name} -> {status}[/dim]")
    if callable(result_callback) and not receipt["is_error"]:
        result_callback(copy.deepcopy(raw_result))
    if self.hook_manager.has_callbacks("AfterToolUse") or self.hook_manager.has_configured("AfterToolUse"):
        await self._dispatch_hook("AfterToolUse", self._hook_payload(
            "AfterToolUse", tool_name=tool_name, tool_use_id=tool_id, tool_input=copy.deepcopy(tool_inputs),
            status=status, is_error=receipt["is_error"], result_preview=str(res_text)[:4000]))
    return receipt


async def execute_tool_batches(self, tool_calls, sys_print_callback=print, *, turn: int = 0, event_callback=None):
    results = []
    batches = self._partition_tool_batches(tool_calls)
    semaphore = asyncio.Semaphore(self.MAX_TOOL_CONCURRENCY)

    for batch in batches:
        blocks = batch["blocks"]
        if batch["is_concurrency_safe"]:
            sys_print_callback(
                f"[bold dim yellow]❯ Executing {len(blocks)} concurrency-safe tool call(s) in parallel "
                f"(max concurrency={self.MAX_TOOL_CONCURRENCY})...[/bold dim yellow]"
            )
            sibling_cancel = asyncio.Event()

            async def _run_with_sibling_cancel(tc):
                async with semaphore:
                    if sibling_cancel.is_set():
                        tool_id = self._tb_get(tc, "id", "")
                        tool_name = self._tb_get(tc, "name", "")
                        return {
                            "type": "tool_result",
                            "tool_use_id": tool_id,
                            "content": f"Cancelled: sibling tool in batch failed ({tool_name}).",
                            "is_error": True,
                        }
                    res = await self._execute_tool_wrapper(
                        tc, sys_print_callback, turn=turn, event_callback=event_callback,
                    )
                    if res.get("is_error") and self._tb_get(tc, "name", "") in self.SIBLING_CANCEL_TOOLS:
                        sibling_cancel.set()
                    return res

            tasks = [asyncio.create_task(_run_with_sibling_cancel(tc)) for tc in blocks]
            try:
                batch_results = await asyncio.gather(*tasks)
            except BaseException:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
            results.extend(batch_results)
        else:
            sys_print_callback(
                f"[bold dim yellow]❯ Executing {len(blocks)} mutating/high-risk tool call(s) serially...[/bold dim yellow]"
            )
            for tool_block in blocks:
                results.append(
                    await self._execute_tool_wrapper(
                        tool_block,
                        sys_print_callback,
                        turn=turn,
                        event_callback=event_callback,
                    )
                )

    return results
