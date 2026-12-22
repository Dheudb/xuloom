"""Bounded, task-local evidence checks. Only read-only workers have a stop guard."""
import hashlib
import json

from xuloom.core.messages import create_user_message
from xuloom.core.run_result import finish_run


EVIDENCE_TOOLS = frozenset({"web_fetch_tool", "web_search_tool", "file_read_tool", "grep_tool", "glob_tool"})
FILE_MUTATIONS = frozenset({"file_write_tool", "file_edit_tool", "notebook_edit_tool"})
MAX_OBSERVATIONS = 512


def observation_fields(engine, name, inputs, result, status):
    """Fingerprint evidence before archiving, excluding volatile paths, clocks and IDs.

    Do not infer success, authorize a call or replay any result here. Only a
    digest of the observation is retained alongside the existing receipt.
    """
    scope = []
    if name == "command_tool" and status == "error" and inputs.get("action", "start") == "start":
        try:
            data = json.loads(result) if isinstance(result, str) else result
        except ValueError:
            return {}
        if not isinstance(data, dict) or data.get("status") in {"cancelled", "interrupted"}:
            return {}
        content = [data.get(k) for k in ("status", "exit_code", "error")]
        for key in ("output", "stderr", "stdout_tail"):
            if isinstance(data.get(key), dict):
                content.append(data[key].get("text"))
        # Normal polls can report a failed exit many times. Only repeated
        # *starts* of the same program with the same diagnostics are a signal.
        scope = [inputs.get(k) for k in ("cwd", "argv", "command", "stdin")]
    elif name in FILE_MUTATIONS and status == "error":
        # Use the existing receipt input digest below, avoiding a second
        # serialization of potentially large edit or write arguments.
        content = result.get("content", "") if isinstance(result, dict) else result
    elif name in EVIDENCE_TOOLS:
        content = result.get("content", "") if isinstance(result, dict) else result
        if name == "file_read_tool":
            path = inputs.get("file_path")
            scope = [path, *(inputs.get(k) for k in ("offset", "limit", "pages", "pdf_mode",
                                                      "char_offset", "char_limit", "encoding"))]
            if status == "ok" and isinstance(path, str) and not inputs.get("pages"):
                try:
                    entry = engine.file_state_cache.get_entry(path)
                except (OSError, ValueError):
                    entry = None
                if entry and entry.get("kind") == "text" and entry.get("sha256"):
                    # A duplicate-suppression notice and its original page are
                    # the same evidence. Preserve changes outside this page too.
                    content = entry["sha256"]
        elif name in {"grep_tool", "glob_tool"}:
            scope = [inputs.get("path"), inputs.get("offset", 0)]
            # Absence is evidence for a particular question. Independent
            # negative checks must not exhaust a read-only worker's guard.
            if content in ("No matches found.", "Directory is empty or no files matched the layout constraints."):
                scope.append(inputs)
        elif name == "web_search_tool" and isinstance(content, str) and content.startswith("Web Search Results for: '"):
            content = content.partition("\n")[2]
        elif name == "web_fetch_tool":
            scope = [inputs.get("url")]
    else:
        return {}
    try:
        # Avoid serializing large plain text responses a second time.
        digest = hashlib.sha256(json.dumps([status, scope], ensure_ascii=False).encode())
        if isinstance(content, list):
            # Native images and PDF data are already base64. Hash each block
            # separately without allocating a JSON copy of the entire document.
            for block in content:
                if isinstance(block, dict) and isinstance(block.get("source"), dict):
                    source = block["source"]
                    digest.update(str(source.get("media_type", "")).encode())
                    digest.update(str(source.get("data", "")).encode())
                else:
                    digest.update(json.dumps(block, ensure_ascii=False, sort_keys=True).encode())
                digest.update(b"\0")
        elif isinstance(content, str):
            digest.update(content.encode())
        else:
            digest.update(json.dumps(content, ensure_ascii=False, sort_keys=True).encode())
        return {"observation_digest": digest.hexdigest()}
    except (ValueError, TypeError, RecursionError):
        # Optional diagnostics must not prevent receipt persistence.
        return {}


