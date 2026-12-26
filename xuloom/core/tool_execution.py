"""The engine's single authorized tool-execution path, shared by streaming and batch calls."""
import asyncio
import copy
import hashlib
import json
import os
from pydantic import ValidationError
from xuloom.context.tool_results import build_tool_result, serialize_tool_result
from xuloom.core.storage import artifact_directory
from xuloom.core import tool_publication as publication
from xuloom.core.runtime_policy import policy_for
from xuloom.tools.result import ToolResult
from xuloom.observability.metrics import tool_started
from xuloom.core.receipt_store import ReceiptList, candidates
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


def _share_result_text(block, result):
    """Cold loads decode message and receipt separately. Share immutable text only."""
    value = block.get("content")
    saved = result.get("content")
    if type(value) is str and type(saved) is str and value == saved:
        block["content"] = saved
    elif isinstance(value, list) and isinstance(saved, list):
        for current, previous in zip(value, saved):
            if not isinstance(current, dict) or not isinstance(previous, dict):
                continue
            for node, mirror, key in ((current, previous, "text"), (current.get("source"), previous.get("source"), "data")):
                if isinstance(node, dict) and isinstance(mirror, dict) and type(node.get(key)) is str:
                    if type(mirror.get(key)) is str and node[key] == mirror[key]:
                        node[key] = mirror[key]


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
    counts: Counter[str | None] = Counter()
    owner = ""
    batch = None
    by_source: dict[str, int] = {}
    targets = {}
    present_by_batch: defaultdict[int, dict[str | None, dict | None]] = defaultdict(dict)
    linked = set()
    for index, message in enumerate(messages):
        content = message.get("content")
        if _human_turn(message):
            owner = message.get("_uuid", "")
            batch = None
            by_source.clear()
        elif message.get("role") == "assistant":
            batch = index
            if message.get("_uuid"):
                by_source[message["_uuid"]] = index
        elif batch is not None and isinstance(content, list):
            source = message.get("_source_assistant_uuid")
            # Explicit sources can interleave. Legacy results follow the nearest batch.
            origin = by_source.get(source) if source else None
            if not source and message.get("_is_tool_result") and (batch + 1 == index or batch in targets):
                origin = batch
            if origin is not None:
                targets[origin] = message
                for result in content:
                    if isinstance(result, dict) and result.get("type") == "tool_result":
                        present_by_batch[origin].setdefault(result.get("tool_use_id"), result)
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
        target = targets.get(index)
        present = present_by_batch[index]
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
                if repair and len(rows) == 1 and present[tool_id] is not None:
                    _share_result_text(present[tool_id], rows[0]["tool_result"])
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
                started = pending.get("phase") != "preparing"
                uncertain = started and pending.get("read_only") is not True
                recovered.append({"type": "tool_result", "tool_use_id": tool_id, "is_error": True, "content": detail,
                    "execution_status": "uncertain" if uncertain else "interrupted" if started else "not_executed",
                    "execution_started": started, "delivery_status": "delivered",
                    "error_code": "uncertain_execution" if uncertain else "interrupted_execution",
                    **({} if started else {"_not_executed": True})})
            present[tool_id] = None
        if recovered:
            if target:
                target["content"].extend(recovered)
            else:
                messages.insert(index + 1, create_tool_result_message(recovered, source_assistant_uuid=source))
    return linked


def compacted_receipts(engine, history):
    """Keep replay protection without expanding archived output on resume."""
    linked = _linked_receipts(engine, history)
    return ReceiptList({**row, "compacted": True} if id(row) in linked else row for row in engine.recent_tool_activity)


