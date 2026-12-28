"""Durable user input at the existing model/tool boundary; no second executor."""
import copy
import hashlib
import uuid
from xuloom.core.messages import create_user_message
from xuloom.core.run_result import PersistenceError


def pending(engine):
    mailbox = engine.tool_context.get('delegated_mailbox')
    return bool(getattr(engine, 'user_inbox', [])) or (callable(mailbox) and
        any(item.get('kind') != 'settle' for item in mailbox()))


def _input_id(value):
    if not isinstance(value, str):
        raise ValueError("Use a UUID request_id")
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise ValueError("Use a UUID request_id") from None


def restore(items):
    if not isinstance(items, list): raise ValueError('Invalid saved user inbox')
    seen = set()
    restored = []
    for item in items:
        if not isinstance(item, dict) or set(item) != {'id','text'} or not isinstance(item['text'],str) or not item['text'].strip():
            raise ValueError('Invalid saved user input')
        identity = _input_id(item["id"])
        if identity in seen:
            raise ValueError("Duplicate saved user input")
        seen.add(identity)
        restored.append({"id": identity, "text": item["text"]})
    return restored



def input_digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def restore_applied(value, messages, inbox=()):
    """Delivery identities outlive model-visible history, without retaining text twice."""
    if not isinstance(value, dict): raise ValueError('Invalid applied user input receipts')
    result = {}
    for key, digest in value.items():
        identity = _input_id(key)
        if identity in result and result[identity] != digest:
            raise ValueError("Conflicting applied user input receipts")
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
            raise ValueError('Invalid applied user input digest')
        result[identity] = digest
    for message in messages:
        identity = message.get('_steering_id')
        if identity is None: continue
        text = message.get('content')
        if not isinstance(text, str): raise ValueError('Invalid applied user input text')
        identity = _input_id(identity)
        digest = input_digest(text)
        if identity in result and result[identity] != digest: raise ValueError('Applied user input conflicts with saved receipt')
        result[identity] = digest
    for item in inbox:
        identity = _input_id(item["id"])
        if identity in result and result[identity] != input_digest(item["text"]):
            raise ValueError('Pending user input conflicts with saved receipt')
    return result



def restore_receipts(metadata, messages, inbox, *, cwd, session_id):
    """Migrate pre-receipt checkpoints from their own registered compaction archives."""
    result = restore_applied(metadata.get('applied_user_inputs', {}), messages, inbox)
    if 'applied_user_inputs' not in metadata:
        for history in archived_histories(metadata, cwd=cwd, session_id=session_id):
            try:
                result = restore_applied(result, history, inbox)
            except (ValueError, TypeError, KeyError, AttributeError):
                import logging
                logging.getLogger(__name__).warning('Invalid legacy input receipts in a compaction archive')
    return result


def archived_histories(metadata, *, cwd, session_id):
    """Yield only registered conversation archives owned by this session."""
    import json
    import logging
    import re
    from pathlib import Path
    from xuloom.core.storage import artifact_directory
    root = (artifact_directory(cwd) / session_id).resolve()
    entries = (metadata.get('content_replacements') or {}).get('registry') or {}
    for entry in entries.values():
        if (not isinstance(entry, dict) or entry.get('tool_name') != 'context_compaction'
                or (entry.get('metadata') or {}).get('format') != 'conversation_json'):
            continue
        try:
            path = Path(entry['path'])
            # A checkpoint is not permission to read another session or an arbitrary file.
            if path.resolve().parent != root or not re.fullmatch(r'context-[0-9a-f]{32}\.json', path.name):
                raise ValueError('Archive is outside the owned session')
            with path.open(encoding='utf-8') as source:
                archived = json.load(source)
            history = archived['messages']
            if not isinstance(history, list) or not all(isinstance(item, dict) for item in history):
                raise ValueError("Invalid archived history")
            yield history
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            # Missing historical evidence cannot establish delivery. Never fabricate a receipt.
            logging.getLogger(__name__).warning('Some legacy input receipts could not be recovered from a compaction archive')


