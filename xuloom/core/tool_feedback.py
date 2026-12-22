"""Task-local diagnostic memory. No state here authorizes or schedules a tool.

Keep counts independent of the loop's consecutive retry budget. A repair is
an observed, unambiguous success in the *next* tool batch. It never converts
a failed receipt to a success, even in the model view.
"""
import hashlib
import json
from pathlib import Path


# Bound memory independently of the number and size of model-generated names.
_LIMIT = 256
_HINTS = {
    "unavailable_tool": "Choose an exact name from the current declarations. Do not retry this name.",
    "invalid_json_arguments": "Use one JSON object with unique keys and no trailing text.",
    "invalid_dsml": "Prefer a native function call with JSON arguments.",
}
_DEFAULT_HINT = "Check required fields, names and types against the current schema."


def _digest(value):
    data = json.dumps(value, sort_keys=True, ensure_ascii=True, default=str).encode()
    return hashlib.sha256(data).hexdigest()


def _diagnostic(text):
    # Raw diagnostics are strings. Non-text receipts must retain all blocks.
    if isinstance(text, str):
        return hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()
    return None


def scope(engine):
    """Fingerprint authority, independent of routine discovery and request aliases."""
    from xuloom.security.permissions import PermissionManager
    chain: list[object] = []
    seen = set()
    permissions = engine.permission_manager
    while permissions is not None:
        if id(permissions) in seen or not isinstance(permissions, PermissionManager):
            chain.append("invalid-ancestry")
            break
        seen.add(id(permissions))
        approval = permissions.approval_policy
        try:
            info = Path(permissions.config_path).stat()
            revision = (info.st_ino, info.st_size, info.st_mtime_ns)
        except OSError:
            revision = None
        mode = permissions.mode_getter() if callable(permissions.mode_getter) else "normal"
        chain.append([permissions.config_path, revision, mode, approval.mode, approval.revision,
                      sorted(permissions.always_allow_tools), sorted(permissions.always_deny_tools),
                      sorted(permissions.always_ask_tools), permissions.delegated_authorizer is not None])
        permissions = permissions.restriction_parent
    sandbox = engine.sandbox_manager.active_sandbox or {}
    side = engine.tool_context.get("side_chat")
    parent = side.get("parentSessionId", True) if isinstance(side, dict) and side else bool(side)
    return _digest([
        engine.session_id, engine.agent_id, engine.agent_role, engine.get_mode(), chain,
        engine.session_cwd, sandbox.get("path"), engine.execution_sandbox.mode,
        sorted(engine.config.disabled_tools), engine.coordinator_mode, parent,
        engine.tool_context.get("review_scope") or False,
    ])


def _valid_feedback(saved):
    """Malformed optional diagnostics must never block a resumed operation."""
    counts, edits, pending = saved.get("counts"), saved.get("edits"), saved.get("pending")
    return (isinstance(counts, dict) and len(counts) <= _LIMIT
            and isinstance(edits, list) and len(edits) <= _LIMIT
            and isinstance(pending, list) and len(pending) <= _LIMIT
            and all(isinstance(row, dict) and type(row.get("n")) is int for row in counts.values())
            and all(isinstance(row, dict) and row.get("method") in ("tool", "arguments")
                    and isinstance(row.get("group"), str) and isinstance(row.get("match"), str)
                    for row in pending)
            and all(isinstance(row, dict) and type(row.get("position")) is int
                    and isinstance(row.get("uuid"), str) and type(row.get("count")) is int
                    and "index" in row and (row["index"] is None or type(row["index"]) is int)
                    and isinstance(row.get("group", ""), str)
                    and row.get("kind") in (*_HINTS, "schema") and type(row.get("duplicate")) is bool
                    for row in edits))


def begin(engine, user_msg, *, resume):
    task = user_msg.get("_uuid")
    saved = engine.tool_context.get("tool_feedback")
    if not (resume and task and isinstance(saved, dict) and saved.get("task") == task and _valid_feedback(saved)):
        engine.tool_context["tool_feedback"] = {"task": task}
    elif saved.get("pending"):
        # The denominator for these failures belongs to an earlier run.
        saved["restored"] = True