def _restore_edited_intents(engine):
    """Recognize edits made by legacy desktops only with a matching revision backup."""
    present = {m.get("_uuid") for m in engine.messages if _human_turn(m)}
    missing = {r["user_turn_id"] for r in engine.in_progress_tools.values()
               if r.get("recovery_uncertain") and not r.get("edited_turn")
               and r.get("user_turn_id") and r["user_turn_id"] not in present}
    if not missing:
        return
    from xuloom.core.storage import history_root
    directory = history_root(engine.session_cwd) / "tool-results" / engine.session_id / "revisions"
    for path in directory.glob("*.json"):
        try:
            if path.stat().st_size > 32 * 1024 * 1024:
                continue
            prior = json.loads(path.read_text(encoding="utf-8"))["messages"]
            owner = next(m.get("_uuid") for m in reversed(prior) if _human_turn(m))
        except (OSError, ValueError, TypeError, KeyError, AttributeError, StopIteration):
            continue
        if owner in missing:
            for row in engine.in_progress_tools.values():
                if row.get("user_turn_id") == owner:
                    row["edited_turn"] = True
            missing.remove(owner)
            if not missing:
                break


def restore_tool_activity(engine, metadata):
    from xuloom.core.messages import create_user_message
    activity = metadata.get("tool_activity", {})
    engine.in_progress_tools = copy.deepcopy(activity.get("in_progress", {}))
    for row in engine.in_progress_tools.values():
        if row.get("phase") == "executing":
            row["recovery_uncertain"] = True
    rows = []
    for row in activity.get("recent", []):
        result = row.get("tool_result")
        identity = row.get("tool_use_id")
        if result and (not isinstance(result, dict) or result.get("tool_use_id", identity) != identity):
            # Keep the reservation even when a damaged nested result is unusable.
            detail = "Saved receipt does not match this call. Effects are uncertain. Inspect state; do not replay."
            fields = {"execution_status": "uncertain", "execution_started": True,
                      "delivery_status": "failed", "error_code": "uncertain_execution"}
            row = {**row, **fields, "result_preview": detail, "status": "error",
                   "tool_result": {**fields, "tool_use_id": identity, "type": "tool_result",
                                   "is_error": True, "_not_executed": True, "content": detail}}
        rows.append(row)
    _restore_edited_intents(engine)
    engine.recent_tool_activity = ReceiptList(rows)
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


def _rejection(tool_id, code, content):
    return {"type": "tool_result", "tool_use_id": tool_id, "is_error": True,
            "_not_executed": True, "execution_started": False, "execution_status": "not_executed",
            "delivery_status": "delivered", "error_code": code, "content": content}


def _same_scalar_inputs(original, inputs):
    # Python numeric equality alone conflates 1, True, 1.0, and signed zero.
    # Reuse only when the original serialized representation cannot differ.
    return (len(original) == len(inputs) and all(
        type(value) in (str, int, bool, type(None)) and key in original
        and type(original[key]) is type(value) and original[key] == value
        for key, value in inputs.items()))


async def execute_tool(self, tool_block, sys_print_callback=print, *, turn: int = 0, event_callback=None, result_callback=None):
    from xuloom.core.session_lock import SessionBusyError, SessionConflictError
    tool_id = self._tb_get(tool_block, "id", "")
    try:
        await publication.wait_publication(self)
        await _check_tool_writer(self)
    except (SessionBusyError, SessionConflictError) as error:
        return _rejection(tool_id, "session_busy" if isinstance(error, SessionBusyError) else "session_conflict", str(error))
    prior = self.in_progress_tools.get(tool_id)
    if prior is not None and not prior.get("recovery_uncertain"):
        return _rejection(tool_id, "duplicate_call", "This tool call ID is already in progress. The duplicate was not executed.")
    try:
        return await _execute_tool(self, tool_block, sys_print_callback, turn=turn,
            event_callback=event_callback, result_callback=result_callback)
    except BaseException as error:
        # Hooks and approval can suspend before dispatch. Only an invoked handler can have effects.
        row = self.in_progress_tools.get(tool_id)
        if prior is None and row is not None:
            if row.get("phase") == "executing" and row.get("read_only") is not True:
                row["recovery_uncertain"] = True
            else:
                self.in_progress_tools.pop(tool_id, None)
        if isinstance(error, publication.ToolPersistenceError):
            self._emit_tool_activity("tool_result", self._tb_get(tool_block, "name", ""), tool_id,
                result=str(error), is_error=True, status="error", execution_started=error.execution_started,
                execution_status=error.execution_status, error_code=error.error_code, delivery_status="failed",
                delivery_error=error.error_code)
        raise