def _checkpoint(engine, detail):
    try:
        saved = engine.persist_session_state()
    except Exception as error:
        raise PersistenceError(detail) from error
    if not saved:
        raise PersistenceError(detail)


def withdraw(engine, identity):
    engine._assert_open();engine.require_writer()
    identity = _input_id(identity)
    before = engine.user_inbox
    engine.user_inbox = [item for item in before if item['id'] != identity]
    if len(before) == len(engine.user_inbox): return False
    try:
        _checkpoint(engine, "Could not confirm withdrawal; the input may still be pending")
    except PersistenceError:
        engine.user_inbox = before
        raise
    if not engine.user_inbox: engine.user_input_event.clear()
    notify(engine, {'type':'user_input_withdrawn','id':identity})
    return True


def notify(engine, event):
    callback = engine.tool_context.get('capability_event')
    if callable(callback):
        callback(copy.deepcopy(event))
        return True
    return False


def enqueue(engine, text, request_id=None):
    engine._assert_open()
    if engine.tool_context.get('delegation', {}).get('authority_required'):
        raise ValueError('Send instructions through the original parent controller')
    if not isinstance(text, str) or not text.strip() or len(text) > 200000:
        raise ValueError('Supply a nonempty supplemental instruction (at most 200000 characters)')
    identity = str(uuid.uuid4()) if request_id is None else _input_id(request_id)
    text = text.strip()
    recorded = engine.applied_user_inputs.get(identity)
    if recorded is not None:
        if recorded != input_digest(text): raise ValueError('Input ID belongs to different text')
        return {'id': identity, 'text': text, 'status': 'applied'}
    for message in engine.messages:
        if message.get('_steering_id') is not None and _input_id(message["_steering_id"]) == identity:
            if message['content'] != text: raise ValueError('Input ID belongs to different text')
            return {'id': identity, 'text': text, 'status': 'applied'}
    for item in engine.user_inbox:
        if item['id'] == identity:
            if item['text'] != text: raise ValueError('Input ID belongs to different text')
            return {**item, 'status': 'queued'}
    if engine.active_run_task is None or engine.active_run_task.done() or engine.abort_event.is_set():
        raise ValueError('No running task accepts supplemental input; send a new prompt or resume first')
    engine.require_writer()
    item = {'id': identity, 'text': text}
    engine.user_inbox.append(item)
    try:
        _checkpoint(engine, "Supplemental input was not confirmed saved; existing execution is stopping")
    except PersistenceError:
        engine.user_inbox.remove(item)
        engine.abort_event.set()
        raise
    engine.user_input_event.set()
    receipt = {**item, 'status': 'queued'}
    notify(engine, {'type': 'user_input_queued', 'input': receipt})
    return receipt


async def consume(engine, event_callback=None):
    if not engine.user_inbox or engine.abort_event.is_set(): return []
    items = copy.deepcopy(engine.user_inbox)
    original = list(engine.messages)
    previous_receipts = engine.applied_user_inputs
    receipts = restore_applied(previous_receipts, original, items)
    applied = []
    for item in items:
        if item['id'] in receipts: continue
        receipts[item['id']] = input_digest(item['text'])
        message = create_user_message(item['text'], msg_uuid=item['id'], origin='human')
        message['_steering_id'] = item['id']
        engine.messages.append(message)
        applied.append(item)
    engine.user_inbox = []
    engine.applied_user_inputs = receipts
    try:
        engine._sync_message_context()
        _checkpoint(engine, "Supplemental input delivery could not be saved; no new model request was started")
    except Exception:
        engine.messages = original
        engine.user_inbox = items
        engine.applied_user_inputs = previous_receipts
        engine._sync_message_context()
        raise
    engine.user_input_event.clear()
    from xuloom.observability.metrics import record_steering
    record_steering(engine, len(applied))
    event = {'type': 'user_input_applied', 'inputs': applied}
    if applied and not notify(engine, event):
        await engine._emit_stream_event(event_callback, event)
    return applied


def deferred_result(tool_id):
    return {'type': 'tool_result', 'tool_use_id': tool_id, 'is_error': True,
            'content': 'Not executed: new user instructions are pending. Reconsider this call after reading them; completed operations remain valid.'}