def _current(engine):
    state = engine.tool_context.setdefault("tool_feedback", {})
    # Discovery moves an eligible tool between registries. That does not
    # change the user task or reset the history of unrelated errors.
    eligible = engine._get_effective_tools().keys() | engine.latent_tools.keys()
    current = _digest([scope(engine), sorted(eligible)])
    if (state.get("scope") != current or not isinstance(state.get("counts"), dict)
            or not isinstance(state.get("edits"), list) or not isinstance(state.get("pending"), list)):
        state = {"task": state.get("task"), "scope": current, "counts": {}, "edits": [], "pending": []}
        engine.tool_context["tool_feedback"] = state
    return state


def _stats(turn):
    return dict(type="tool_protocol_stats", turn=turn, attempts=0, raw_errors=0, alias_hits=0,
                pre_execution_rejections=0, repeated_errors=0, repairs=0, restored_repairs=0, protocol_errors=0,
                unknown_tool_calls=0, compatibility_repairs=0, parser_rejections=0, invalid_json=0, argument_errors=0)


def _failure(engine, state, stats, message, index, code, call, content):
    requested = call.get("requested_name") or call.get("name")
    key = _digest([requested, code])
    signature = _diagnostic(content)
    counts = state["counts"]
    previous = counts.pop(key, {})
    count = previous.get("n", 0) + 1
    counts[key] = {"n": count, "first": previous.get("first", signature)}
    if len(counts) > _LIMIT:
        counts.pop(next(iter(counts)))
    stats["protocol_errors"] += 1
    stats["unknown_tool_calls"] += int(code in {"unavailable_tool", "unknown_tool"})
    stats["repeated_errors"] += int(count > 1)
    if count > 1:
        # Store no diagnostics, commands, paths or model-generated names.
        state["edits"].append({
            "position": len(engine.messages) - 1, "uuid": message["_uuid"], "index": index,
            "call": _digest(call.get("id")), "signature": signature, "count": count, "kind": code if code in _HINTS else "schema",
            "duplicate": signature == counts[key]["first"],
        })
        del state["edits"][:-_LIMIT]

    target = call.get("name")
    if code == "unavailable_tool":
        # Match a name-only correction conservatively for reporting only.
        # No argument similarity, cached result or empty object is evidence.
        if not call.get("input"):
            return
        method, match = "arguments", _digest(call["input"])
    elif target:
        method, match = "tool", _digest(target)
    else:
        return
    # Consecutive identical invalid submissions often produce one correction.
    # Retain every distinct diagnostic and the first full occurrence.
    group = _digest([key, call.get("input"), call.get("_raw_arguments")])
    if count > 1:
        state["edits"][-1]["group"] = group
    state["pending"].append({"group": group, "method": method, "match": match})
    del state["pending"][:-_LIMIT]


def _repairs(state, pairs):
    """Match only one-to-one corrections; siblings in the rejected batch cannot count."""
    prior, state["pending"] = state["pending"], []
    if not prior:
        return 0
    matches = []
    compare_args = any(row["method"] == "arguments" for row in prior)
    for call, receipt in pairs:
        if receipt.get("_cached"):
            continue
        names = {_digest(call.get("name")), _digest(call.get("requested_name"))}
        arguments = _digest(call["input"]) if compare_args and call.get("input") else None
        candidates = [row["group"] for row in prior
                      if (row["match"] == arguments if row["method"] == "arguments" else row["match"] in names)]
        if candidates:
            success = (not receipt.get("is_error") and not receipt.get("_not_executed")
                       and receipt.get("execution_started", True) is True
                       and receipt.get("execution_status", "success") == "success"
                       and receipt.get("delivery_status") != "failed")
            matches.append((candidates, success))
    fixed = {keys[0] for keys, success in matches if success and len(keys) == 1
             and sum(keys[0] in other for other, _ in matches) == 1}
    if fixed:
        for edit in state["edits"]:
            if edit.get("group") in fixed and edit["duplicate"]:
                edit["resolved"] = True
    return len(fixed)


