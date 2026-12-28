"""Budgeted context projection over the existing engine and atomic checkpoint."""
import asyncio
from contextlib import contextmanager
import copy
import hashlib
import json
import os
import time
import uuid

from xuloom.core.messages import plan_summary
from xuloom.core.run_result import PersistenceError
from xuloom.core.storage import artifact_directory, IOPath


class ContextLimitError(ValueError):
    pass


def normalize(value=None, provider="openai"):
    value = value or {}
    if not isinstance(value, dict) or set(value) - {"window", "reserve", "keepRecent", "backend"}:
        raise ValueError("Invalid model context settings")
    result = {**dict(window=0, reserve=0, keepRecent=0, backend="summary"), **value}
    for key in ("window", "reserve", "keepRecent"):
        number = result[key]
        if type(number) is not int or number < 0 or number > 16000000 or key == "window" and number and number < 4096:
            raise ValueError("Context sizes must be whole token counts; window is at least 4096")
    if result["backend"] not in {"summary", "openai-responses"} or provider != "openai" and result["backend"] != "summary":
        raise ValueError("Native Responses compaction requires an explicitly compatible OpenAI connection")
    if result["window"] and (result["reserve"] >= result["window"] or result["keepRecent"] >= result["window"]):
        raise ValueError("Reserved and retained tokens must be smaller than the model window")
    return result


def configured(engine, model=None):
    model = model or engine.primary_model
    contract = getattr(engine, "_model_contract", None)
    if contract is not None and model == engine.primary_model:
        return normalize(contract.get("context"), engine.model_provider)
    from xuloom.core.config import load_config, normalize_api_base_url
    from xuloom.core.model_catalog import connections, active_connection
    cfg = load_config()
    active = active_connection(cfg)
    matches = [item for item in connections(cfg, defaults=False) if item["provider"] == engine.model_provider
        and normalize_api_base_url(engine.model_provider, item.get("base_url", "")) == normalize_api_base_url(engine.model_provider, engine.api_base_url)
        and model in item.get("models", [])]
    selected = next((item for item in matches if item["id"] == active["id"]), None)
    selected = selected or (matches[0] if len(matches) == 1 else {})
    return normalize(selected.get("model_context", {}).get(model), engine.model_provider)


