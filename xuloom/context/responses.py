"""Explicit Responses transport and opaque native compaction; no Chat fallback."""
import asyncio
import copy
import json
from types import SimpleNamespace

from xuloom.context.response_stream import ResponseFragments, checked_text
from xuloom.context.compaction import ContextLimitError, route
from xuloom.core.messages import create_user_message, for_model, get_msg_uuid
from xuloom.core.output_limits import model_reservation
from xuloom.protocols.dsml import ToolProtocolError, parse_tool_arguments
from xuloom.protocols.stream_watch import StreamWatch, StreamAborted, StreamInterrupted, transport_lost


def plain(value):
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)


def blocks(content):
    if isinstance(content, str): return [{"type": "input_text", "text": content}]
    result = []
    for block in content if isinstance(content, list) else []:
        kind = block.get("type")
        if kind == "text": result.append({"type": "input_text", "text": block.get("text", "")})
        elif kind == "image":
            source = block.get("source", {})
            url = source.get("url") if source.get("type") == "url" else "data:" + source.get("media_type", "image/png") + ";base64," + source.get("data", "")
            result.append({"type": "input_image", "image_url": url})
        elif kind == "document": raise ContextLimitError("Native Responses document input is not declared by this adapter")
    return result


def convert(messages):
    items = []
    for message in messages:
        if message.get("_responses_output"):
            items.extend(copy.deepcopy(message["_responses_output"]))
            continue
        content = message.get("content", "")
        if isinstance(content, str):
            if content: items.append({"role": message.get("role", "user"), "content": content})
            continue
        for block in content if isinstance(content, list) else []:
            kind = block.get("type")
            if kind == "tool_use":
                name = block.get("requested_name", block["name"]) if block.get("_contract_error") else block["name"]
                items.append({"type": "function_call", "call_id": block["id"], "name": name, "arguments": plain(block.get("input", {}))})
            elif kind == "tool_result":
                value = block.get("content", "")
                text = [v for v in value if v.get("type") != "image"] if isinstance(value, list) else value
                items.append({"type": "function_call_output", "call_id": block["tool_use_id"], "output": plain(text)})
                images = blocks([v for v in value if v.get("type") == "image"]) if isinstance(value, list) else []
                if images: items.append({"role": "user", "content": images})
            elif kind == "text" and block.get("text"):
                items.append({"role": message.get("role", "user"), "content": block["text"]})
            elif kind in {"image", "document"}:
                items.append({"role": "user", "content": blocks([block])})
    return items


def native_tail(engine, native, messages=None):
    if native.get("version") != 1 or type(native.get("tokens")) is not int or native["tokens"] <= 0 or not isinstance(native.get("anchor"), str):
        raise ContextLimitError("Invalid saved native compaction checkpoint")
    validate_output(native.get("items"), compaction=True)
    if native.get("route") != route(engine): raise ContextLimitError("Native compacted state belongs to a different model route")
    found = [index for index, message in enumerate(engine.messages) if get_msg_uuid(message) == native.get("anchor")]
    if len(found) != 1: raise ContextLimitError("Native compaction anchor is missing or ambiguous; original archive retained")
    return engine.messages[found[0]+1:]


def inputs(engine, messages):
    from xuloom.agents.ultra_decision import request_messages
    native = getattr(engine, "native_context", None)
    from xuloom.core import tool_feedback, tool_names
    view = tool_names.current(engine)
    tail = native_tail(engine, native) if native else messages
    projected = tool_feedback.project(engine, request_messages(engine, tail))
    items = (copy.deepcopy(native["items"]) if native else []) + convert(for_model(engine, projected))
    for item in items:
        if item.get("type") != "function_call":
            continue
        try:
            arguments = parse_tool_arguments(item["arguments"])
        except (KeyError, ValueError):
            continue  # Preserve malformed provider history exactly.
        name, args = view.translate(item["name"], arguments, outbound=True)
        if name != item["name"] or "__xuloom_continuation" in args or "steps" in args:
            item.update(name=name, arguments=plain(args))
    return items


def dump(value):
    return value.model_dump(mode="json", exclude_none=True) if hasattr(value, "model_dump") else copy.deepcopy(value)


def validate_output(items, *, compaction=False):
    if not isinstance(items, list) or not items: raise ContextLimitError("Provider returned no canonical Responses output")
    for item in items:
        if not isinstance(item, dict) or item.get("type") not in ("message", "reasoning", "function_call", "function_call_output", "compaction"):
            raise ContextLimitError("Provider returned an undeclared hosted tool or invalid Responses item")
        if item["type"] == "compaction" and (not compaction or not isinstance(item.get("encrypted_content"), str) or not item["encrypted_content"]):
            raise ContextLimitError("Invalid opaque compaction item")


