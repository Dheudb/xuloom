"""Turn failure handling: rollback, max-token continuation, protocol repair and context overflow."""
import asyncio
import json
import uuid
from types import SimpleNamespace
from xuloom.core.messages import create_assistant_message, create_user_message, get_msg_uuid
from xuloom.core.model_stream import AbortRequestedError
from xuloom.core.run_result import PersistenceError, finish_run_async
from xuloom.core.storage import artifact_directory
from xuloom.core.runtime_policy import policy_for
from xuloom.protocols.dsml import ToolProtocolError
from xuloom.protocols.stream_watch import StreamInterrupted
from xuloom.core.engine_parts.loop import _CONTINUE
from xuloom.core.engine_state import EngineState


class TurnRecoveryMixin(EngineState):
    """Turn failure handling: rollback, max-token continuation, protocol repair and context overflow."""

    def _rollback_incomplete_tool_turn(self, assistant_message: dict) -> bool:
        if not assistant_message or not self.messages:
            return False

        # Roll back only the current unpaired tool request. An exception in
        # finalization must not remove a valid answer or an applied tool receipt.
        content = assistant_message.get("content")
        if not isinstance(content, list) or not any(
                isinstance(block, dict) and block.get("type") == "tool_use" for block in content):
            return False
        target = get_msg_uuid(assistant_message)
        if target and any(m.get("_source_assistant_uuid") == target and m.get("_is_tool_result")
                          for m in self.messages):
            return False
        for index in range(len(self.messages) - 1, -1, -1):
            if self.messages[index] is assistant_message:
                del self.messages[index]
                self._sync_message_context()
                return True
        return False

    async def _wait_empty_response_retry(self, delay):
        """Back off without blocking stop or durable user input."""
        signals = [asyncio.create_task(self.abort_event.wait()),
                   asyncio.create_task(self.user_input_event.wait())]
        try:
            await asyncio.wait(signals, timeout=delay, return_when=asyncio.FIRST_COMPLETED)
            if self.abort_event.is_set():
                raise AbortRequestedError("Abort requested during empty response recovery.")
        finally:
            for task in signals:
                if not task.done(): task.cancel()
            await asyncio.gather(*signals, return_exceptions=True)

    async def _recover_empty_response(self, assistant_message, loop_state, turn_count, event_callback):
        # Empty output is neither completion nor permission to replay saved tools.
        assistant_message["_stop_reason"] = "empty_response"
        if assistant_message.get("_empty_response_retryable") is False:
            return await finish_run_async(self, "模型返回拒绝或过滤结束；已有结果保留，未自动重试。", "empty_response")
        attempt = loop_state["empty_response_streak"] + 1
        loop_state["empty_response_streak"] = attempt
        delay = min(30, 2 ** min(attempt - 1, 5))
        self.messages.append(create_user_message(
            "The last response ended without an answer or tool call. Continue the original task from saved results without repeating completed actions.",
            is_meta=True, is_continuation=True, origin="empty_response_recovery"))
        self._sync_message_context()
        # Checkpoint before notifying or sending another paid request.
        await self._confirm_checkpoint()
        await self._record_loop_transition("empty_response_recovery", turn=turn_count,
            event_callback=event_callback, attempt=attempt, delay_seconds=delay)
        await self._emit_stream_event(event_callback, {"type": "model_retry", "reason": "empty_response",
            "message": "模型未返回正文或工具调用，正在继续当前任务；已完成操作保留。",
            "retrying": True, "attempt": attempt, "delay_seconds": delay})
        await self._wait_empty_response_retry(delay)
        loop_state["continue_reason"] = "empty_response_recovery"
        return _CONTINUE

    def _build_continuation_prompt(self) -> str:
        return (
            "<system-reminder>\n"
            "The previous assistant response stopped because the output token budget was exhausted.\n"
            "Continue immediately from where you left off. Do not repeat completed content.\n"
            "</system-reminder>"
        )

    async def _recover_max_tokens(self, streaming_tool_entries, loop_state, turn_count, sys_print_callback, event_callback):
        """Continue after a max_tokens stop, escalating the output limit once."""
        if streaming_tool_entries:
            await self._cancel_streaming_tool_tasks(streaming_tool_entries)
        loop_state["max_tokens_recovery_attempts"] += 1
        remaining_output_budget = self._remaining_output_budget(loop_state)
        if remaining_output_budget is not None and remaining_output_budget <= 0:
            await self._record_loop_transition(
                "session_output_budget_exhausted",
                turn=turn_count,
                event_callback=event_callback,
                session_output_budget=loop_state["session_output_budget"],
                output_tokens_used=self.session_token_usage.get("output_tokens", 0),
            )
            return await finish_run_async(self, "已达到已设置的输出 Token 预算，已有结果已保存。", 'budget_exhausted')
        transition_reason = "max_output_tokens_recovery"
        if (
            loop_state["max_tokens_recovery_attempts"] >= policy_for(self).output_escalation_after
            and loop_state["max_tokens_escalations"] < 1
        ):
            _, model_limit = self._get_model_max_output_tokens(loop_state["active_model"])
            loop_state["max_tokens"] = min(model_limit, max(loop_state["max_tokens"], 64000))
            loop_state["max_tokens_escalations"] += 1
            transition_reason = "max_output_tokens_escalate"
        if remaining_output_budget is not None:
            loop_state["max_tokens"] = min(loop_state["max_tokens"], remaining_output_budget)
        self.messages.append(create_user_message(
            self._build_continuation_prompt(),
            is_meta=True, is_continuation=True,
            origin="system_continuation",
        ))
        self._sync_message_context()
        await self._confirm_checkpoint()
        await self._record_loop_transition(
            transition_reason,
            turn=turn_count,
            event_callback=event_callback,
            max_tokens=loop_state["max_tokens"],
            recovery_attempts=loop_state["max_tokens_recovery_attempts"],
            remaining_output_budget=remaining_output_budget,
        )
        sys_print_callback(
            f"[dim yellow]↳ Continuing after max_tokens stop ({transition_reason}, budget={loop_state['max_tokens']}).[/dim yellow]"
        )
        return _CONTINUE

    async def _resume_text(self, prefix, loop_state, counters, turn_count, event_callback):
        """Continue one dropped text stream from a durable prefix, never replay a tool batch."""
        counters["text_resume"] = 1
        loop_state["answer_only"] = True
        loop_state.setdefault("answer_parts", []).append(prefix)
        self.messages.append(create_assistant_message(prefix, model=loop_state["active_model"], stop_reason="stream_resume"))
        self.messages.append(create_user_message(
            "The connection broke during your answer. Return only the remaining text immediately after the previous "
            "assistant message. Do not repeat it, restart the task, or call tools.",
            is_meta=True, is_continuation=True, origin="system_continuation"))
        self._sync_message_context()
        await self._confirm_checkpoint()
        await self._emit_stream_event(event_callback, {"type": "message_stop", "turn": turn_count,
                                                        "stop_reason": "stream_resume"})
        await self._record_loop_transition("stream_resume", turn=turn_count, event_callback=event_callback)
        await self._emit_stream_event(event_callback, {"type": "model_retry", "turn": turn_count,
            "message": "网络中断，正在从已保存的正文继续。续写期间禁用工具。"})
        return _CONTINUE

    async def _handle_turn_exception(self, e, assistant_message, request, tools_schema, loop_state, counters,
                                     turn_count, sys_print_callback, event_callback):
        """Map a turn failure to recovery (`_CONTINUE`) or a terminal RunResult."""
        await self._dispatch_hook("TurnError", self._hook_payload(
            "TurnError", turn=turn_count, error_type=type(e).__name__,
            cancelled=isinstance(e, AbortRequestedError)))
        from xuloom.agents.external.runtime import ExternalExecutionError
        from xuloom.core.output_limits import ModelBudgetError
        from xuloom.observability.cost import CostLimitError
        cause = e
        seen = set()
        while cause is not None and id(cause) not in seen:
            if isinstance(cause, CostLimitError):
                return await self._stop_for_cost(str(cause), turn_count, event_callback)
            seen.add(id(cause))
            cause = cause.__cause__ or cause.__context__
        if isinstance(e, (ExternalExecutionError, ModelBudgetError)):
            return await finish_run_async(self, str(e), e.reason if isinstance(e, ExternalExecutionError) else "budget_exhausted")
        if loop_state.get("answer_only") and not isinstance(
                e, (StreamInterrupted, AbortRequestedError, PersistenceError)):
            # Failure to open the one continuation must not select a fallback
            # model or enter ordinary tool-protocol repair.
            e = StreamInterrupted("正文续写失败，已保存先前内容。")
        if isinstance(e, ToolProtocolError):
            return await self._repair_tool_protocol(e, request, tools_schema, loop_state, counters,
                                                    turn_count, sys_print_callback, event_callback)
        if isinstance(e, AbortRequestedError):
            rolled_back = self._rollback_incomplete_tool_turn(assistant_message)
            await self._record_loop_transition(
                "user_abort",
                turn=turn_count,
                event_callback=event_callback,
                rolled_back=rolled_back,
            )
            self.active_stream = None
            self.active_streaming_tool_entries = []
            return await finish_run_async(self, ("[bold yellow]Turn aborted.[/bold yellow] "
                "The current agent turn was interrupted and cleanup has completed."), 'cancelled')
        if isinstance(e, StreamInterrupted):
            if (e.usage is not None or e.partial_text) and request is not None:
                blocks = [self._make_text_block(e.partial_text)] if e.partial_text else []
                self._record_token_usage(SimpleNamespace(usage=e.usage, content=blocks), loop_state, turn_count,
                    system_prompt=request["system_prompt"], api_messages=request["api_messages"], tools_schema=tools_schema,
                    thinking_config=request["thinking_config"])
            if e.retry_truncated and not e.tool_results and not self.abort_event.is_set():
                attempt = counters.get("truncated_batches", 0) + 1
                counters["truncated_batches"] = attempt
                remaining = self._remaining_output_budget(loop_state)
                if remaining is not None and remaining <= 0:
                    return await finish_run_async(self, "已达到输出 Token 预算，未执行截断的工具。", "budget_exhausted")
                if attempt <= 2:
                    # Never feed partial arguments back as instructions or replay a dispatched batch.
                    self.messages.append(create_user_message(
                        "Your last tool response hit the output limit before dispatch. No call in that response ran. "
                        "Continue from the last saved result. Do not repeat completed actions. Use one small tool call "
                        "at a time, concise reasoning, and split large writes into incremental edits of at most "
                        + ("2000" if attempt == 1 else "500") + " characters per step.",
                        is_meta=True, origin="tool_protocol"))
                    self._sync_message_context()
                    await self._confirm_checkpoint()
                    await self._record_loop_transition("truncated_tool_recovery", turn=turn_count,
                        event_callback=event_callback, attempt=attempt)
                    await self._emit_stream_event(event_callback, {"type": "model_retry", "turn": turn_count,
                        "message": f"模型输出达到上限，未执行本批工具。正在请求分步生成（{attempt}/2）。"})
                    return _CONTINUE
            if (e.resume_text and e.partial_text.strip() and not e.tool_results and not counters.get("text_resume")
                    and not self.abort_event.is_set() and not self.user_inbox and self.vcr_manager.mode == "off"
                    and (loop_state["max_turns"] is None or turn_count < loop_state["max_turns"])
                    and self._remaining_output_budget(loop_state) != 0):
                workers = self.tool_context["subagent_tasks"]
                if (not any(not task.done() for task in workers.tasks.values())
                        and not set(workers.results) - workers.delivered):
                    return await self._resume_text(e.partial_text, loop_state, counters, turn_count, event_callback)
            partial = create_assistant_message(e.partial_text or str(e), model=loop_state["active_model"], stop_reason="stream_interrupted")
            if not e.partial_text:
                partial["_is_meta"] = True
            self.messages.append(partial)
            if e.tool_results:
                from xuloom.core.tool_execution import INTERRUPTED_RESULTS
                self.messages.append(create_user_message(INTERRUPTED_RESULTS +
                    json.dumps(e.tool_results, ensure_ascii=False, default=str), is_meta=True, origin="stream_interrupted"))
            self._sync_message_context()
            from xuloom.core.network import model_error_diagnostic, model_error_message
            diagnostic = model_error_diagnostic(e)
            message = model_error_message(e) if diagnostic.get("http_status") is not None else str(e)
            await self._emit_stream_event(event_callback, {"type": "model_error", "turn": turn_count,
                "message": message, "diagnostic": diagnostic})
            return await finish_run_async(self, message, 'stream_interrupted', diagnostic=diagnostic)
        if isinstance(e, PersistenceError):
            return await finish_run_async(self, "Storage checkpoint failed: " + str(e), 'persistence_error')
        from xuloom.core.model_inputs import UnsupportedInput
        if isinstance(e, UnsupportedInput):
            return await finish_run_async(self, str(e), 'unsupported_input')
        if assistant_message is not None:
            # The model already replied. A local observer or finalization error
            # must not cause fallback sampling or another execution attempt.
            self._rollback_incomplete_tool_turn(assistant_message)
            return await finish_run_async(self, f"处理模型回复时发生异常（{type(e).__name__}）。请核对已有操作和回执后继续。",
                              "execution_error")
        if (
            self._is_model_fallback_error(e)
            and loop_state["active_model"] != self.fallback_model
            and self.fallback_model
        ):
            self._strip_thinking_signatures_from_history()
            loop_state["active_model"] = self.fallback_model
            loop_state["fallback_count"] += 1
            await self._record_loop_transition(
                "model_fallback",
                turn=turn_count,
                event_callback=event_callback,
                fallback_model=self.fallback_model,
                error=str(e),
            )
            sys_print_callback(
                f"[dim yellow]↳ Primary model failed; retrying current turn with fallback model {self.fallback_model}.[/dim yellow]"
            )
            return _CONTINUE
        if self._is_context_overflow_error(e):
            if await self._recover_context_overflow(loop_state, turn_count, sys_print_callback, event_callback):
                return _CONTINUE
        from xuloom.core.network import model_error_message, model_error_diagnostic
        diagnostic = model_error_diagnostic(e)
        await self._emit_stream_event(event_callback, {"type": "model_error", "turn": turn_count,
            "message": model_error_message(e), "diagnostic": diagnostic})
        return await finish_run_async(self, model_error_message(e), 'api_error', diagnostic=diagnostic)

    async def _repair_tool_protocol(self, e, request, tools_schema, loop_state, counters, turn_count,
                                    sys_print_callback, event_callback):
        """Return a rejected call to the model for correction without replaying prior side effects."""
        # DSML is decoded atomically before dispatch. Earlier successful
        # turns and their side effects must never be rolled back/replayed.
        counters["protocol_failures"] += 1
        protocol_failures = counters["protocol_failures"]
        diagnostic = ""
        try:
            directory = artifact_directory(self.session_cwd) / self.session_id / "protocol-errors"
            directory.mkdir(parents=True, exist_ok=True)
            target = directory / (uuid.uuid4().hex + ".json")
            target.write_text(json.dumps({"code": e.code, "detail": str(e), "tool": e.tool_name,
                "turn": turn_count, "raw_completion": e.raw_text}, ensure_ascii=False, indent=2), encoding="utf-8")
            diagnostic = str(target)
        except OSError:
            pass
        if e.usage is not None and request is not None:
            self._record_token_usage(SimpleNamespace(usage=e.usage, content=[self._make_text_block(e.raw_text)]), loop_state, turn_count,
                system_prompt=request["system_prompt"], api_messages=request["api_messages"], tools_schema=tools_schema,
                thinking_config=request["thinking_config"])
        message = "工具调用格式错误，正在请求模型修正。已完成的操作保留。"
        await self._record_loop_transition("tool_protocol_repair",
            turn=turn_count, event_callback=event_callback, code=e.code, detail=str(e),
            retrying=True, attempt=protocol_failures, diagnostic=diagnostic)
        await self._emit_stream_event(event_callback, {"type": "tool_protocol_error", "message": message,
            "retrying": True, "attempt": protocol_failures,
            "detail": str(e), "diagnostic": diagnostic})
        sys_print_callback(message)
        if e.visible_text.strip():
            partial = create_assistant_message(e.visible_text, model=loop_state["active_model"], stop_reason="protocol_error")
            partial["_is_meta"] = True
            self.messages.append(partial)
        repair_feedback = ("\n\n[Tool protocol error: current completion rejected before any of its calls executed]\n" + str(e) +
            "\nCorrect the tool call using the currently declared tools schema. Prefer native function/tool_calls. "
            "Arguments must be a JSON object; arrays must be actual arrays, not serialized strings. "
            "If using DSML, use only declared parameter names, each exactly once, and close every tag. "
            "Continue the user's selected skill/workflow from the last successful tool result. "
            "Do not repeat completed commands, submissions or agent launches. Do not substitute an ordinary answer for the requested workflow.")
        if e.code == "unavailable_tool":
            from xuloom.core.tool_names import correction
            repair_feedback += "\n" + correction(self, e.tool_name)
        from xuloom.core import tool_feedback
        repair_message = create_user_message(repair_feedback, is_meta=True, origin="tool_protocol")
        self.messages.append(repair_message)
        await tool_feedback.rejected(self, e, repair_message, turn_count, event_callback)
        self._sync_message_context()
        await self._confirm_checkpoint()
        return _CONTINUE

    async def _recover_context_overflow(self, loop_state, turn_count, sys_print_callback, event_callback) -> bool:
        """Withhold-then-recover a context overflow; True means retry the turn.

        Stages grow more aggressive: shrink max_tokens, normal compaction, aggressive compaction.
        """
        retries = loop_state.get("reactive_compact_retries", 0)
        # Stage 1: reduce max_tokens (zero-cost, no data loss)
        current_max = loop_state["max_tokens"]
        if retries == 0 and current_max > 4096:
            new_max = max(4096, current_max // 2)
            loop_state["max_tokens"] = new_max
            loop_state["reactive_compact_retries"] = 1
            await self._record_loop_transition(
                "reactive_withhold_stage1",
                turn=turn_count,
                event_callback=event_callback,
                old_max=current_max,
                new_max=new_max,
            )
            sys_print_callback(
                f"[dim yellow]↳ Context overflow withheld (stage 1). "
                f"Reducing max_tokens {current_max} → {new_max}.[/dim yellow]"
            )
            return True
        for stage, aggressive, label, color in ((2, False, "normal", "magenta"), (3, True, "aggressive", "magenta")):
            if retries > stage - 1:
                continue
            compacted = await self._apply_layered_compaction_if_needed(
                sys_print_callback,
                force=True,
                model=loop_state["active_model"],
                aggressive=aggressive,
                event_callback=event_callback,
            )
            if compacted:
                loop_state["reactive_compact_retries"] = stage
                loop_state["max_tokens"] = self._get_max_output_tokens()
                await self._record_loop_transition(
                    f"reactive_withhold_stage{stage}",
                    turn=turn_count,
                    event_callback=event_callback,
                    retries=stage,
                    stage=label,
                    max_tokens_restored=loop_state["max_tokens"],
                )
                sys_print_callback(
                    f"[dim {color}]↳ Context overflow withheld (stage {stage}). "
                    f"Retrying after {label} compaction + state restore.[/dim {color}]"
                )
                return True
        return False