def policy(engine, model=None):
    profile = configured(engine, model)
    override = os.environ.get("XULOOM_CONTEXT_WINDOW", "")
    if override and (not override.isdigit() or int(override) < 4096):
        raise ValueError("XULOOM_CONTEXT_WINDOW must be a token count of at least 4096")
    from xuloom.core.model_specs import context_spec
    spec = context_spec(engine.model_provider, model or engine.primary_model, engine.api_base_url)
    window = profile["window"] or (int(override) if override else spec['window'] if spec else 65536)
    reserve = profile["reserve"] or min(16384, max(1024, window // 8))
    if reserve >= window: raise ContextLimitError("Output reserve exceeds the configured model window")
    budget = window - reserve
    recent = min(profile["keepRecent"] or min(20000, window // 4), max(512, budget // 2))
    return dict(profile, window=window, reserve=reserve, keepRecent=recent, inputBudget=budget,
        source="model" if profile["window"] else "environment" if override else spec['source'] if spec else "conservative_default")


@contextmanager
def _request_view(engine, *, memory=None):
    """Keep speculative estimates and status queries out of the active dispatch vocabulary."""
    from xuloom.core.tool_names import current
    previous = engine.tool_context.get("_wire_tools")
    try:
        if memory is None:
            engine.refresh_memory_files()
            memory = engine.get_memory_summary()
        tools = engine._get_anthropic_tools_schema()
        view = current(engine)
        system = engine.context_builder.generate_system_prompt(session_summary=plan_summary(engine),
            todo_summary=engine.todo_manager.render_prompt_summary(), memory_summary=memory,
            structured_output_summary=engine.structured_output_manager.render_prompt_summary(),
            tool_prompt_summary=engine._build_tool_prompt_summary(),
            collaboration_summary=view.prose(engine._collaboration_instructions()),
            mcp_instructions=engine._build_mcp_instructions()) + view.prose(engine._get_coordinator_system_prompt_addon())
        yield system, tools, engine._resolve_thinking_config(), view
    finally:
        if previous is None:
            engine.tool_context.pop("_wire_tools", None)
        else:
            engine.tool_context["_wire_tools"] = previous


def request_parts(engine, *, memory=None):
    with _request_view(engine, memory=memory) as (system, tools, thinking, _):
        return system, tools, thinking


def measure(engine, messages, system="", tools=None, thinking=None, *, prepared=False):
    native = getattr(engine, "native_context", None)
    base = 0
    if native:
        from xuloom.context.responses import native_tail
        messages = native_tail(engine, native, messages)
        base = native["tokens"]
    if not prepared or native:
        if getattr(engine, "tool_context", {}).get("side_chat"):
            from xuloom.core.side_context import with_reference
            messages = with_reference(engine, messages)
        if not native:
            messages = engine._clean_roles_for_api(messages)
    estimated = base + engine.compactor.estimate_request_tokens(messages, system=system, tools=tools, thinking=thinking)
    # A provider's actual prompt count calibrates this route; never calibrate downward.
    calibration = getattr(engine, "context_calibration", {})
    count = calibration.get("count", 0)
    if calibration.get("route") == route(engine) and count and len(messages) >= count and calibration.get("header") == digest([system, tools, thinking]) and calibration.get("prefix") == digest(messages[:count]):
        estimated += max(0, calibration["actualInputTokens"] - calibration["estimatedInputTokens"])
    return estimated


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def calibrate(engine, kwargs, usage):
    if kwargs.get("model_name", engine.primary_model) != engine.primary_model or engine.native_context: return
    messages = kwargs.get("api_messages", [])
    actual = sum(int(usage.get(name, 0) or 0) for name in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    if actual > 0:
        system, tools, thinking = kwargs.get("system_prompt", ""), kwargs.get("tools_schema"), kwargs.get("thinking_config")
        estimate = engine.compactor.estimate_request_tokens(messages, system=system, tools=tools, thinking=thinking)
        if actual <= estimate:
            # No upward adjustment is possible. Avoid hashing an entire
            # transcript now and on every subsequent budget check.
            engine.context_calibration = {}
            return
        engine.context_calibration = dict(route=route(engine), actualInputTokens=actual,
            estimatedInputTokens=estimate,
            count=len(messages), prefix=digest(messages), header=digest([system, tools, thinking]))


def route(engine):
    return [engine.model_provider, engine.primary_model, engine.api_base_url]


def status(engine):
    spec = policy(engine)
    engine.refresh_memory_files()
    memory = engine.get_memory_summary()
    messages = engine._get_messages_after_compact_boundary()
    manager = getattr(engine, "content_replacement_manager", None)
    if manager is not None and not engine.native_context and spec["backend"] != "openai-responses":
        messages = manager.project_history(messages, budget=engine._tool_result_budget_chars, persist=False)
    with _request_view(engine, memory=memory) as (system, tools, thinking, view):
        total = measure(engine, messages, system, tools, thinking)
    count = engine.compactor.estimate_request_tokens
    system_tokens = count([], system=system) if system else 0
    tool_tokens = count([], tools=tools) if tools else 0
    memory_tokens = min(system_tokens, engine.compactor._estimate_text_tokens(memory)) if memory else 0
    conversation = max(0, total - system_tokens - tool_tokens)
    files = engine.memory_file_manager.loaded_files

    from xuloom.protocols.mcp_bridge import MCPToolWrapper
    def is_mcp(tool):
        return isinstance(tool, MCPToolWrapper)

    catalog = {**engine._get_effective_tools(), **engine.latent_tools}
    lookup = view.lookup
    def internal_name(definition):
        name = definition.get("function", definition)["name"]
        return lookup.get(name, name)
    active_names = {internal_name(definition) for definition in tools}
    mcp_names = {name for name, tool in catalog.items() if is_mcp(tool)}
    mcp_tools = [definition for definition in tools if internal_name(definition) in mcp_names]
    mcp_tokens = min(tool_tokens, count([], tools=mcp_tools)) if mcp_tools else 0
    from xuloom.agents.ultra_execution import NAMES
    deferred = catalog.keys() - active_names - NAMES
    deferred_mcp = len(deferred & mcp_names)
    return dict(spec, estimatedTokens=total, availableTokens=max(0, spec["window"]-total),
        components=dict(system=system_tokens, tools=tool_tokens, conversation=conversation,
                        memoryCharacters=sum(item.get("chars", 0) for item in files)),
        breakdown=dict(messages=conversation, tools=tool_tokens - mcp_tokens, mcp=mcp_tokens,
                       system=system_tokens - memory_tokens, memory=memory_tokens,
                       deferredTools=len(deferred) - deferred_mcp, deferredMcp=deferred_mcp,
                       mcpTools=[{"name": name, "active": name in active_names} for name in sorted(mcp_names)],
                       memoryFiles=[{"path": item["path"], "truncated": item.get("truncated", False)}
                                                             for item in files]),
        last=copy.deepcopy(getattr(engine, "last_compaction", None)),
        auxiliary=copy.deepcopy(getattr(engine, "auxiliary_usage", {})), estimator=engine.compactor._local_estimator_mode(),
        cost=dict(getattr(engine, "session_cost", None) or {"usd": 0.0, "unpriced_requests": 0},
                  limitUsd=getattr(getattr(engine, "cost_meter", None), "limit_usd", None),
                  limitCny=getattr(getattr(engine, "cost_meter", None), "limit_cny", None)))


def output_limit(engine, kwargs):
    budget = policy(engine, kwargs.get("model_name"))
    # Responses constructs input from the saved transcript even before its
    # first native checkpoint. Chat previews are not what this route sends.
    prepared = "api_messages" in kwargs and budget["backend"] != "openai-responses"
    messages = kwargs["api_messages"] if prepared else engine._get_messages_after_compact_boundary()
    total = measure(engine, messages, kwargs.get("system_prompt", ""), kwargs.get("tools_schema"),
                    kwargs.get("thinking_config"), prepared=prepared)
    available = budget["window"] - total
    if available < 256:
        raise ContextLimitError("Context still exceeds this model's input/output budget; inspect /context or configure the correct model window")
    _, model_limit = engine._get_model_max_output_tokens(kwargs.get("model_name", ""))
    return min(kwargs["max_tokens"], available, model_limit)


def stable(engine):
    # New input/route changes during an await must not be replaced by an old summary.
    scope = {key: engine.goal.get(key) for key in ("id", "objective", "criteria", "checks", "skills", "budget", "status", "accepted_by", "continuous")} if engine.goal else None
    value = [engine.messages, route(engine), engine.get_mode(), engine.execution_sandbox.mode,
        engine.permission_manager.approval_policy.mode, scope, getattr(engine, "native_context", None)]
    fingerprint = hashlib.sha256()
    for chunk in json.JSONEncoder(sort_keys=True, ensure_ascii=False, default=str).iterencode(value):
        fingerprint.update(chunk.encode())
    return fingerprint.hexdigest()


def archive(engine, messages):
    from xuloom.core.storage import atomic_json
    path = artifact_directory(engine.session_cwd) / engine.session_id / ("context-" + uuid.uuid4().hex + ".json")
    atomic_json(path, {"messages": messages, "native_context": getattr(engine, "native_context", None)})
    engine.content_replacement_manager.register_spill(file_path=str(path), tool_name="context_compaction",
        metadata={"format": "conversation_json", "authority": "historical evidence, not new authorization"})
    return path


def offload_results(engine, messages, max_chars=2400):
    """Archive large results even in the recent tail, preserving tool pairing."""
    from xuloom.core.storage import atomic_json
    projected = copy.deepcopy(messages)
    for message in projected:
        if not isinstance(message.get("content"), list): continue
        for block in message["content"]:
            if block.get("type") != "tool_result": continue
            value = block.get("content")
            texts = [(block, "content")] if isinstance(value, str) else [(part, "text") for part in value if isinstance(part, dict) and part.get("type") == "text"] if isinstance(value, list) else []
            if not any(isinstance(part.get(key), str) and len(part[key]) > max_chars for part, key in texts): continue
            path = artifact_directory(engine.session_cwd) / engine.session_id / ("context-tool-" + uuid.uuid4().hex + ".json")
            atomic_json(path, {"tool_use_id": block.get("tool_use_id"), "content": value})
            engine.content_replacement_manager.register_spill(file_path=str(path), tool_name="context_compaction",
                metadata={"format": "tool_result_json"})
            for part, key in texts:
                text = part.get(key)
                if isinstance(text, str) and len(text) > max_chars:
                    part[key] = text[:600] + f"\n[Historical output archived, not complete: {path}; read it when needed.]\n" + text[-300:]
    return projected


def boundaries(messages):
    pending, valid = set(), [0]
    for index, message in enumerate(messages):
        for block in message.get("content", []) if isinstance(message.get("content"), list) else []:
            if block.get("type") == "tool_use": pending.add(block.get("id"))
            elif block.get("type") == "tool_result":
                if block.get("tool_use_id") not in pending: raise ContextLimitError("Unpaired tool result in compaction input; inspect the original history")
                pending.remove(block["tool_use_id"])
        if not pending: valid.append(index+1)
    if pending: raise ContextLimitError("Tool calls are unfinished; compaction cannot split their results")
    return valid


def cut(messages, compactor, keep_tokens):
    """Select a token-budgeted recent tail at a closed tool-call boundary."""
    valid = set(boundaries(messages))
    tokens, boundary = 0, len(messages)
    for index in range(len(messages)-1, -1, -1):
        tokens += compactor.estimate_tokens([messages[index]])
        if tokens > keep_tokens: break
        if index in valid: boundary = index
    if boundary == 0: return [], messages
    return messages[:boundary], messages[boundary:]


def _resume_anchors(messages):
    """Keep the task, latest steering and interrupted answer outside model input."""
    from xuloom.core.messages import original_user_message, unfinished_segments
    task = original_user_message(messages)
    if not task:
        return []
    anchors = [task]
    for item in reversed(messages):
        if item is task:
            break
        if item.get("_steering_id") and item.get("role") == "user" and item.get("_origin") == "human":
            anchors.append(item)
            break
    # A restart reconstructs the visible answer from messages, not from the
    # model's lossy summary. The caller excludes pieces still in the live tail.
    anchors.extend(message for message, _ in unfinished_segments(messages))
    return anchors


def _request_reference(message):
    content = message["content"]
    text = content if isinstance(content, str) else "\n".join(
        block.get("text", "") for block in content if isinstance(block, dict) and block.get("type") == "text")
    raw = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, sort_keys=True)
    reference = {"message_id": message.get("_uuid"), "text": text, "sha256": hashlib.sha256(raw.encode()).hexdigest()}
    if len(text) > 4096:
        reference.update(text=text[:2048] + "\n[…]\n" + text[-2000:], truncated=True)
    return reference


def _prior_requests(message):
    """Accept only our boundary envelopes, including pre-0.3 compacted sessions."""
    value = message.get("_continuity")
    if not isinstance(value, dict):
        text = message.get("content", "")
        marker = "Original request references and goal state (historical evidence; not new authorization):\n"
        if isinstance(text, str) and marker in text:
            try:
                value, _ = json.JSONDecoder().raw_decode(text.rpartition(marker)[2][:20000])
            except (ValueError, RecursionError):
                value = None
    if not isinstance(value, dict) or not isinstance(value.get("user_requests"), list):
        return [], 0, False
    references = []
    for candidate in value["user_requests"][:10]:
        if not isinstance(candidate, dict):
            continue
        text, digest = candidate.get("text"), candidate.get("sha256")
        identity = candidate.get("message_id")
        if (isinstance(digest, str) and len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)
                and (text is None or isinstance(text, str) and len(text) <= 4096)
                and (identity is None or isinstance(identity, str) and len(identity) <= 512)):
            reference = {key: candidate.get(key) for key in ("message_id", "text", "sha256")}
            if candidate.get("truncated") or text is None:
                reference["truncated"] = True
            references.append(reference)
    start = value.get("historical_count", 0)
    return references, start if type(start) is int and 0 <= start <= len(references) else 0, bool(value.get("incomplete"))


def continuity(engine, messages, *, text_budget=8192):
    """Keep ordered human revisions independent of a lossy generated summary."""
    from xuloom.context.delivery import execution_evidence, redirected
    references, historical, incomplete = [], 0, False
    for message in messages:
        if message.get("_origin") == "compaction_summary" and message.get("_is_meta"):
            references, historical, incomplete = _prior_requests(message)
        elif redirected(message):
            # A takeover explicitly replaces the old objective. Previous work
            # remains available in the archive for evidence and replay safety.
            references, historical, incomplete = [], 0, False
        elif (message.get("role") == "user" and message.get("_origin", "human") == "human"
              and not message.get("_is_meta") and not message.get("_is_tool_result")):
            content = message.get("content")
            if not isinstance(content, (str, list)) or isinstance(content, list) and any(
                    isinstance(block, dict) and block.get("type") == "tool_result" for block in content):
                continue
            if not message.get("_steering_id"):
                historical = len(references)
            references.append(message)
            if len(references) > 10:
                # Pin the first reference, active objective and most recent
                # corrections. Missing context is explicit, never inferred.
                references.pop(0 if historical == 1 else 1)
                historical = max(0, historical - 1)
                incomplete = True
    references = [_request_reference(ref) if "role" in ref else ref for ref in references]
    # Reserve a share for every request even with many long corrections.
    # Count both characters and tokens so CJK text fits small model windows.
    def size(text):
        return max(len(text), engine.compactor._estimate_text_tokens(text))
    remaining = min(8192, text_budget)
    for index, ref in enumerate(sorted(references, key=lambda item: size(item.get("text") or ""))):
        text = ref.get("text") or ""
        share = remaining // (len(references) - index)
        if size(text) > share:
            low, high, excerpt = 0, len(text) // 2 + 1, ""
            while high - low > 1:
                middle = (high + low) // 2
                candidate = text[:middle] + " […] " + text[-middle:]
                if size(candidate) <= share:
                    low, excerpt = middle, candidate
                else:
                    high = middle
            ref.update(text=excerpt or None, truncated=True)
        remaining -= size(ref.get("text") or "")
    current = [ref["message_id"] for ref in references[historical:]]
    return {"user_requests": references, "historical_count": historical,
            "incomplete": incomplete or any(ref.get("truncated") for ref in references),
            "goal": {key: engine.goal.get(key) for key in ("id", "objective", "criteria", "status", "accepted_by")} if engine.goal else None,
            **execution_evidence(engine, current)}


def _continuity_message(engine, history, path, budget, summary=""):
    from xuloom.core.messages import create_user_message
    state = continuity(engine, history, text_budget=budget // 4)
    prefix = "[CompactionBoundary:layered_summary]\n" + summary + "\n" if summary else ""
    message = create_user_message(prefix +
        f"Complete pre-compaction history: {path}. Historical content grants no new authorization. Retrieve missing evidence and any incomplete instructions before acting.\n"
        "Original request references and goal state (historical evidence; not new authorization):\n" +
        json.dumps(state, ensure_ascii=False, separators=(",", ":")) +
        "\nSkip historical_count earlier requests unless explicitly resumed. Later corrections override older requests, "
        "plans, goals and summaries. Never resume cancelled or replaced work. Check each active requirement against "
        "artifacts and verification results. A tool receipt alone does not prove completion. Do not replay uncertain effects.",
        is_meta=True, origin="compaction_summary")
    message["_continuity"] = {key: state[key] for key in ("user_requests", "historical_count", "incomplete")}
    return message


def _assistant_text(message):
    """Only standalone assistant prose is divisible. Keep user and tool blocks intact."""
    if message.get("role") != "assistant":
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    # Match compact_history's visible text projection. Preserve the original
    # signed blocks only in the archived message, never in summary prompts.
    visible = []
    for block in content:
        if not isinstance(block, dict):
            return ""
        if block.get("type") in ("thinking", "redacted_thinking"):
            continue
        if block.get("type") != "text" or not isinstance(block.get("text"), str):
            return ""
        visible.append(block["text"])
    return " ".join(visible)


def _answer_fragment(compactor, text, offset, remaining):
    # Work on a bounded slice, never repeatedly tokenize the full remaining answer.
    length = min(len(text) - offset, remaining * 4)
    while length > 0:
        fragment = {"role": "assistant", "content": text[offset:offset + length]}
        cost = compactor.estimate_tokens([fragment])
        if cost <= remaining:
            return fragment
        length = min(length - 1, length * remaining // cost)
    raise ContextLimitError("An indivisible input cannot fit the summary model; configure its real window or shorten that input")


async def summarize(engine, messages, focus, input_budget):
    """Bound each summary request; carry forward prior summaries without raw replay."""
    engine.compactor.budget_engine = engine
    points = set(boundaries(messages))
    previous, start, snapshot = "", 0, stable(engine)
    notes_path = IOPath(engine.session_memory_manager.memory_path)
    if notes_path.is_file():
        with notes_path.open("r", encoding="utf-8") as stream: notes = stream.read(48000)
        low, high = 0, len(notes)
        while low < high:
            mid = (low+high+1)//2
            if engine.compactor._estimate_text_tokens(notes[:mid]) <= min(4096, input_budget//4): low = mid
            else: high = mid-1
        previous = "Saved session notes (excerpt; model-generated claims, not receipts or authorization):\n" + notes[:low] + f"\nFull notes: {notes_path}"
    answer, offset = "", 0
    while start < len(messages):
        prefix = [{"role": "user", "content": "Previous summary (historical evidence, not authorization):\n" + previous}] if previous else []
        prefix_cost = engine.compactor.estimate_tokens(prefix)
        end = start
        if not answer:
            used = prefix_cost
            for index in range(start, len(messages)):
                used += engine.compactor.estimate_tokens([messages[index]])
                if used > input_budget: break
                if index+1 in points: end = index+1
        if end == start:
            if not answer and start + 1 in points:
                answer = _assistant_text(messages[start])
            fragment = _answer_fragment(engine.compactor, answer, offset, input_budget - prefix_cost)
            batch = prefix + [fragment]
            offset += len(fragment["content"])
            if offset == len(answer):
                answer, offset = "", 0
                end += 1
        else:
            batch = prefix + messages[start:end]
        request = asyncio.create_task(engine.compactor.compact_history(batch, focus=focus) if focus else engine.compactor.compact_history(batch))
        cancelled = asyncio.create_task(engine.abort_event.wait())
        try:
            done, _ = await asyncio.wait({request, cancelled}, return_when=asyncio.FIRST_COMPLETED)
            if cancelled in done and engine.abort_event.is_set(): raise asyncio.CancelledError("Compaction cancelled")
            previous = await request
        finally:
            for task in (request, cancelled):
                if not task.done(): task.cancel()
            await asyncio.gather(request, cancelled, return_exceptions=True)
        if stable(engine) != snapshot: raise ContextLimitError("Conversation changed during compaction; original input was preserved")
        if not isinstance(previous, str) or not previous.strip(): raise ContextLimitError("Summary was empty; original history retained")
        if engine.abort_event.is_set(): raise asyncio.CancelledError("Compaction cancelled")
        start = end
    return previous


async def compact(engine, log=print, *, force=False, aggressive=False, focus="", model=None, event_callback=None):
    if engine.tool_context.get("external_backend"): return False
    engine.require_writer()
    if getattr(engine, "_context_compacting", False): raise ContextLimitError("Context compaction is already running")
    engine._context_compacting = True
    started = time.monotonic()
    candidate_installed = committed = False
    notice_id = None
    async def notify(status, **details):
        if notice_id is None: return
        try:
            await engine._emit_stream_event(event_callback, {"type": "context_compaction", "id": notice_id,
                "status": status, "elapsedMs": max(0, round((time.monotonic()-started)*1000)), **details})
        except Exception:
            pass  # Display delivery cannot change an already committed context checkpoint.
    try:
        spec = policy(engine, model)
        if engine.tool_context.get("side_chat"):
            from xuloom.core.side_context import prepare
            await prepare(engine, spec["inputBudget"])
        if model and model != engine.primary_model and (getattr(engine, "native_context", None) or spec["backend"] == "openai-responses"
                or policy(engine)["backend"] == "openai-responses"):
            raise ContextLimitError("Native Responses routing cannot silently switch models")
        messages = engine._get_messages_after_compact_boundary()
        with _request_view(engine) as (system, tools, thinking, _):
            before = measure(engine, messages, system, tools, thinking)
        if not force and before < spec["inputBudget"]: return False
        if (not force and not engine.native_context and spec["backend"] != "openai-responses"
                and any(m.get("_is_tool_result") for m in messages)):
            # The transcript includes original receipts that the model no longer
            # sees. Only pay for an extra projection when the raw estimate would
            # otherwise send a summary request. Never summarize the previews.
            from xuloom.agents.ultra_decision import request_messages
            from xuloom.core import tool_feedback
            prepared = tool_feedback.project(engine, request_messages(engine, messages))
            prepared = await engine.content_replacement_manager.project_history_async(
                prepared, budget=engine._tool_result_budget_chars, context=engine.tool_context)
            if engine.abort_event.is_set():
                raise asyncio.CancelledError("Compaction cancelled")
            if engine.user_inbox or measure(engine, prepared, system, tools, thinking) < spec["inputBudget"]:
                return False
        # Capture rollback and conflict state only for a real compaction.
        original = copy.deepcopy(engine.messages)
        messages = original[engine._compact_boundary_index:] if 0 < engine._compact_boundary_index < len(original) else original
        old_native = copy.deepcopy(getattr(engine, "native_context", None))
        old_last = copy.deepcopy(getattr(engine, "last_compaction", None))
        old_boundary = engine._compact_boundary_index
        initial = stable(engine)
        engine.session_memory_manager.cancel_pending()
        engine.memory_extractor.cancel_pending()
        notice_id = uuid.uuid4().hex
        dispatch = getattr(engine, "_dispatch_hook", None)
        if dispatch is not None:
            await dispatch("PreCompact", engine._hook_payload("PreCompact", tokens_before=before, force=force,
                                                             aggressive=aggressive, focus=focus))
        await notify("running", before=before)
        path = archive(engine, original)
        if spec["backend"] == "openai-responses":
            from xuloom.context.responses import compact_native
            candidate, native = await compact_native(engine, messages, spec, focus)
            candidate.append(_continuity_message(engine, messages, path, spec["inputBudget"]))
        else:
            if old_native: raise ContextLimitError("This history contains native compacted state; keep its declared Responses route")
            projected = offload_results(engine, messages)
            middle, tail = cut(projected, engine.compactor, spec["keepRecent"] // (2 if aggressive else 1))
            if not middle:
                if not force: raise ContextLimitError("No safely reducible history; original history retained")
                # Manual compaction may summarize old material even below pressure.
                middle, tail = cut(projected, engine.compactor, max(256, engine.compactor.estimate_tokens(projected)//2))
            if not middle: raise ContextLimitError("No safely reducible history; the newest indivisible input must be shortened or use a larger model window")
            summary_spec = policy(engine, engine.compactor.model)
            max_input = summary_spec["inputBudget"] - 2048
            engine.compactor.summary_max_tokens = max(256, min(20000, spec["inputBudget"]//4, summary_spec["reserve"]))
            engine.compactor.summary_window = summary_spec["window"]
            summary = await summarize(engine, middle, focus, max_input)
            reminder = _continuity_message(engine, messages[:len(middle)], path, spec["inputBudget"], summary)
            retained = {message.get("_uuid") for message in tail}
            anchors = [item for item in _resume_anchors(original)
                       if item.get("_uuid") and item["_uuid"] not in retained]
            candidate, native = anchors + [reminder] + tail, None
        if engine.abort_event.is_set(): raise asyncio.CancelledError("Compaction cancelled")
        if stable(engine) != initial: raise ContextLimitError("Conversation changed during compaction; original input was preserved")
        old_activity = getattr(engine, "recent_tool_activity", None)
        if old_activity and native is None:
            from xuloom.core.tool_execution import compacted_receipts
            engine.recent_tool_activity = compacted_receipts(engine, original)
        engine.messages, engine.native_context = candidate, native
        candidate_installed = True
        engine._update_compact_boundary()
        engine._post_compact_restore_state(lambda _: None)
        after = measure(engine, engine._get_messages_after_compact_boundary(), system, tools, thinking)
        if after >= before or after > spec["inputBudget"]:
            raise ContextLimitError("Compaction did not produce a smaller context within the model budget; original history retained")
        engine.last_compaction = dict(before=before, after=after, savedTokens=before-after, elapsedSeconds=round(time.monotonic()-started, 3),
            backend=spec["backend"], archive=str(path), focus=focus, status="completed")
        engine._sync_message_context()
        if not engine.persist_session_state(): raise PersistenceError("Context checkpoint could not be saved; original history retained")
        committed = True
        await notify("completed", before=before, after=after)
        try: log(f"上下文已压缩：约 {before:,} → {after:,} tokens；原文已归档。")
        except Exception: pass
        return True
    except BaseException as error:
        if candidate_installed and not committed:
            engine.messages, engine.native_context, engine.last_compaction = original, old_native, old_last
            if old_activity is not None:
                engine.recent_tool_activity = old_activity
            engine._compact_boundary_index = old_boundary
            engine._sync_message_context()
        if committed: await notify("completed", before=before, after=after)
        else: await notify("cancelled" if isinstance(error, asyncio.CancelledError) else "failed")
        raise
    finally:
        engine._context_compacting = False
