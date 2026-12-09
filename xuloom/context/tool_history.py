"""Bound model-visible historical tool exchanges; keep original session evidence intact."""
import copy
import hashlib
import json
import logging
from pathlib import Path


def project(manager, messages, budget, *, persist=True):
    projected = copy.deepcopy(messages)
    calls, results, ambiguous = {}, {}, set()
    for mi, message in enumerate(projected):
        content = message.get('content')
        if not isinstance(content, list):
            continue
        reasoning = message.get('_openai_reasoning')
        plain = (isinstance(reasoning, dict) and set(reasoning) <= {'connection', 'model', 'content'}
                 and isinstance(reasoning.get('content'), str))
        signed = bool(reasoning) and not plain or any(isinstance(b, dict) and
            b.get('type') in {'thinking', 'redacted_thinking'} for b in content)
        for bi, block in enumerate(content):
            if not isinstance(block, dict):
                continue
            if message.get('role') == 'assistant' and block.get('type') == 'tool_use':
                identity = block.get('id')
                if not isinstance(identity, str) or not identity:
                    continue
                if identity in calls:
                    ambiguous.add(identity)
                calls[identity] = (mi, bi, block, signed)
            elif message.get('role') == 'user' and message.get('_is_tool_result') and block.get('type') == 'tool_result':
                identity = block.get('tool_use_id')
                if not isinstance(identity, str) or not identity:
                    continue
                if identity in results:
                    ambiguous.add(identity)
                results[identity] = (mi, bi, block)
    pairs = []
    reasoning_saved = set()
    for identity, (mi, bi, call, signed) in calls.items():
        if identity in ambiguous or identity not in results:
            continue
        rmi, rbi, result = results[identity]
        if rmi <= mi or signed or not isinstance(result.get('content'), str):
            continue  # opaque/signed/media/pending exchanges remain unchanged
        payload = {'tool_use': call, 'tool_result': result}
        reasoning = projected[mi].get('_openai_reasoning')
        if isinstance(reasoning, dict) and isinstance(reasoning.get('content'), str) and mi not in reasoning_saved:
            payload['reasoning_content'] = reasoning['content']
            reasoning_saved.add(mi)
        text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        pairs.append({'id': identity, 'call': (mi, bi), 'result': (rmi, rbi),
                      'payload': payload, 'text': text, 'size': len(text)})
    # Retain the complete two most recent tool batches, including all parallel results.
    recent = set(sorted({p['call'][0] for p in pairs})[-2:])
    prior = {entry.get('tool_use_id') for entry in manager.registry.values()
             if (entry.get('metadata') or {}).get('format') == 'tool_exchange_json'}
    remaining = sum(p['size'] for p in pairs)
    changed_batches = set()
    for pair in sorted(pairs, key=lambda p: p['call']):
        if pair['call'][0] in recent:
            continue
        if remaining <= budget and pair['id'] not in prior:
            continue
        replacement = _archive(manager, pair, persist=persist)
        if replacement is None:
            continue  # never discard data without a complete, verified archive
        call_note, result_note = replacement
        saved = pair['size'] - len(call_note) - len(result_note)
        if saved <= 0:
            continue
        mi, bi = pair['call']; rmi, rbi = pair['result']
        projected[mi]['content'][bi] = {'type': 'text', 'text': call_note}
        projected[rmi]['content'][rbi] = {'type': 'text', 'text': result_note}
        remaining -= saved
        changed_batches.add(mi)
    # Plain provider reasoning belongs to the archived batch, not to a fabricated
    # tool call. Keep it while any original call remains; opaque signatures never enter here.
    for mi in changed_batches:
        message = projected[mi]
        if not any(isinstance(b, dict) and b.get('type') == 'tool_use' for b in message['content']):
            message.pop('_openai_reasoning', None)
    # Reuse prior per-message spill decisions without mutating original messages.
    for message in projected:
        if not isinstance(message.get('content'), list):
            continue
        for block in message['content']:
            if isinstance(block, dict) and block.get('type') == 'tool_result':
                text = manager.replacements.get(block.get('tool_use_id'))
                if text is not None:
                    block['content'] = text
    return projected


def _archive(manager, pair, *, persist):
    text = pair['text']
    digest = hashlib.sha256(text.encode('utf8')).hexdigest()
    path = Path(manager.get_session_dir()) / ('tool-history-' + digest + '.json')
    call, result = pair['payload']['tool_use'], pair['payload']['tool_result']
    inputs = call.get('input')
    targets = {key: value for key, value in (inputs if isinstance(inputs, dict) else {}).items()
               if key in {'file_path', 'path', 'cwd', 'command_id', 'action'} and isinstance(value, str) and len(value) <= 256}
    note = (f"[Historical tool exchange {pair['id']}: {call.get('name', '')}; "
            f"result_error={bool(result.get('is_error'))}; original arguments/result: {path}. "
            "This is a saved receipt, not verification of the current filesystem state.")
    if targets:
        note += ' Targets: ' + json.dumps(targets, ensure_ascii=False)
    note += ']'
    result_note = f"[Historical result {pair['id']} is retained in the referenced tool exchange archive.]"
    if len(text) <= len(note) + len(result_note):
        return None  # Do not create archives that cannot reduce the request.
    try:
        if path.is_file():
            if path.read_bytes() != text.encode('utf8'):
                raise ValueError('Historical tool archive does not match its content address')
        elif persist:
            from xuloom.core.storage import atomic_text
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_text(path, text)
        else:
            return None
        if persist:
            manager.register_spill(file_path=str(path), tool_name='tool_history',
                tool_use_id=pair['id'], original_content_chars=len(text),
                metadata={'format': 'tool_exchange_json', 'sha256': digest})
    except (OSError, ValueError) as error:
        logging.getLogger('xuloom.context').warning('Keeping tool history inline: %s', type(error).__name__)
        return None
    return note, result_note