def _receipt_turn(engine, row):
    return (engine.tool_context.get("delegation") or {}).get("owner_turn_id") or row["user_turn_id"] or "host"


class _ReceiptStage:
    """Rollback the displayed results and summary counters together on a failed write."""

    def __init__(self, engine, rows):
        self.activity = engine.recent_tool_activity
        if isinstance(self.activity, ReceiptList):
            self.activity._prepare()
        self.count = len(self.activity)
        self.first = self.activity[0] if self.count else None
        self.memory = engine.session_memory_manager.export_state()
        references = engine.artifact_tracker.references
        self.references = {turn: copy.deepcopy(references.get(turn))
                           for turn in {_receipt_turn(engine, row) for row in rows}}

    def rollback(self, engine):
        # Only the side-effect path may append a retired intent at the tail.
        # Roll back both ends without copying the entire turn on each success.
        if isinstance(self.activity, ReceiptList) and len(self.activity) != self.count:
            head = next((i for i, row in enumerate(self.activity) if row is self.first), 0)
            self.activity[:] = self.activity[head:head + self.count]
        engine.recent_tool_activity = self.activity
        engine.session_memory_manager.load_state(self.memory, cancel_pending=False)
        for turn, saved in self.references.items():
            if saved is None:
                engine.artifact_tracker.references.pop(turn, None)
            else:
                engine.artifact_tracker.references[turn] = saved


def _stage_result(engine, row, raw_result):
    from xuloom.features.session_summary import record_receipt
    activity = engine.recent_tool_activity
    if not isinstance(activity, ReceiptList):
        activity = ReceiptList(activity)
    receipt = row.get("tool_result") or {}
    fields = ("execution_status", "execution_started", "delivery_status", "delivery_error", "error_code")
    row.update({k: receipt[k] for k in fields if k in receipt})
    engine.recent_tool_activity = activity.record(row, policy_for(engine).prior_turn_receipts)
    record_receipt(engine.artifact_tracker.references,
        turn_id=_receipt_turn(engine, row),
        agent_id=engine.agent_id, tool_name=row["tool_name"], tool_use_id=row["tool_use_id"],
        result=raw_result, status=receipt.get("execution_status") or row["status"])
    engine.session_memory_manager.record_tool_call()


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


async def _deliver(engine, raw, name, arguments, recorder, read_only):
    """Once a mutation has returned, settle its delivery before propagating a stop."""
    from dataclasses import replace
    from xuloom.context.tool_media import artifact_owner
    from xuloom.context.tool_results import Delivery, deliver_tool_result
    from xuloom.core.tool_names import current
    from xuloom.tools.result import normalize_result

    cancelled = False
    try:
        root = artifact_directory(engine.session_cwd)
        delivery = deliver_tool_result(raw, tool_name=name,
            inputs=engine._input_contract(engine.tool_context.get("request_model", engine.primary_model)),
            artifact_dir=str(root / engine.session_id), media_dir=root / artifact_owner(engine.tool_context),
            media_name=os.path.basename(str(arguments.get("file_path") or arguments.get("path") or "")),
            spill_threshold_chars=(arguments.get("max_chars", 100000) if name == "skill_tool"
                                   else policy_for(engine).spill_threshold_chars),
            spill_recorder=recorder,
            reader=lambda: current(engine).names.get("file_read_tool", "an authorized file reader"))
        if read_only:
            return await delivery, False
        task = asyncio.create_task(delivery)
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        return task.result(), cancelled
    except Exception:
        # A formatter/archiver failure cannot change execution or trigger another mutation.
        result = replace(normalize_result(raw), delivery_status="failed", metadata={})
        text = (f"Tool execution status: {result.execution_status}. Result delivery failed. "
                "Inspect existing effects before continuing; do not repeat the operation automatically.")
        return Delivery(result, None, text, None, [], None, "artifact_delivery_failure"), cancelled


