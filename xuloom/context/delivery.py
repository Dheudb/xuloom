"""Evidence for compaction and a bounded, advisory Stop check for multi-step work."""
from itertools import islice

from xuloom.core.hooks import StopHookDecision
from xuloom.features.session_summary import human_turn


def redirected(message):
    return (message.get("_is_meta") and message.get("_origin") == "resume_control"
            and str(message.get("content", "")).startswith("[Task redirected by user]"))


def execution_evidence(engine, turns):
    """Project saved execution facts only. A successful tool receipt is not acceptance."""
    from xuloom.core.tool_names import current
    names = current(engine).names
    paths = {}
    for turn in turns:
        for contribution in engine.artifact_tracker.references.get(turn, {}).values():
            paths.update(contribution.get("files", {}))
    receipts = []
    identities = set(turns)
    for row in engine.recent_tool_activity:
        if row.get("user_turn_id") in identities:
            receipt = {"call": str(row.get("tool_use_id", ""))[:128], "status": row.get("status")}
            for field in ("execution_status", "delivery_status"):
                if field in row:
                    receipt[field] = row[field]
            name = names.get(row.get("tool_name"))
            if name:
                receipt["tool"] = name
            command = row.get("command_status")
            if isinstance(command, dict) and command.get("id"):
                receipt["command"] = {key: command.get(key) for key in ("id", "status", "exit_code")}
            receipts.append(receipt)
            if len(receipts) == 6:
                break
    return {
        "recent_receipts_newest_first": receipts,
        "artifacts": [{"path": row["path"][:512], "call": str(row.get("toolUseId", ""))[:128]}
                      for row in islice(reversed(paths.values()), 4)],
    }


def _file_evidence(engine, path, record):
    """Match each artifact to its own published version, never a sibling read."""
    entry = engine.file_state_cache.entries.get(path) or {}
    if record.get("operation") == "create" and (entry.get("last_write") or {}).get("sha256"):
        return True
    # record_read replaces last_write. Also match the digest to guard
    # against stale pre-edit reads and a different revision read afterwards.
    changes = engine.artifact_tracker.file_history.get(record.get("path"))
    return bool(changes and not entry.get("last_write") and entry.get("ranges")
                and entry.get("sha256") and entry["sha256"] == (changes[0].get("after") or {}).get("sha256"))


async def review_delivery(engine, decision, loop_state, turn, event_callback):
    """Check the current instruction only, once, sharing the normal Stop retry limit.

    Do not run tools behind the user's back, parse claims as evidence, or count
    stale todos from an unrelated request. Hooks retain the final veto.
    """
    owner = human_turn(engine.messages)
    group = engine.artifact_tracker.references.get(owner, {}).get(engine.agent_id, {})
    changed = bool(group.get("files"))
    pending = 0
    if group.get("tools", {}).get("todo_write_tool"):
        pending = sum(item.status in {"pending", "in_progress"} for item in engine.todo_manager.list_items())
    # Discovery and sequence wrappers are bookkeeping. Count the underlying
    # operations once, including those submitted by the continuation engine.
    actions, latest = 0, None
    commands = set()
    for row in engine.recent_tool_activity:
        name = row.get("tool_name")
        if (row.get("user_turn_id") != owner or (row.get("tool_result") or {}).get("_not_executed")
                or name in {"tool_search_tool", "tool_sequence", "ask_user_question_tool"}):
            continue
        if name == "command_tool":
            identity = (row.get("command_status") or {}).get("id")
            if not identity or identity in commands:
                continue
            commands.add(identity)
        actions += 1
        if latest is None and name in {"file_read_tool", "file_write_tool", "file_edit_tool",
                                      "notebook_edit_tool", "media_tool", "command_tool"}:
            latest = row
        if actions >= 3 and latest:
            break
    command = (latest or {}).get("command_status") or {}
    execution = (latest or {}).get("execution_status")
    failed = execution == "failed" if execution else bool(latest and latest.get("status") == "error")
    delivery_gap = (latest or {}).get("delivery_status") in {"failed", "filtered"}
    unresolved = execution in {"uncertain", "cancelled", "interrupted"}
    complex_work = actions >= 3 and (changed or bool(pending) or bool(command.get("id")))
    # A successful create already records the published file's digest. A
    # save-only request does not imply permission to execute the artifacts.
    checked_by_command = command.get("status") == "completed" and command.get("exit_code") == 0
    unverified = complex_work and changed and not checked_by_command and any(
        not _file_evidence(engine, path, record) for path, record in group["files"].items())
    if (complex_work and (failed or unresolved or delivery_gap or unverified or pending) and decision.behavior == "allow"
            and not loop_state.get("stop_hook_retries") and not engine.user_inbox and not engine.agent_depth
            and not any(engine.tool_context.get(key) for key in ("review_scope", "side_chat", "delegation"))
            and not engine.abort_event.is_set()):
        reason = ("The latest operation has no confirmed final outcome. Check existing receipts before acting."
                  if unresolved else "The latest artifact operation or command failed." if failed else
                  "Result delivery was incomplete. Check the recorded execution outcome without repeating the operation."
                  if delivery_gap else
                  "No later read or command receipt confirms the latest change." if unverified else
                  "The task list still has unfinished items.")
        decision = StopHookDecision("retry",
            f"Delivery check: {reason} Match each current requirement to the actual artifact and evidence. "
            "Respect revisions and cancellations. Perform missing safe checks, fix actionable gaps and continue "
            "within existing permissions. Do not replay completed or uncertain effects. If blocked, report "
            "the specific obstacle and unverified items. If already satisfied, cite the existing evidence.")
    await engine._emit_stream_event(event_callback, {
        "type": "delivery_check", "turn": turn, "decision": decision.behavior,
        "complex": complex_work, "pending": pending, "failed": failed, "changed": changed,
        "delivery_gap": delivery_gap, "unresolved": unresolved,
    })
    return decision
