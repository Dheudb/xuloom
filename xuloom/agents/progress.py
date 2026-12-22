"""Bounded, task-local evidence checks. Only read-only workers have a stop guard."""
import asyncio
import hashlib
import json

from xuloom.core.messages import create_user_message
from xuloom.core.run_result import finish_run_async
from xuloom.core.runtime_policy import policy_for


EVIDENCE_TOOLS = frozenset({"web_fetch_tool", "web_search_tool", "file_read_tool", "grep_tool", "glob_tool"})
FILE_MUTATIONS = frozenset({"file_write_tool", "file_edit_tool", "notebook_edit_tool"})


def _observation_inputs(engine, name, inputs, result, status):
    """Fingerprint evidence before archiving, excluding volatile paths, clocks and IDs.

    Do not infer success, authorize a call or replay any result here. Only a
    digest of the observation is retained alongside the existing receipt.
    """
    scope = []
    start = 0
    content: object
    if name == "command_tool" and status == "error" and inputs.get("action", "start") == "start":
        try:
            data = json.loads(result) if isinstance(result, str) else result
        except (ValueError, RecursionError):
            return None
        if (not isinstance(data, dict) or not isinstance(data.get("status"), str)
                or data["status"] in {"cancelled", "interrupted", "running"}):
            return None
        diagnostics = [data.get(k) for k in ("status", "exit_code", "error")]
        for key in ("output", "stderr", "stdout_tail"):
            if isinstance(data.get(key), dict):
                diagnostics.append(data[key].get("text"))
        content = diagnostics
        # Normal polls can report a failed exit many times. Only repeated
        # *starts* of the same program with the same diagnostics are a signal.
        scope = [inputs.get(k) for k in ("cwd", "argv", "command", "stdin")]
        if inputs.get("timeout_ms") is not None:
            scope.append(inputs["timeout_ms"])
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
        elif name == "web_search_tool":
            # "No usable results" is specific to one question. An outage,
            # however, remains the same failure across revised search terms.
            metadata = result.get("metadata") if isinstance(result, dict) else None
            if isinstance(metadata, dict) and metadata.get("code") == "no_results":
                scope = [inputs.get("query"), inputs.get("max_results")]
            elif isinstance(content, str) and content.startswith("Web Search Results for: '"):
                newline = content.find("\n")
                start = newline + 1 if newline >= 0 else len(content)
        elif name == "web_fetch_tool":
            scope = [inputs.get("url")]
    else:
        return None
    return status, scope, content, start


_HASH_CHUNK = 64 * 1024


def _hash_text(digest, text: str, start: int = 0) -> None:
    for offset in range(start, len(text), _HASH_CHUNK):
        digest.update(text[offset:offset + _HASH_CHUNK].encode())


def _digest(status, scope, content, start):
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
                    _hash_text(digest, str(source.get("data", "")))
                else:
                    digest.update(json.dumps(block, ensure_ascii=False, sort_keys=True).encode())
                digest.update(b"\0")
        elif isinstance(content, str):
            _hash_text(digest, content, start)
        else:
            digest.update(json.dumps(content, ensure_ascii=False, sort_keys=True).encode())
        return {"observation_digest": digest.hexdigest()}
    except (ValueError, TypeError, RecursionError):
        # Optional diagnostics must not prevent receipt persistence.
        return {}


def observation_fields(engine, name, inputs, result, status):
    prepared = _observation_inputs(engine, name, inputs, result, status)
    return _digest(*prepared) if prepared else {}


async def observation_fields_async(engine, name, inputs, result, status):
    """Look up the live file cache on the event loop. Offload only pure hashing."""
    prepared = _observation_inputs(engine, name, inputs, result, status)
    if not prepared:
        return {}
    _, _, content, start = prepared
    if isinstance(content, list) and name != "command_tool":
        # Native blocks may contain multi-megabyte inline media.
        return await asyncio.to_thread(_digest, *prepared)
    if isinstance(content, str) and len(content) - start >= _HASH_CHUNK:
        return await asyncio.to_thread(_digest, *prepared)
    return _digest(*prepared)


async def observe(engine, results, state, *, turn, event_callback=None):
    definition = engine.tool_context.get("delegation", {}).get("role_definition", {})
    worker = bool(engine.agent_depth)
    if worker and not definition.get("read_only"):
        return None
    # A refused or deferred call can reuse an id carrying a prior receipt.
    # It obtained no new observation, regardless of the old row's digest.
    key = "worker_stall_count" if worker else "main_stall_count"
    identities = {
        row.get("tool_use_id") for row in results
        if not row.get("_not_executed") and not row.get("_cached")
        and row.get("execution_status") in (None, "success", "failed")
        and row.get("delivery_status") in (None, "delivered")
    }
    if not identities:
        state.pop(key, None)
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
    policy = policy_for(engine)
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
        if len(seen) > policy.observation_limit:
            del seen[next(iter(seen))]
    if repeated:
        await engine._emit_stream_event(event_callback, {"type": "tool_observation", "turn": turn, "repeats": repeated})
    # Steering can arrive during observation event delivery. Never settle a
    # worker using the old request before the next inbox drain.
    abort = getattr(engine, "abort_event", None)
    mailbox = engine.tool_context.get("delegated_mailbox")
    if (not repeated or repeated != len(results) or getattr(engine, "user_inbox", None)
            or (abort and abort.is_set()) or (mailbox and mailbox())):
        state.pop(key, None)
        return None
    count = state[key] = state.get(key, 0) + 1
    if not worker:
        if count == policy.main_stall_after or (count > policy.main_stall_after and count % policy.main_stall_interval == 0):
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
    if count == policy.worker_stall_after:
        engine.messages.append(create_user_message(
            "[Worker progress check] Recent read-only tool batches returned only evidence already seen. "
            "Use the evidence already collected to return your findings, sources and unresolved gaps. "
            "Continue investigation only if it yields new information; do not repeatedly read the same results.",
            is_meta=True, origin="worker_stall"))
        engine._sync_message_context()
        if not await engine._persist_checkpoint():
            from xuloom.core.run_result import PersistenceError
            raise PersistenceError("Could not save the worker progress checkpoint")
        await engine._record_loop_transition("worker_stalled", turn=turn, event_callback=event_callback, repeats=count)
    if count >= policy.worker_block_after:
        # A blocked receipt is not a successful research result. The parent can
        # inspect the retained transcript and explicitly request further work.
        return await finish_run_async(engine, "Repeated read-only observations produced no new evidence after a progress check. "
            "Investigation is blocked; collected results are retained in the subagent transcript. "
            "Inspect those results and the remaining gaps before deciding whether to continue.", "blocked")
    return None