async def observe(engine, results, state, *, turn, event_callback=None):
    definition = engine.tool_context.get("delegation", {}).get("role_definition", {})
    worker = bool(engine.agent_depth)
    if worker and not definition.get("read_only"):
        return None
    # A refused or deferred call can reuse an id carrying a prior receipt.
    # It obtained no new observation, regardless of the old row's digest.
    identities = {row.get("tool_use_id") for row in results if not row.get("_not_executed")}
    if not identities:
        state.pop("worker_stall_count" if worker else "main_stall_count", None)
        return None
    rows = []
    for row in engine.recent_tool_activity:
        identity = row.get("tool_use_id")
        if identity in identities:
            rows.append(row)
            identities.remove(identity)
        if not identities:
            break
    owner = rows[0].get("user_turn_id") if rows else None
    key = "worker_stall_count" if worker else "main_stall_count"
    if owner != state.get("observation_owner"):
        state["observation_owner"] = owner
        state.pop("observations", None)
        state.pop(key, None)
    seen = state.setdefault("observations", {})
    repeated = 0
    for row in rows:
        if not row.get("observation_digest") or worker and row.get("tool_name") not in EVIDENCE_TOOLS:
            continue
        evidence = (row["tool_name"], row["observation_digest"],
                    row.get("input_digest") if row["tool_name"] in FILE_MUTATIONS else None)
        if evidence in seen:
            repeated += 1
            del seen[evidence]
        seen[evidence] = None
        if len(seen) > MAX_OBSERVATIONS:
            del seen[next(iter(seen))]
    if repeated:
        await engine._emit_stream_event(event_callback, {"type": "tool_observation", "turn": turn, "repeats": repeated})
    if not repeated or repeated != len(results):
        state.pop(key, None)
        return None
    count = state[key] = state.get(key, 0) + 1
    if not worker:
        if count == 3 or count % 12 == 0:
            failed = any(row.get("status") == "error" for row in rows)
            advice = ("The same failures keep recurring. Diagnose the cause and check for partial effects before any retry."
                      if failed else "Recent searches or reads returned only previously seen evidence. Use it or change strategy.")
            engine.messages.append(create_user_message(
                f"[Progress check] {advice} Recheck the current goal and constraints. Identify a missing fact, "
                "try an independent check, or report a real blocker. Honor requested verification and monitoring.",
                is_meta=True, origin="main_stall"))
            engine._sync_message_context()
            await engine._record_loop_transition("main_stalled", turn=turn, event_callback=event_callback,
                                                 repeats=count, category="failure" if failed else "evidence")
        # The normal tool phase checkpoints this reminder with the results.
        return None
    if count == 3:
        engine.messages.append(create_user_message(
            "[Worker progress check] The last three read-only tool batches returned only evidence already seen. "
            "Use the evidence already collected to return your findings, sources and unresolved gaps. "
            "Continue investigation only if it yields new information; do not repeatedly read the same results.",
            is_meta=True, origin="worker_stall"))
        engine._sync_message_context()
        if not engine.persist_session_state():
            from xuloom.core.run_result import PersistenceError
            raise PersistenceError("Could not save the worker progress checkpoint")
        await engine._record_loop_transition("worker_stalled", turn=turn, event_callback=event_callback, repeats=count)
    if count >= 5:
        # A blocked receipt is not a successful research result. The parent can
        # inspect the retained transcript and explicitly request further work.
        return finish_run(engine, "Repeated read-only observations produced no new evidence after a progress check. "
            "Investigation is blocked; collected results are retained in the subagent transcript. "
            "Inspect those results and the remaining gaps before deciding whether to continue.", "blocked")
    return None
