"""Provider stream decoding over QueryEngine state; no separate lifecycle or scheduler."""
from typing import Any, Dict, List, Optional, TypeGuard
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import uuid
import os
from types import SimpleNamespace
from xuloom.core.reasoning import configured_profile, request_options
from xuloom.protocols.dsml import ToolTextFilter, ToolProtocolError, decode_tool_text, parse_tool_arguments, validate_arguments
from xuloom.protocols.stream_watch import StreamWatch, StreamAborted, StreamInterrupted, transport_lost
from xuloom.core.engine_state import EngineState


class AbortRequestedError(Exception):
    pass


@asynccontextmanager
async def _managed_stream(manager, watch):
    # Register cleanup inside the opening task so a simultaneous stop and
    # successful handshake cannot leave a live connection behind.
    stack = AsyncExitStack()
    try:
        stream = await watch.wait(stack.enter_async_context(manager))
        await watch.connected()
        yield stream
    finally:
        await watch.close(stack)


async def _until_abort(awaitable, abort_event):
    """Keep ownership of provider work through user abort and outer cancellation."""
    work = asyncio.ensure_future(awaitable)
    abort = asyncio.create_task(abort_event.wait())
    try:
        await asyncio.wait((work, abort), return_when=asyncio.FIRST_COMPLETED)
        if abort_event.is_set():
            raise AbortRequestedError("Abort requested while waiting for provider.")
        return work.result()
    finally:
        for task in (work, abort):
            if not task.done():
                task.cancel()
        await asyncio.gather(work, abort, return_exceptions=True)


def _wire_string(value: object) -> TypeGuard[str]:
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def checked_calls(content, usage=None, *, stop_reason=...):
    """Reject an ambiguous non-streamed batch before any of it can execute."""
    seen = set()
    calls = []
    for block in content:
        if isinstance(block, dict):
            block = SimpleNamespace(**block)
        if getattr(block, "type", "") != "tool_use":
            continue
        identity = getattr(block, "id", None)
        name = getattr(block, "name", None)
        if (not _wire_string(identity) or not identity.strip() or identity in seen
                or not _wire_string(name) or not name.strip() or not isinstance(getattr(block, "input", None), dict)):
            error = ToolProtocolError("Tool calls require unique nonempty IDs, a name and an object input.",
                                      code="invalid_tool_call", tool_name=name if _wire_string(name) else "")
            error.usage = usage
            raise error
        try:
            validate_arguments(block.input)
        except ValueError as exc:
            error = ToolProtocolError("Invalid tool input: " + str(exc), code="invalid_json_arguments", tool_name=name)
            error.usage = usage
            raise error from None
        seen.add(identity)
        calls.append(block)
    if stop_reason is not ... and bool(calls) != (stop_reason == "tool_use"):
        error = ToolProtocolError("Tool calls and response stop reason disagree.", code="invalid_tool_call")
        error.usage = usage
        raise error
    return calls


def scheduled(engine, block, turn):
    from xuloom.core.tool_names import resolve_name
    return {"type": "tool_scheduled", "turn": turn, "tool_name": resolve_name(engine, block.name) or block.name,
            "requested_name": getattr(block, "requested_name", block.name), "tool_use_id": block.id}