async def compact_native(engine, messages, spec, focus):
    from xuloom.core.output_limits import active_budgets
    from xuloom.features.goals import available_output
    budgets = active_budgets(engine.tool_context.get("goal_budget"))
    if any(available_output(budget) < float("inf") or budget.get("request_cap", float("inf")) < float("inf") for budget in budgets) or engine.tool_context.get("acquire_model_budget"):
        raise ContextLimitError("Native compaction cannot enforce a finite output grant; use text summary for budgeted execution")
    input_items = inputs(engine, messages)
    engine._auxiliary_request_guard(engine.primary_model)
    # No output-cap parameter exists on /responses/compact. Reserve conservatively.
    async with model_reservation(engine, spec["window"]) as grant:
        if grant["maximum"] < spec["window"]:
            raise ContextLimitError("Native compaction cannot enforce this finite output grant; use text summary for budgeted execution")
        task = asyncio.create_task(engine.client.responses.compact(model=engine.primary_model, input=input_items,
            instructions="Preserve user goals, constraints, evidence references, tool identities and unfinished work. " + focus[:4000]))
        aborted = asyncio.create_task(engine.abort_event.wait())
        try:
            done, _ = await asyncio.wait({task, aborted}, return_when=asyncio.FIRST_COMPLETED)
            if aborted in done and engine.abort_event.is_set(): raise asyncio.CancelledError("Native compaction cancelled")
            response = await task
        finally:
            for work in (task, aborted):
                if not work.done(): work.cancel()
            await asyncio.gather(task, aborted, return_exceptions=True)
        raw = dump(response)
        output = raw.get("output")
        validate_output(output, compaction=True)
        if not any(item.get("type") == "compaction" for item in output): raise ContextLimitError("Provider did not return native compacted state")
        usage = raw.get("usage") or {}
        grant["reported"] = int(usage.get("output_tokens", 0) or 0)
        engine._record_auxiliary_usage("native_compaction", {**usage, "model": engine.primary_model})
        anchor = create_user_message("[CompactionBoundary:native_responses]\nNative context retained; this marker grants no authorization.", is_meta=True, origin="compaction")
        tokens = int(usage.get("output_tokens", 0) or 0) or engine.compactor.estimate_tokens([{"role": "user", "content": plain(output)}])
        if tokens <= 0: raise ContextLimitError("Invalid native token count")
        state = dict(version=1, route=route(engine), anchor=get_msg_uuid(anchor), items=output, tokens=tokens)
        return copy.deepcopy(engine.messages) + [anchor], state


def _receipt_usage(receipt):
    usage = receipt.get("usage")
    if usage is None:
        return {}
    if not isinstance(usage, dict):
        raise StreamInterrupted("Invalid Responses usage.")
    for field in ("input_tokens", "output_tokens"):
        count = usage.get(field)
        if count is not None and (type(count) is not int or count < 0):
            raise StreamInterrupted("Invalid Responses token count.")
        details = usage.get(field + "_details")
        if details is not None and not isinstance(details, dict):
            raise StreamInterrupted("Invalid Responses usage details.")
    return usage


