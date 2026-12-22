"""Bound model-visible historical tool exchanges; keep original session evidence intact."""
import hashlib
import json
import re


def validate_completion(text, messages):
    """Reject fabricated host receipts, never interpret them as executable calls."""
    pattern = (r'\[(?:Historical tool exchange|Archived tool receipt) ([\w-]+): ([^;\r\n]+); '
               r'result_error=(?:True|False); original arguments/result: [^\r\n]*?'
               r'tool-history-[a-f0-9]+\.json\. '
               r'This is a saved receipt, not verification of the current filesystem state\.')
    matches = list(re.finditer(pattern, text))
    if not matches:
        return
    known = {b.get('id') for m in messages if m.get('role') == 'assistant'
             for b in (m.get('content') or []) if isinstance(b, dict) and b.get('type') == 'tool_use'}
    for match in matches:
        prefix = text[:match.start()]
        line = prefix.rsplit('\n', 1)[-1]
        if (prefix.count('```') % 2 or prefix.count('~~~') % 2 or
                line.count('`') % 2 or line.lstrip().startswith('>')):
            continue  # Quoted documentation/examples are ordinary answers.
        quoted_by_user = any(match[0] in (m['content'] if isinstance(m.get('content'), str) else
            '\n'.join(b.get('text', '') for b in (m.get('content') or []) if isinstance(b, dict) and b.get('type') == 'text'))
            for m in messages if m.get('role') == 'user' and not m.get('_is_tool_result'))
        if match[1] not in known and not quoted_by_user:
            from xuloom.protocols.dsml import ToolProtocolError
            raise ToolProtocolError(
                'A fabricated historical tool receipt is not an executed tool call. '
                'The referenced call was not executed; use a native tool call for new work.',
                code='fabricated_tool_receipt', raw_text=text, tool_name=match[2])


def _completed_batches(messages):
    """A provider call ID belongs to one assistant batch, never the whole session."""
    mi, calls, results, ambiguous = None, {}, {}, set()
    for index, message in enumerate(messages):
        role = message.get("role")
        is_result = role == "user" and message.get("_is_tool_result")
        if not is_result and (role == "assistant" or not message.get("_is_meta")):
            if calls and results:
                yield mi, calls, results, ambiguous
            mi, calls, results, ambiguous = None, {}, {}, set()
        content = message.get("content")
        if not isinstance(content, list):
            continue
        if role == "assistant":
            reasoning = message.get("_openai_reasoning")
            plain = (isinstance(reasoning, dict) and set(reasoning) <= {"connection", "model", "content"}
                     and isinstance(reasoning.get("content"), str))
            if (reasoning and not plain) or any(isinstance(b, dict) and
                    b.get("type") in {"thinking", "redacted_thinking"} for b in content):
                continue
            mi = index
            kind, field, positions = "tool_use", "id", calls
        elif is_result and mi is not None:
            owner = message.get("_source_assistant_uuid")
            if owner and owner != messages[mi].get("_uuid"):
                continue
            kind, field, positions = "tool_result", "tool_use_id", results
        else:
            continue
        for bi, block in enumerate(content):
            if not isinstance(block, dict) or block.get("type") != kind:
                continue
            identity = block.get(field)
            if not isinstance(identity, str) or not identity:
                continue
            if identity in positions:
                ambiguous.add(identity)
            positions[identity] = (index, bi)
    if calls and results:
        yield mi, calls, results, ambiguous


def _encode(payload):
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def project(manager, messages, budget, *, persist=True, detached=False, stopped=None):
    # Private snapshots share immutable strings only. Never cache a reference to
    # the mutable transcript or the view sent to adapters and budget enforcement.
    from xuloom.core.session_journal import _copy_tree, _same
    projected = messages if detached else _copy_tree(messages)
    pairs, updated = [], {}
    for mi, calls, results, ambiguous in _completed_batches(messages):
        if stopped is not None and stopped.is_set():
            return projected
        reasoning = messages[mi].get("_openai_reasoning")
        for identity, position in calls.items():
            if identity in ambiguous or identity not in results:
                continue
            rmi, rbi = results[identity]
            result = messages[rmi]["content"][rbi]
            if not isinstance(result.get("content"), str):
                continue
            call = messages[mi]["content"][position[1]]
            payload = {"tool_use": call, "tool_result": result}
            if isinstance(reasoning, dict) and isinstance(reasoning.get("content"), str):
                payload["reasoning_content"] = reasoning["content"]
                reasoning = None
            cached = manager._exchange_cache.get(position)
            text = None
            if cached is None or not _same(cached[0], payload):
                text = _encode(payload)
                cached = (_copy_tree(payload), len(text), hashlib.sha256(text.encode()).hexdigest())
            updated[position] = cached
            pairs.append((position, (rmi, rbi), cached, text))
    # Discard obsolete rows after compaction, truncation and in-place edits.
    manager._exchange_cache = updated
    recent = set(sorted({position[0] for position, *_ in pairs})[-2:])
    prior = {entry.get("metadata", {}).get("sha256") for entry in manager.registry.values()
             if (entry.get("metadata") or {}).get("format") == "tool_exchange_json"}
    remaining = sum(cached[1] for _, _, cached, _ in pairs)
    changed_calls = set()
    for position, (rmi, rbi), (payload, size, digest), text in pairs:
        if stopped is not None and stopped.is_set():
            return projected
        if position[0] in recent or (remaining <= budget and digest not in prior):
            continue
        replacement = _archive(manager, payload, size, digest, text, persist=persist)
        if replacement is None:
            continue
        block = projected[rmi]["content"][rbi]
        remaining -= len(block["content"]) - len(replacement)
        block["content"] = replacement
        changed_calls.add(position)
    # Remove plain reasoning only after this whole batch was saved.
    for mi in {position[0] for position in changed_calls}:
        message = projected[mi]
        if all((mi, bi) in changed_calls for bi, b in enumerate(message["content"])
               if isinstance(b, dict) and b.get("type") == "tool_use"):
            message.pop("_openai_reasoning", None)
    if manager.replacements:
        manager.apply_previews(projected)
    return projected


def _archive(manager, payload, size, digest, text, *, persist):
    from xuloom.core.storage import IOPath
    path = IOPath(manager.get_session_dir()) / ("tool-history-" + digest + ".json")
    call, result = payload["tool_use"], payload["tool_result"]
    identity = call["id"]
    inputs = call.get("input")
    targets = {key: value for key, value in (inputs if isinstance(inputs, dict) else {}).items()
               if key in {"file_path", "path", "cwd", "command_id", "action"} and isinstance(value, str) and len(value) <= 256}
    note = (f"[Archived tool receipt {identity}: {call.get('name', '')}; "
            f"result_error={bool(result.get('is_error'))}; original arguments/result: {path}. "
            "This is a saved receipt, not verification of the current filesystem state.")
    if targets:
        note += " Targets: " + json.dumps(targets, ensure_ascii=False)
    note += "]"
    if len(result["content"]) <= len(note):
        return None
    if manager.verified_archive(path, digest, lambda: text or _encode(payload), persist=persist,
                                tool_name="tool_history", tool_use_id=identity, size=size, format="tool_exchange_json"):
        return note
    return None