class ModelStream(EngineState):
    async def _receive_model_response(
        self,
        *,
        system_prompt: str,
        api_messages: list,
        tools_schema: list,
        turn_count: int,
        model_name: str,
        max_tokens: int,
        thinking_config: Optional[dict] = None,
        sys_print_callback=print,
        event_callback=None,
        answer_only: bool = False,
    ):
        """Returns (response, tool_entries, streaming_fallback_occurred)."""
        from xuloom.core.model_inputs import validate_media, validate_transport
        validate_media(api_messages, self._input_contract(model_name))
        validate_transport(api_messages, self.model_provider)
        self.tool_context["request_model"] = model_name
        tool_entries: List[Any] = []
        self.active_streaming_tool_entries = tool_entries
        previous_batch_gate = None
        current_safe_batch_gate = None
        current_safe_batch_tasks: Optional[List[asyncio.Task]] = None
        streaming_semaphore = asyncio.Semaphore(self.MAX_TOOL_CONCURRENCY)
        streaming_sibling_cancel = None
        async def stream_status(metrics):
            await self._emit_stream_event(event_callback, {"type": "stream_status", "turn": turn_count, "metrics": metrics})

        watch = None
        anthropic_text: List[str] = []

        deferred: List[Any] = []

        async def dispatch(raw_block, *, confirmed=False):
            # All native streams enter the same scheduler after name assembly.
            # Keep the exact provider block for persistence and replay.
            nonlocal previous_batch_gate, current_safe_batch_tasks, current_safe_batch_gate, streaming_sibling_cancel
            from xuloom.core.tool_names import normalize_call
            block = normalize_call(self, raw_block)
            safe = self._is_concurrency_safe(block.name, block.input)
            # A complete argument object does not confirm the enclosing batch.
            # Only independent reads may overlap the provider stream. A worker
            # launch can be concurrent but still have lasting effects.
            if not confirmed and (deferred or not safe or block.name in {"spawn_agent", "agent_tool"}):
                deferred.append(raw_block)
                return
            await self._emit_stream_event(event_callback, {
                "type": "tool_scheduled", "turn": turn_count, "tool_use_id": raw_block.id,
                "tool_name": block.name, "requested_name": raw_block.name,
            })
            if safe and current_safe_batch_tasks is None:
                current_safe_batch_gate = previous_batch_gate
                current_safe_batch_tasks = []
                streaming_sibling_cancel = asyncio.Event()
            elif not safe and current_safe_batch_tasks is not None:
                previous_batch_gate = asyncio.gather(*current_safe_batch_tasks)
                current_safe_batch_tasks = None
                current_safe_batch_gate = None
            work = asyncio.create_task(self._await_gate_and_execute_tool(
                current_safe_batch_gate if safe else previous_batch_gate, block, sys_print_callback,
                turn=turn_count, event_callback=event_callback, semaphore=streaming_semaphore,
                sibling_cancel=streaming_sibling_cancel if safe else None,
            ))
            if current_safe_batch_tasks is not None:
                current_safe_batch_tasks.append(work)
            else:
                previous_batch_gate = work
            tool_entries.append({"tool_use_id": raw_block.id, "task": work})

        try:
            await self._emit_stream_event(event_callback, {"type": "model_status", "status": "waiting", "turn": turn_count})
            if self.model_provider == "openai":
                openai_messages = self._clean_roles_for_openai_api(
                    api_messages, system_prompt, prepared=True,
                )
                create_kwargs = {
                    "model": model_name,
                    "messages": openai_messages,
                    "max_tokens": max_tokens,
                    "stream": True,
                    "stream_options": {"include_usage": True},
                }
                if tools_schema:
                    create_kwargs["tools"] = tools_schema
                profile = self.reasoning_profile if model_name == self.primary_model else configured_profile(self.model_provider, model_name, self.api_base_url)
                if profile is not None:
                    create_kwargs.update(request_options(profile, self.model_provider,
                        effort_override=self.reasoning_effort if model_name == self.primary_model else None, max_tokens=max_tokens))
                elif self.reasoning_effort and model_name == self.primary_model:
                    create_kwargs["reasoning_effort"] = self.reasoning_effort

                reasoning_fragments = []
                empty_response_retryable = True
                text_filter = ToolTextFilter()
                tool_calls: Dict[int, Any] = {}
                dispatched: Dict[int, Any] = {}
                identities: Dict[str, int] = {}
                finish_reason = "end_turn"
                usage_payload = self._make_usage_block()

                def invalid_call(detail):
                    if tool_entries:
                        # A preceding tool may already have performed an effect.
                        # Save its receipt; never auto-retry the entire batch.
                        raise StreamInterrupted(detail + " Previous operations retained; inspect before resuming.")
                    error = ToolProtocolError(detail)
                    error.usage = usage_payload
                    raise error

                from xuloom.core.tool_names import current
                labels = current(self).lookup

                async def dispatch_if_ready(idx, *, final=False):
                    # A later index can arrive before earlier name/argument fragments.
                    if idx in dispatched or (not final and idx != len(dispatched)):
                        return
                    record = tool_calls[idx]
                    if not final and (not record["id"] or not record["name"]):
                        return
                    # A complete JSON object can arrive before the last name
                    # fragment. A registered prefix can be a different tool.
                    if not final and any(name != record["name"] and name.startswith(record["name"]) for name in labels):
                        return
                    if not record["name"].strip():
                        invalid_call("Missing function name.")
                    if not record["id"]:
                        record["id"] = "call_" + uuid.uuid4().hex
                    raw_args = "".join(record["arguments"])
                    argument_error = ""
                    try:
                        parsed_args = parse_tool_arguments(raw_args)
                    except ToolProtocolError as exc:
                        if not final:
                            return
                        parsed_args, argument_error, raw_args = {}, str(exc), exc.raw_text
                    block = SimpleNamespace(type="tool_use", id=record["id"], name=record["name"],
                                            input=parsed_args, _argument_error=argument_error, _raw_arguments=raw_args)
                    dispatched[idx] = block
                    await dispatch(block)

                watch = StreamWatch(self.abort_event, stream_status)
                await watch.status("waiting", force=True)
                stream = await watch.open(self.client.chat.completions.create(**create_kwargs, **watch.request_options()))
                self.active_stream = watch
                await watch.connected()
                await self._emit_stream_event(event_callback, {
                    "type": "message_start",
                    "turn": turn_count,
                })

                last_tool_index = -1

                iterator = stream.__aiter__()
                while True:
                    try:
                        chunk = await watch.wait(iterator.__anext__())
                    except StopAsyncIteration:
                        break
                    except (StreamAborted, StreamInterrupted):
                        raise
                    except Exception as exc:
                        # Only the optional usage trailer remains after a finish marker.
                        # Validate the terminal batch below, exactly as on clean EOF.
                        lost = transport_lost(exc)
                        if watch.terminal_at is not None and lost:
                            break
                        error = StreamInterrupted("模型流传输中断，已收到的内容保留。请检查后继续，不会自动重放工具操作。")
                        error.resume_text = bool(lost and not tool_calls and empty_response_retryable
                                                 and text_filter.emitted == len(text_filter.text)
                                                 and text_filter.text.strip())
                        error.usage = usage_payload
                        raise error from exc
                    terminal_seen = watch.terminal_at is not None
                    await watch.chunk(chunk)
                    if self.abort_event.is_set():
                        raise AbortRequestedError("Abort requested during OpenAI streaming response.")
                    chunk_usage = getattr(chunk, "usage", None)
                    if chunk_usage is not None:
                        from xuloom.core.engine_parts.usage import openai_usage
                        usage_payload = openai_usage(self, chunk_usage, chat=True)

                    choices = list(getattr(chunk, "choices", []) or [])
                    if not choices:
                        if watch.terminal_at is not None and chunk_usage is not None:
                            break
                        continue

                    choice = choices[0]
                    delta = getattr(choice, "delta", None)
                    if terminal_seen and (getattr(delta, "tool_calls", None) or getattr(delta, "content", None)
                                          or getattr(delta, "refusal", None) or getattr(choice, "finish_reason", None)):
                        raise StreamInterrupted("Received more model output after the final response marker.")
                    termination = str(getattr(choice, "finish_reason", None) or "").strip().lower()
                    if termination == "content_filter":
                        empty_response_retryable = False
                    if termination:
                        finish_reason = self._map_openai_finish_reason(termination)
                    if delta is not None:
                        reasoning = getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None)
                        if isinstance(reasoning, str):
                            reasoning_fragments.append(reasoning)
                        refusal = getattr(delta, "refusal", None)
                        if isinstance(refusal, str) and refusal.strip():
                            empty_response_retryable = False
                        delta_text = getattr(delta, "content", None) or refusal
                        if delta_text:
                            visible_delta = text_filter.feed(delta_text)
                            if visible_delta:
                                await self._emit_stream_event(event_callback, {"type": "text_delta", "turn": turn_count, "text": visible_delta})
                                await watch.visible()

                        if answer_only and getattr(delta, "tool_calls", None):
                            raise StreamInterrupted("正文续写期间收到工具请求，未执行。已有内容已保留。")
                        for tool_delta in list(getattr(delta, "tool_calls", []) or []):
                            index = getattr(tool_delta, "index", 0)
                            if type(index) is not int or index < 0:
                                invalid_call("Tool call index must be a nonnegative integer.")
                            record = tool_calls.setdefault(index, {"id": "", "name": "", "arguments": []})
                            identity = getattr(tool_delta, "id", None)
                            if identity is not None:
                                if (not _wire_string(identity) or not identity.strip()
                                        or (record["id"] and record["id"] != identity)
                                        or identities.setdefault(identity, index) != index):
                                    invalid_call("Tool calls require stable, unique IDs.")
                                record["id"] = identity
                            fn = getattr(tool_delta, "function", None)
                            name = getattr(fn, "name", None)
                            arguments = getattr(fn, "arguments", None)
                            if (index in dispatched and not name and isinstance(arguments, str)
                                    and not arguments.strip(" \r\n\t")):
                                continue
                            if index in dispatched and (name or arguments):
                                invalid_call("A later fragment tried to change a dispatched call.")
                            if name:
                                if not _wire_string(name):
                                    invalid_call("Function names must be UTF-8 strings.")
                                record["name"] += name
                            if arguments:
                                if not isinstance(arguments, str):
                                    invalid_call("Function arguments must be JSON text.")
                                record["arguments"].append(arguments)
                            if (index > last_tool_index and last_tool_index >= 0
                                    and empty_response_retryable and not termination):
                                await dispatch_if_ready(last_tool_index)
                            last_tool_index = max(last_tool_index, index)

                    if getattr(choice, "finish_reason", None) and (
                            not termination or finish_reason not in {"end_turn", "tool_use", "max_tokens"}):
                        error = StreamInterrupted("模型返回了未确认完成的结束状态，已保留收到的内容。")
                        error.usage = usage_payload
                        raise error
                    if watch.terminal_at is not None and chunk_usage is not None:
                        break

                if watch.terminal_at is None:
                    raise StreamInterrupted("模型连接在收到结束标记前断开，已有内容可能不完整，已保留。请检查后继续，不会自动重放工具操作。")
                full_text = text_filter.text
                from xuloom.protocols.dsml import marker_position
                if answer_only and (not full_text.strip() or not empty_response_retryable
                                    or finish_reason == "tool_use" or marker_position(full_text) is not None):
                    error = StreamInterrupted("未收到有效的续写正文，未执行工具。已有内容已保留。")
                    error.usage = usage_payload
                    raise error
                if ((finish_reason == "max_tokens" or not empty_response_retryable)
                        and (tool_calls or marker_position(full_text) is not None)):
                    truncated = finish_reason == "max_tokens" and empty_response_retryable
                    error = StreamInterrupted(
                        "工具参数达到模型输出上限，未执行截断的调用。请核对已有结果后分步继续。"
                        if truncated else "模型服务过滤了本次工具输出，未执行未完成的调用。请核对已有结果。")
                    error.usage = usage_payload
                    error.retry_truncated = truncated and not tool_entries
                    raise error
                if not tool_calls:
                    try:
                        def compatibility_schema(name, declared):
                            from xuloom.core.tool_names import current, resolve_name
                            target = resolve_name(self, name)
                            if target and current(self).names.get(target) in declared:
                                return self.available_tools[target].get_tool_definition()["input_schema"]
                            return None
                        full_text, recovered = decode_tool_text(full_text, tools_schema, compatibility_schema=compatibility_schema)
                    except ToolProtocolError as exc:
                        exc.usage = usage_payload
                        raise
                    for index, call in enumerate(recovered):
                        tool_calls[index] = {**call, "arguments": [call["arguments"]]}
                else:
                    # Native calls take precedence over a duplicate leaked envelope.
                    position = marker_position(full_text)
                    if position is not None:
                        full_text = full_text[:position]
                if finish_reason == "tool_use" and not tool_calls:
                    invalid_call("Tool termination received without tool calls.")
                await watch.status("completed", force=True)
                tail = text_filter.finish(full_text)
                if tail:
                    await self._emit_stream_event(event_callback, {"type": "text_delta", "turn": turn_count, "text": tail})
                if tool_calls:
                    finish_reason = "tool_use"
                for idx in sorted(tool_calls):
                    await dispatch_if_ready(idx, final=True)
                for raw_block in deferred:
                    await dispatch(raw_block, confirmed=True)

                content_blocks = [self._make_text_block(full_text)] if full_text else []
                content_blocks.extend(dispatched[idx] for idx in sorted(dispatched))

                await self._emit_stream_event(event_callback, {
                    "type": "message_stop",
                    "turn": turn_count,
                    "stop_reason": finish_reason,
                })
                from xuloom.core.request_flow import connection_id
                return SimpleNamespace(
                    stop_reason=finish_reason,
                    _empty_response_retryable=empty_response_retryable,
                    content=content_blocks,
                    usage=usage_payload,
                    _openai_reasoning=({"connection": connection_id(
                        self.api_base_url or "", self._api_key), "model": model_name, "content": "".join(reasoning_fragments)}
                        if reasoning_fragments else None),
                ), tool_entries, False

            system_blocks = self._build_cached_system_blocks(system_prompt)
            stream_kwargs = {
                "model": model_name,
                "system": system_blocks,
                "messages": api_messages,
                "tools": tools_schema,
                "max_tokens": max_tokens,
            }
            profile = self.reasoning_profile if model_name == self.primary_model else configured_profile(self.model_provider, model_name, self.api_base_url)
            if profile is not None:
                stream_kwargs.update(request_options(profile, self.model_provider,
                    effort_override=self.reasoning_effort if model_name == self.primary_model else None, max_tokens=max_tokens))
            elif thinking_config is not None and self._thinking_config_explicit and self._is_native_anthropic():
                stream_kwargs["thinking"] = thinking_config

            anthropic_progress = False
            final_message = None
            anthropic_calls: Dict[str, Any] = {}
            anthropic_json: Dict[int, List[str]] = {}
            try:
                watch = StreamWatch(self.abort_event, stream_status)
                await watch.status("waiting", force=True)
                async with _managed_stream(self.client.messages.stream(**stream_kwargs), watch) as stream:
                    # The context manager owns closing this stream on abort.
                    self.active_stream = watch
                    anthropic_phase = "connected"
                    await self._emit_stream_event(event_callback, {"type": "model_status", "status": "connected", "turn": turn_count})
                    while True:
                        try:
                            event = await watch.wait(stream.__anext__())
                        except StopAsyncIteration:
                            break

                        event_type = getattr(event, "type", "")
                        if event_type in {"content_block_start", "content_block_delta", "content_block_stop"}:
                            anthropic_progress = True
                            await watch.anthropic_block(event)
                        if event_type == "message_start":
                            await self._emit_stream_event(event_callback, {
                                "type": "message_start",
                                "turn": turn_count,
                            })
                        elif event_type == "content_block_delta":
                            delta = getattr(event, "delta", None)
                            if delta is not None and getattr(delta, "type", "") == "input_json_delta":
                                anthropic_json.setdefault(event.index, []).append(delta.partial_json)
                            if getattr(delta, "type", "") == "thinking_delta" and anthropic_phase != "reasoning":
                                anthropic_phase = "reasoning"
                                await self._emit_stream_event(event_callback, {"type": "model_status", "status": "reasoning", "turn": turn_count})
                            if getattr(delta, "type", "") == "text_delta":
                                if anthropic_phase != "receiving":
                                    await self._emit_stream_event(event_callback, {"type": "model_status", "status": "receiving", "turn": turn_count})
                                anthropic_phase = "receiving"
                                anthropic_text.append(getattr(delta, "text", ""))
                                await self._emit_stream_event(event_callback, {
                                    "type": "text_delta",
                                    "turn": turn_count,
                                    "text": getattr(delta, "text", ""),
                                })
                        elif event_type == "content_block_stop":
                            content_block = getattr(event, "content_block", None)
                            if getattr(content_block, "type", "") == "tool_use":
                                checked_calls([content_block])
                                raw_block = SimpleNamespace(**self._block_to_dict(content_block))
                                # The SDK snapshot permits partial JSON. Never run
                                # a default argument reconstructed from a prefix.
                                if event.index in anthropic_json:
                                    raw_args = "".join(anthropic_json.pop(event.index))
                                    try:
                                        if parse_tool_arguments(raw_args) != raw_block.input:
                                            raise ToolProtocolError("Tool arguments disagree with the streamed JSON.", raw_text=raw_args)
                                    except ToolProtocolError as error:
                                        raw_block._argument_error = str(error)
                                        raw_block._raw_arguments = error.raw_text
                                if raw_block.id in anthropic_calls:
                                    raise StreamInterrupted("Provider reused a tool ID. Previous operations retained.")
                                anthropic_calls[raw_block.id] = raw_block
                                await dispatch(raw_block)

                            await self._emit_stream_event(event_callback, {
                                "type": "content_block_stop",
                                "turn": turn_count,
                                "index": getattr(event, "index", None),
                            })
                        elif event_type == "message_stop":
                            # The SDK snapshot is complete here. Draining the
                            # HTTP body can wait indefinitely on a live socket.
                            final_message = stream.current_message_snapshot
                            break

                    if final_message is None:
                        raise StreamInterrupted("Stream ended before message_stop. Inspect the retained output before continuing.")
                    prefix = "".join(anthropic_text)
                    text = "".join(item.text for item in final_message.content if getattr(item, "type", "") == "text")
                    if not text.startswith(prefix):
                        raise StreamInterrupted("Anthropic receipt changed previously streamed output.")
                    if len(text) > len(prefix):
                        tail = text[len(prefix):]
                        anthropic_text.append(tail)
                        watch.metrics["textChars"] += len(tail)
                        await watch.visible()
                        await self._emit_stream_event(event_callback, {"type": "text_delta", "turn": turn_count, "text": tail})
                    calls = checked_calls(final_message.content, getattr(final_message, "usage", None),
                                          stop_reason=getattr(final_message, "stop_reason", None))
                    if (anthropic_json
                            or [call.id for call in calls] != list(anthropic_calls)
                            or any(call.name != anthropic_calls[call.id].name or call.input != anthropic_calls[call.id].input
                                   for call in calls)):
                        raise StreamInterrupted("Final tool calls differ from the dispatched stream. Previous operations retained.")
                    if any(getattr(call, "_argument_error", "") for call in anthropic_calls.values()):
                        final_message.content = [anthropic_calls[item.id] if item.type == "tool_use" else item
                                                 for item in final_message.content]
                    watch.metrics["finishReason"] = final_message.stop_reason
                    await watch.status("completed", force=True)
                    await self._emit_stream_event(event_callback, {"type": "message_stop", "turn": turn_count,
                                                                  "stop_reason": final_message.stop_reason})
                    for raw_block in deferred:
                        await dispatch(raw_block, confirmed=True)
                    return final_message, tool_entries, False
            except (AbortRequestedError, StreamAborted):
                raise
            except Exception as stream_err:
                if tool_entries and not isinstance(stream_err, StreamInterrupted):
                    from xuloom.core.run_result import PersistenceError
                    if not isinstance(stream_err, PersistenceError):
                        raise StreamInterrupted("Tool stream ended unexpectedly. Inspect prior operations before continuing.") from stream_err
                if self._is_context_overflow_error(stream_err):
                    raise
                from xuloom.core.network import model_error_diagnostic
                diagnostic = model_error_diagnostic(stream_err)
                from xuloom.core.run_result import PersistenceError
                if isinstance(stream_err, (PersistenceError, ToolProtocolError, StreamInterrupted)):
                    raise
                if anthropic_progress and diagnostic.get("http_status") is None and diagnostic["category"] != "network":
                    raise
                if anthropic_progress:
                    raise StreamInterrupted("模型流传输中断，已收到的内容保留。不会自动重发此请求或重放工具。") from stream_err
                if diagnostic.get("http_status") is not None and not diagnostic["retryable"]:
                    raise
                await self._cancel_streaming_tool_tasks(tool_entries)
                tool_entries.clear()
                previous_batch_gate = None
                current_safe_batch_gate = None
                current_safe_batch_tasks = None

                disable_fallback = os.environ.get(
                    "XULOOM_DISABLE_NONSTREAMING_FALLBACK", ""
                )
                pre_output_transient = diagnostic["stream_error"] and diagnostic["category"] in {"service", "rate_limit"}
                if disable_fallback or self.network_mode == "auto" and not pre_output_transient:
                    raise

                sys_print_callback(
                    "[dim yellow]↳ Streaming request failed mid-stream; "
                    "retrying as non-streaming request.[/dim yellow]"
                )
                await self._emit_stream_event(event_callback, {"type": "model_retry", "message": "流式请求失败，正在重试非流式请求。", "turn": turn_count})
                if pre_output_transient:
                    await asyncio.sleep(0.5)
                    if self.abort_event.is_set():
                        raise AbortRequestedError("Abort requested before model retry.")
                create_kwargs = {
                    k: v for k, v in stream_kwargs.items()
                }
                response = await _until_abort(self.client.messages.create(**create_kwargs), self.abort_event)
                checked_calls(response.content, getattr(response, "usage", None),
                              stop_reason=getattr(response, "stop_reason", None))
                await self._emit_stream_event(event_callback, {
                    "type": "message_start",
                    "turn": turn_count,
                })
                for block in response.content:
                    btype = getattr(block, "type", "")
                    if btype == "text":
                        await self._emit_stream_event(event_callback, {
                            "type": "text_delta",
                            "turn": turn_count,
                            "text": getattr(block, "text", ""),
                        })
                    elif btype == "tool_use":
                        await self._emit_stream_event(event_callback, scheduled(self, block, turn_count))
                await self._emit_stream_event(event_callback, {
                    "type": "message_stop",
                    "turn": turn_count,
                    "stop_reason": getattr(response, "stop_reason", None),
                })
                return response, [], True
        except StreamAborted:
            await self._cancel_streaming_tool_tasks(tool_entries)
            if watch:
                await watch.status("cancelled", force=True)
            raise AbortRequestedError("Abort requested while receiving model stream.")
        except StreamInterrupted as exc:
            exc.partial_text = text_filter.text[:text_filter.emitted] if self.model_provider == "openai" else "".join(anthropic_text)
            await self._cancel_streaming_tool_tasks(tool_entries)
            exc.tool_results = [entry["task"].result() for entry in tool_entries
                                if entry["task"].done() and not entry["task"].cancelled() and entry["task"].exception() is None]
            if watch:
                watch.metrics["error"] = str(exc)
                await watch.status("error", force=True)
            raise
        except BaseException:
            # Ownership passes to the turn loop only on a successful return.
            await self._cancel_streaming_tool_tasks(tool_entries)
            raise
        finally:
            try:
                if self.model_provider == "openai" and watch is not None:
                    try:
                        await watch.close()
                    except asyncio.CancelledError:
                        await self._cancel_streaming_tool_tasks(tool_entries)
                        raise
            finally:
                self.active_stream = None
                self.active_streaming_tool_entries = []