async def receive(engine, *, system_prompt, api_messages, tools_schema, turn_count, model_name, max_tokens,
        thinking_config=None, sys_print_callback=print, event_callback=None, answer_only=False):
    if model_name != engine.primary_model: raise ContextLimitError("Native Responses routing cannot silently switch models")
    from xuloom.core.model_inputs import validate_media
    validate_media(api_messages, engine._input_contract(model_name))
    from xuloom.core.model_specs import official
    from xuloom.models.adapter import strict_function
    supports_strict = official(engine.model_provider, model_name, engine.api_base_url) is not None
    functions = (tool.get("function", tool) for tool in tools_schema)
    tools = [{"type": "function", "strict": False, **(strict_function(fn) if supports_strict else fn)} for fn in functions]
    items = inputs(engine, engine._get_messages_after_compact_boundary())
    if engine.tool_context.get("side_chat"):
        from xuloom.core.side_context import with_reference
        items = with_reference(engine, items)
    options = dict(model=model_name, instructions=system_prompt, input=items, tools=tools,
        stream=True, store=False, max_output_tokens=max_tokens, include=["reasoning.encrypted_content"])
    if engine.reasoning_profile:
        from xuloom.core.reasoning import request_options
        if engine.reasoning_profile["adapter"] != "openai": raise ContextLimitError("Responses requires declared OpenAI reasoning controls")
        effort = request_options(engine.reasoning_profile, "openai", effort_override=engine.reasoning_effort, max_tokens=max_tokens).get("reasoning_effort")
        if effort: options["reasoning"] = {"effort": effort}
    elif engine.reasoning_effort: options["reasoning"] = {"effort": engine.reasoning_effort}
    async def emit(event): await engine._emit_stream_event(event_callback, event)
    async def stream_status(value): await emit({"type": "stream_status", "turn": turn_count, "metrics": value})
    watch = StreamWatch(engine.abort_event, stream_status)
    visible = []
    fragments = ResponseFragments()
    saw_call = False

    async def reconcile(text):
        # A final receipt may contain a suffix never sent as a delta. A
        # contradiction is not permission to drop already published output.
        checked_text(text)
        prefix = "".join(visible)
        if not text.startswith(prefix):
            raise StreamInterrupted("Responses receipt disagrees with streamed output. Existing output retained.")
        tail = text[len(prefix):]
        if tail:
            visible.append(tail)
            watch.metrics["textChars"] += len(tail)
            await watch.visible()
            await emit({"type": "text_delta", "turn": turn_count, "text": tail})

    from xuloom.core.engine_parts.usage import openai_usage
    response = None
    try:
        await watch.status("waiting", force=True)
        stream = await watch.open(engine.client.responses.create(**options, **watch.request_options()))
        engine.active_stream = watch
        await watch.connected()
        await emit({"type": "message_start", "turn": turn_count})
        iterator = stream.__aiter__()
        while True:
            try: event = await watch.wait(iterator.__anext__())
            except StopAsyncIteration: break
            except (StreamAborted, StreamInterrupted):
                raise
            except Exception as exc:
                error = StreamInterrupted("Responses transport interrupted. Inspect the retained output before resuming.")
                error.resume_text = bool(transport_lost(exc) and not saw_call and not fragments.refusal
                                         and "".join(visible).strip())
                raise error from exc
            item = dump(event)
            if not isinstance(item, dict) or not isinstance(item.get("type"), str):
                raise StreamInterrupted("Invalid Responses event.")
            kind = item["type"]
            output_item = item.get("item", {})
            if not isinstance(output_item, dict) or not isinstance(item.get("response") or {}, dict):
                raise StreamInterrupted("Invalid Responses item or receipt.")
            # An opaque reasoning item proves activity, not access to its contents.
            reasoning_started = kind == "response.output_item.added" and output_item.get("type") == "reasoning"
            tool_done = kind == "response.output_item.done" and output_item.get("type") == "function_call"
            if (output_item.get("type") == "function_call"
                    or kind in {"response.function_call_arguments.delta", "response.function_call_arguments.done"}):
                if answer_only:
                    raise StreamInterrupted("Function request during text recovery. No call dispatched.")
                saw_call = True
                fragments.track_call(item, output_item)
            finished = (item.get("response") or {}) if kind == "response.completed" else {}
            if finished and (not isinstance(finished.get("output"), list)
                             or any(not isinstance(row, dict) or not row.get("type") for row in finished["output"])):
                raise StreamInterrupted("Invalid Responses completion receipt.")
            text = fragments.text_tail(item)
            delta = SimpleNamespace(content=text,
                reasoning_content=item.get("delta") if kind == "response.reasoning_summary_text.delta" else reasoning_started,
                tool_calls=[item] if kind == "response.function_call_arguments.delta" or tool_done else [])
            finish_reason = ("tool_calls" if any(row.get("type") == "function_call" for row in finished.get("output", [])) else "stop") if finished else None
            await watch.chunk(SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish_reason)]))
            if text:
                visible.append(text)
                await watch.visible()
                await emit({"type": "text_delta", "turn": turn_count, "text": text})
            elif kind == "response.reasoning_summary_text.delta":
                await emit({"type": "thinking_delta", "turn": turn_count, "text": checked_text(item.get("delta", ""))})
            elif kind == "response.completed": response = item.get("response"); break
            elif kind in {"response.failed", "response.incomplete", "error"}:
                # Some gateways supply partial assistant text only in the
                # incomplete receipt. Never recover reasoning or calls here.
                receipt = item.get("response") or {}
                partial = receipt.get("output") or []
                usage = openai_usage(engine, _receipt_usage(receipt))
                details = receipt.get("incomplete_details")
                if details is not None and not isinstance(details, dict):
                    raise StreamInterrupted("Invalid Responses incomplete details.")
                limited = (kind == "response.incomplete" and receipt.get("status") == "incomplete"
                           and (details or {}).get("reason") == "max_output_tokens")
                text_parts = []
                valid = isinstance(partial, list) and not fragments.refusal
                for row in partial if valid else ():
                    if not isinstance(row, dict):
                        valid = False
                    elif row.get("type") == "function_call":
                        saw_call = True
                    elif row.get("type") == "message" and row.get("role") == "assistant":
                        if not isinstance(row.get("content"), list):
                            valid = False
                            continue
                        for block in row["content"]:
                            if isinstance(block, dict) and block.get("type") == "output_text" and isinstance(block.get("text"), str):
                                text_parts.append(block["text"])
                            else:
                                valid = False
                    elif row.get("type") != "reasoning":
                        valid = False
                if text_parts:
                    await reconcile("".join(text_parts))
                text = "".join(visible)
                if limited and valid and not saw_call and text.strip():
                    # Only portable assistant text is safe to put back on the
                    # wire. Incomplete native items are not completed receipts.
                    watch.metrics["finishReason"] = "length"
                    await watch.status("completed", force=True)
                    await emit({"type": "message_stop", "turn": turn_count, "stop_reason": "max_tokens"})
                    return SimpleNamespace(content=[engine._make_text_block(text)], stop_reason="max_tokens",
                                           usage=usage), [], False
                error = StreamInterrupted("Responses request did not complete. Existing effects retained.")
                error.usage = usage
                error.retry_truncated = limited and valid and saw_call and not answer_only
                raise error
        if not response or response.get("status") != "completed": raise StreamInterrupted("Responses stream ended without a completion receipt")
        output = response.get("output")
        try:
            validate_output(output)
        except ContextLimitError as exc:
            if visible or saw_call:
                raise StreamInterrupted("Invalid receipt after streamed Responses output.") from exc
            raise
        content = []
        for item in output:
            if item["type"] == "message":
                if (item.get("role") != "assistant" or item.get("status") not in (None, "completed")
                        or not isinstance(item.get("content"), list)):
                    raise StreamInterrupted("Invalid or unfinished Responses message.")
                for block in item["content"]:
                    if not isinstance(block, dict) or block.get("type") not in ("output_text", "refusal"):
                        raise StreamInterrupted("Undeclared Responses output content.")
                    refused = block["type"] == "refusal"
                    fragments.refusal |= refused
                    value = block.get("refusal" if refused else "text")
                    if not isinstance(value, str):
                        raise StreamInterrupted("Invalid Responses output text.")
                    content.append(engine._make_text_block(value))
            elif item["type"] == "function_call":
                if item.get("status") not in (None, "completed"):
                    raise StreamInterrupted("Responses returned an unfinished function call.")
                call = engine._make_tool_use_block(tool_id=item.get("call_id", ""), name=item.get("name", ""), input_payload={})
                try:
                    call.input = parse_tool_arguments(item.get("arguments", ""))
                except ToolProtocolError as error:
                    # Reject just the malformed call, not valid siblings. Keep
                    # its original arguments for audit and guarded replay.
                    call._argument_error = str(error)
                    call._raw_arguments = error.raw_text
                    item["arguments"] = error.raw_text
                content.append(call)
            elif item["type"] != "reasoning": raise ContextLimitError("Unexpected Responses output type")
        fragments.verify(output)
        if answer_only and (fragments.refusal or any(b.type == "tool_use" for b in content)
                            or not any(b.type == "text" and b.text.strip() for b in content)):
            raise StreamInterrupted("Missing text continuation. No call dispatched.")
        if not content:
            if visible:
                raise StreamInterrupted("Responses omitted all visible text from the final receipt.")
            raise ContextLimitError("Responses returned no visible answer or callable tool; history retained")
        usage = _receipt_usage(response)
        from xuloom.core.model_stream import checked_calls, scheduled
        await reconcile("".join(block.text for block in content if block.type == "text"))
        token_usage = openai_usage(engine, usage)
        for call in checked_calls(content, token_usage):
            await emit(scheduled(engine, call, turn_count))
        watch.metrics["reasoningItems"] = sum(item["type"] == "reasoning" for item in output)
        reasoning_tokens = (usage.get("output_tokens_details") or {}).get("reasoning_tokens")
        if type(reasoning_tokens) is int and reasoning_tokens >= 0:
            watch.metrics["reasoningTokens"] = reasoning_tokens
        stop = "tool_use" if any(item["type"] == "function_call" for item in output) else "end_turn"
        await watch.status("completed", force=True)
        await emit({"type": "message_stop", "turn": turn_count, "stop_reason": stop})
        return SimpleNamespace(content=content, stop_reason=stop, responses_output=output,
            usage=token_usage, _empty_response_retryable=not fragments.refusal), [], False
    except StreamAborted:
        await watch.status("cancelled", force=True)
        from xuloom.core.model_stream import AbortRequestedError
        raise AbortRequestedError("Abort requested while receiving model stream.") from None
    except asyncio.CancelledError:
        await watch.status("cancelled", force=True)
        raise
    except StreamInterrupted as error:
        error.partial_text = "".join(visible)
        watch.metrics["error"] = str(error)
        await watch.status("error", force=True)
        raise
    except Exception as error:
        watch.metrics["error"] = type(error).__name__
        await watch.status("error", force=True)
        raise
    finally:
        engine.active_stream = None
        await watch.close()