async def observe(engine, blocks, message, turn, callback):
    """Read already paired results. Keep statistics independent from payload text."""
    calls = {b["id"]: b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_use"}
    pairs = [(calls[b["tool_use_id"]], b) for b in message["content"] if b.get("tool_use_id") in calls]
    stats = _stats(turn)
    state = engine.tool_context.get("tool_feedback", {})
    if state.get("counts") or any(b.get("_input_error") or call.get("_unavailable") for call, b in pairs):
        state = _current(engine)
        field = "restored_repairs" if state.pop("restored", False) else "repairs"
        stats[field] = _repairs(state, pairs)
    for index, receipt in enumerate(message["content"]):
        call = calls.get(receipt.get("tool_use_id"))
        if not call:
            continue
        alias = bool(call.get("_alias_hit") or receipt.get("_alias_hit"))
        # In a side conversation or review, scope rejection can precede
        # ordinary argument validation. It still counts as a model error.
        error = bool(receipt.get("_input_error") or call.get("_unavailable"))
        stats["attempts"] += 1
        stats["alias_hits"] += int(alias)
        stats["raw_errors"] += int(error or alias)
        stats["compatibility_repairs"] += int(alias and not error and not receipt.get("_not_executed") and not receipt.get("_cached"))
        stats["pre_execution_rejections"] += int(error or bool(receipt.get("_not_executed")))
        if error:
            code = receipt.get("_input_error_code") or (
                "unavailable_tool" if call.get("_unavailable") else
                "invalid_json_arguments" if call.get("_argument_error") else "invalid_tool_input")
            _failure(engine, state, stats, message, index, code, call, receipt.get("content"))
    await engine._emit_stream_event(callback, stats)


async def rejected(engine, error, message, turn, callback):
    """A parser-rejected completion has no executable calls or receipts."""
    stats = _stats(turn)
    stats.update(attempts=1, raw_errors=1, pre_execution_rejections=1, parser_rejections=1)
    stats["invalid_json"] = int(error.code == "invalid_json_arguments")
    stats["argument_errors"] = int(error.code in ("unknown_parameter", "invalid_tool_input", "invalid_arguments"))
    state = _current(engine)
    state["pending"] = []
    state.pop("restored", None)
    # Match a parser-rejected alias to its canonical target for counting only.
    # Recurrence still keys on the actual name emitted by the model.
    from xuloom.core.tool_names import current, resolve_name
    requested = error.tool_name
    target = resolve_name(engine, requested) if requested else None
    if target:
        view = current(engine)
        stats["alias_hits"] = int(requested != view.names[target] and requested not in view.tasks)
    _failure(engine, state, stats, message, None, error.code,
             {"name": target or requested, "requested_name": requested, "_raw_arguments": error.raw_text}, message["content"])
    await engine._emit_stream_event(callback, stats)


def project(engine, messages):
    """Copy only affected diagnostic blocks; keep every call, ID and error bit.

    Positions are hints, never identity. If compaction or history surgery moved
    a diagnostic, keep full detail instead of scanning all history or guessing.
    """
    if not engine.tool_context.get("tool_feedback", {}).get("edits"):
        return messages
    state = _current(engine)
    projected = messages
    for edit in state["edits"]:
        position = edit["position"] - engine._compact_boundary_index
        if not 0 <= position < len(projected):
            continue
        message = projected[position]
        if message.get("_uuid") != edit["uuid"]:
            continue
        index = edit["index"]
        content = message["content"]
        if index is None:
            if message.get("_origin") != "tool_protocol" or not message.get("_is_meta"):
                continue
            text = content
        else:
            if not message.get("_is_tool_result") or not isinstance(content, list) or not 0 <= index < len(content):
                continue
            result = content[index]
            if not isinstance(result, dict) or edit.get("call") != _digest(result.get("tool_use_id")):
                continue
            if not result.get("is_error") or not (result.get("_input_error") or
                    result.get("_not_executed") and edit["kind"] == "unavailable_tool"):
                continue
            text = result.get("content")
        if not isinstance(text, str) or edit.get("signature") != _diagnostic(text):
            continue
        if edit.get("resolved"):
            text = "Status: error. Repeated protocol rejection; not executed."
        else:
            hint = _HINTS.get(edit["kind"], _DEFAULT_HINT)
            text += f"\nRepeated rejection in this task (#{edit['count']}). {hint} Retry only the rejected call."
        if index is None:
            content = text
        else:
            content = list(content)
            content[index] = {**result, "content": text}
        if projected is messages:
            projected = list(messages)
        projected[position] = {**message, "content": content}
    return projected