async def _prepare_hooks(self, tool_name, tool_id, tool_inputs, turn, event_callback):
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
    # The hook manager owns the defensive copy, including on its empty path.
    tool_inputs = before_tool_decision.updated_input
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

    return before_tool_decision, tool_inputs, before_tool_prefix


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
            "tool_use_id": tool_id, "result": reason, "is_error": True, "status": "error",
            "execution_status": "not_executed", "execution_started": False, "delivery_status": "delivered",
            "error_code": "permission_denied"})
        return _rejection(tool_id, "permission_denied", reason)
    from xuloom.core.steering import pending, deferred_result
    if pending(self):
        receipt = {**deferred_result(tool_id), "_not_executed": True, "execution_started": False,
                   "execution_status": "not_executed", "delivery_status": "delivered", "error_code": "user_input_pending"}
        await self._emit_stream_event(event_callback, {"type":"tool_result", "tool_name":tool_name,
            "tool_use_id":tool_id, "result":receipt['content'], "is_error":True, "status":"cancelled",
            "execution_status":"not_executed", "delivery_status":"delivered", "execution_started":False,
            "error_code":"user_input_pending"})
        return receipt
    tool_inputs = copy.deepcopy(self._tb_get(tool_block, "input", {}) or {})
    from xuloom.core.continuation import FIELD, KEY, register, current
    has_declaration = FIELD in tool_inputs
    declaration = tool_inputs.pop(FIELD, None)
    input_error = bool(self._tb_get(tool_block, "_argument_error", ""))
    input_code = "invalid_json_arguments" if input_error else "invalid_tool_input"
    command_receipt = None
    handler_invoked = False
    batch_read = False
    raw_result = None
    native_content = None
    media = []
    delivery_error = None
    outcome = None
    error_code = None
    cancelled_during_delivery = False
    read_only = False
    status = "error"
    from xuloom.core.tool_feedback import scope
    view = self.tool_context.get("_wire_tools") if self._tb_get(tool_block, "type") == "tool_use" else None
    user_turn_id, digest = tool_identity(self, tool_name, tool_inputs)
    original_scalars = tool_inputs.copy()
    declaration_digest = _input_digest(FIELD, declaration) if has_declaration else None
    receipt_scope = scope(self)
    for row in candidates(self.recent_tool_activity, user_turn_id, tool_id):
        if user_turn_id and row.get("tool_use_id") == tool_id and row.get("user_turn_id") == user_turn_id and row.get("tool_result"):
            if unavailable or input_error or self._tb_get(tool_block, "_contract_error", ""):
                return {"type": "tool_result", "tool_use_id": tool_id, "is_error": True, "_not_executed": True,
                    "execution_status": "not_executed", "execution_started": False, "delivery_status": "delivered",
                    "error_code": "unavailable_tool" if unavailable else input_code,
                    "_input_error": True, "_input_error_code": "unavailable_tool" if unavailable else input_code,
                    "content": "Invalid call with an existing ID. No action was repeated. Inspect the original receipt."}
            if (row.get("input_digest") == digest and row.get("declaration_digest") == declaration_digest
                    and row.get("receipt_scope") == receipt_scope and tool_name in self._get_effective_tools()
                    and _request_handlers_current(self, view, tool_name, tool_inputs, declaration)):
                saved = row["tool_result"]
                self._emit_tool_activity("tool_cached", tool_name, tool_id, is_error=bool(saved.get("is_error")),
                                         execution_started=False, delivery_status=saved.get("delivery_status"))
                return {**copy.deepcopy(saved), "_cached": True}
            return {"type": "tool_result", "tool_use_id": tool_id, "is_error": True, "_not_executed": True,
                "execution_status": "not_executed", "execution_started": False, "delivery_status": "delivered",
                "error_code": "duplicate_call", "content": "Tool call ID already has a durable result for different arguments or scope; it was not executed again."}
    if self.in_progress_tools.get(tool_id, {}).get("recovery_uncertain"):
        return {"type": "tool_result", "tool_use_id": tool_id, "is_error": True, "_not_executed": True,
            "execution_status": "not_executed", "execution_started": False, "delivery_status": "delivered",
            "error_code": "uncertain_execution", "content": "This interrupted tool call has uncertain effects and cannot be automatically replayed. Inspect existing state and request approval for a new attempt."}
    spill_recorder = self._build_spill_recorder(tool_name=tool_name, tool_use_id=tool_id)

    sys_print_callback(f"  [dim cyan]↳ calling {tool_name}[/dim cyan]")
    self._record_tool_start(tool_name, tool_id, tool_inputs)
    self.in_progress_tools[tool_id].update(requested_name=requested_name, user_turn_id=user_turn_id, input_digest=digest, phase="preparing")
    before_tool_decision, tool_inputs, before_tool_prefix = await _prepare_hooks(
        self, tool_name, tool_id, tool_inputs, turn, event_callback)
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
        error_code = "tool_scope_changed"
        res_text = serialize_tool_result(build_tool_result(ok=False, is_error=True,
            content="A declared tool changed before authorization. This call was not executed.",
            metadata={"executed": False, "code": "tool_scope_changed"}))
    elif (has_declaration or self._tb_get(tool_block, "_literal_input", False)) and tool_inputs != {key: value for key, value in self._tb_get(tool_block, "input", {}).items() if key != FIELD}:
        error_code = "literal_action_changed"
        res_text = serialize_tool_result(build_tool_result(ok=False, is_error=True,
            content="A hook changed a literal sequence action. Return to the model before executing it.",
            metadata={"executed": False, "code": "literal_action_changed"}))
    elif before_tool_decision.behavior == "reject":
        error_code = "hook_denied"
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
                error_code = "unavailable_tool"
                raise KeyError(f"Tool '{tool_name}' is not available in current mode.")
            handler = effective_tools[tool_name]
            from xuloom.core.tool_catalog import CORE_TOOLS
            if tool_name in getattr(self, 'builtin_tool_names', ()) and tool_name not in CORE_TOOLS:
                self.activated_tools.add(tool_name)
            confinement = self.execution_sandbox
            if tool_name != "review_git" or not self.tool_context.get("review_scope"):
                confinement.check_tool(tool_name)
            normalized_input = tool_inputs
            validated_input = None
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
                        # A replaced prompt no longer gates unrelated full-access actions.
                        # Keep the reservation for a replay, incomplete identity or concurrent failure.
                        "recovery_uncertain": any(
                            self.permission_manager.approval_policy.mode != "full" or not row.get("edited_turn")
                            or not row.get("input_digest") or row["input_digest"] == digest
                            or row.get("execution_digest") in {digest, _input_digest(tool_name, tool_inputs)}
                            for row in uncertain_operations.values()),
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
            if permission.behavior == "allow":
                approved_scope = scope(self)
                if (self._get_effective_tools().get(tool_name) is handler
                        and _request_handlers_current(self, view, tool_name, tool_inputs, declaration)
                        and not _stop_pending(self) and not pending(self)):
                    execution_digest = (digest if _same_scalar_inputs(original_scalars, tool_inputs) else _input_digest(tool_name, tool_inputs))
                    if batch_read:
                        self.in_progress_tools[tool_id].update(phase="executing", read_only=True,
                                                             execution_digest=execution_digest)
                        await publication.read_checkpoint(self)
                    else:
                        await publication.save_intent(self, tool_id, read_only=read_only, digest=execution_digest)
                # Recheck after suspension, including changes made while the intent was written.
            if permission.behavior != "allow":
                error_code = "permission_denied"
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
            elif (scope(self) != approved_scope or self._get_effective_tools().get(tool_name) is not handler
                    or not _request_handlers_current(self, view, tool_name, tool_inputs, declaration)):
                error_code = "tool_scope_changed"
                res_text = serialize_tool_result(build_tool_result(ok=False, is_error=True,
                    content="The authorized tool or its scope changed during approval. This call was not executed.",
                    metadata={"executed": False, "code": "tool_scope_changed"}))
            elif _stop_pending(self):
                error_code = "cancelled"
                res_text = serialize_tool_result(build_tool_result(ok=False, is_error=True,
                    content="Tool cancelled before execution; no operation was started.",
                    metadata={"executed": False, "code": "cancelled"}))
            elif pending(self):
                error_code = "user_input_pending"
                res_text = serialize_tool_result(build_tool_result(ok=False, is_error=True,
                    content=deferred_result(tool_id)['content'], metadata={'executed':False,'code':'user_input_pending'}))
            else:
                if self.in_progress_tools[tool_id]["phase"] != "executing":
                    raise ToolProtocolError("Dispatch was deferred before checkpointing. No action was taken.")
                handler_invoked = True
                tool_started(self, execution_digest)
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
                    if validated_input is None:
                        raise ToolProtocolError("Function input schema was unavailable.")
                    raw_result = await handler._invoke_validated(validated_input)
                else:
                    raw_result = await handler(**tool_inputs)
                delivery, cancelled_during_delivery = await _deliver(
                    self, raw_result, tool_name, tool_inputs, spill_recorder, batch_read)
                outcome, raw_result = delivery.result, delivery.raw
                native_content, res_text, media = delivery.native_content, delivery.text, delivery.media
                command_receipt = delivery.command_receipt
                delivery_error = delivery.delivery_error
                status = "error" if outcome.is_error else "ok"
        except asyncio.CancelledError:
            # The outer execution boundary reconciles the intent on every exceptional exit.
            self._emit_tool_activity("tool_result", tool_name, tool_id, result="操作已取消。", is_error=True, status="cancelled",
                execution_status="uncertain" if handler_invoked and not read_only else "cancelled",
                execution_started=handler_invoked, error_code="cancelled", delivery_status="failed")
            raise
        except (ValidationError, ToolProtocolError) as e:
            detail = json.dumps(e.errors(include_input=False, include_url=False, include_context=False), ensure_ascii=False, default=str) if isinstance(e, ValidationError) else str(e)
            if handler_invoked:
                error_code = "execution_failure"
                res_text = "Tool Exception Caught: " + detail + "\nExecution may have begun. Inspect the existing operation and its durable result before retrying; do not blindly repeat it."
            else:
                input_error = True
                error_code = "schema_validation" if isinstance(e, ValidationError) else "invalid_tool_input"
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
            from xuloom.security.execution import SandboxUnavailable
            if isinstance(e, SandboxUnavailable):
                error_code = "sandbox_denied" if not handler_invoked else "sandbox_failure"
            elif isinstance(e, (asyncio.TimeoutError, TimeoutError)):
                error_code = "timeout"
            elif isinstance(e, ImportError):
                error_code = "dependency_unavailable"
            elif error_code is None:
                error_code = "execution_failure" if handler_invoked else "framework_error"
            res_text = serialize_tool_result(build_tool_result(ok=False,
                content=f"Tool Exception Caught: {type(e).__name__}" + (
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
    if outcome is None:
        outcome = ToolResult(res_text, execution_started=handler_invoked,
            execution_status=("failed" if read_only else "uncertain") if handler_invoked else
                             ("cancelled" if error_code == "cancelled" else "not_executed"),
            error_code=error_code or input_code)
    fields = {"execution_status": outcome.execution_status, "execution_started": outcome.execution_started,
              "delivery_status": outcome.delivery_status}
    if outcome.error_code or delivery_error:
        fields["error_code"] = outcome.error_code or delivery_error
    if delivery_error:
        fields["delivery_error"] = delivery_error
    receipt = {"type": "tool_result", "tool_use_id": tool_id, "content": native_content if native_content is not None else res_text,
               "is_error": outcome.is_error, **fields,
               **({"metadata": copy.deepcopy(outcome.metadata)} if outcome.metadata else {}),
               **({"_input_error": True, "_input_error_code": input_code} if input_error else {}),
               **({"_not_executed": True} if not outcome.execution_started else {})}
    from xuloom.agents.progress import observation_fields_async
    observation = {}
    if handler_invoked:
        try:
            observation = await observation_fields_async(self, tool_name, tool_inputs, raw_result, status)
        except asyncio.CancelledError:
            if batch_read:
                raise
            cancelled_during_delivery = True
    result_row = {"requested_name": requested_name, "tool_name": tool_name, "tool_use_id": tool_id, "status": status,
        "result_preview": str(res_text)[:280], "tool_result": receipt, "user_turn_id": user_turn_id, "input_digest": digest, "media": media, **observation}
    result_row["receipt_scope"] = receipt_scope
    if has_declaration:
        result_row["declaration_digest"] = declaration_digest
    if handler_invoked and tool_name == "command_tool" and isinstance(command_receipt, dict):
        result_row["command_status"] = {key: command_receipt[key] for key in ("id", "status", "exit_code") if key in command_receipt}
    if batch_read and not self.tool_context.get(KEY):
        await publication.read_checkpoint(self, result_row, raw_result)
    else:
        # Cancellation may arrive while another publication still owns the lock.
        await publication.settle(asyncio.create_task(_commit_result(
            self, tool_id, tool_name, digest, result_row, raw_result, receipt,
            outcome, handler_invoked, uncertain_operations if handler_invoked else {})))
    if cancelled_during_delivery:
        raise asyncio.CancelledError
    self.attachment_collector.track_tool_use(tool_name)
    self._emit_tool_activity("tool_result", tool_name, tool_id, result=str(res_text)[:16000], is_error=receipt["is_error"], status=status, media=media, **fields)
    sys_print_callback(f"    [dim]{tool_name} -> {status}[/dim]")
    if callable(result_callback) and not receipt["is_error"]:
        result_callback(copy.deepcopy(raw_result))
    if self.hook_manager.has_callbacks("AfterToolUse") or self.hook_manager.has_configured("AfterToolUse"):
        await self._dispatch_hook("AfterToolUse", self._hook_payload(
            "AfterToolUse", tool_name=tool_name, tool_use_id=tool_id, tool_input=copy.deepcopy(tool_inputs),
            status=status, is_error=receipt["is_error"], **fields, result_preview=str(res_text)[:4000]))
    return receipt


async def _commit_result(self, tool_id, tool_name, digest, result_row, raw_result, receipt,
                         outcome, handler_invoked, uncertain_operations):
    from xuloom.core.continuation import KEY, observe
    async with publication.stage_receipt(self):
        stage = _ReceiptStage(self, [result_row])
        intent = self.in_progress_tools[tool_id]
        retired: dict[str, dict] = {}
        node_id = None
        try:
            _stage_result(self, result_row, raw_result)
            node_id = observe(self, tool_id, raw_result, receipt)
            self.in_progress_tools.pop(tool_id)
            if handler_invoked and not intent["read_only"]:
                if outcome.execution_status in {"uncertain", "interrupted"}:
                    # A timeout can mean a lost acknowledgement after a real write.
                    intent["recovery_uncertain"] = True
                    self.in_progress_tools[tool_id] = intent
                elif outcome.execution_status == "success":
                    _retire_retry(self, intent, uncertain_operations, retired)
            self._sync_message_context()
            await publication.save_result(self, receipt)
        except BaseException:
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


def _retire_retry(self, intent, uncertain_operations, retired):
    """Only a separately approved, identical mutation can close one prior intent."""
    tool_name, digest = intent["tool_name"], intent["input_digest"]
    matches = [row for row in uncertain_operations.values() if row.get("tool_name") == tool_name
        and row.get("input_digest") == digest and row.get("execution_digest", digest) == intent["execution_digest"]
        and self.in_progress_tools.get(row["tool_use_id"]) is row]
    if len(matches) != 1:
        return
    old = matches[0]
    old_id, owner = old["tool_use_id"], old.get("user_turn_id")
    retired[old_id] = self.in_progress_tools.pop(old_id)
    if any(row.get("tool_use_id") == old_id and row.get("user_turn_id") == owner
           for row in candidates(self.recent_tool_activity, owner, old_id)):
        return
    detail = "The original call was interrupted. A separate retry succeeded. Do not replay this call."
    self.recent_tool_activity.append({"tool_name": tool_name, "tool_use_id": old_id,
        "user_turn_id": owner, "input_digest": digest, "status": "cancelled", "result_preview": detail,
        "tool_result": {"type": "tool_result", "tool_use_id": old_id, "is_error": True, "content": detail,
                        "execution_status": "uncertain", "execution_started": True,
                        "delivery_status": "delivered", "error_code": "uncertain_execution"}})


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
                            "execution_status": "cancelled", "execution_started": False,
                            "delivery_status": "delivered", "error_code": "cancelled", "_not_executed": True,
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
