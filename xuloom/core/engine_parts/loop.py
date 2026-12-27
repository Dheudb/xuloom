"""The model/tool turn loop, loop state, budgets, structured output and stop hooks."""
import asyncio
import copy
import inspect
import logging
from contextlib import contextmanager
import os
import re
from typing import Any, List, Optional
from xuloom.core.messages import create_assistant_message, create_tool_result_message, create_user_message, get_msg_uuid, plan_summary
from xuloom.core.model_stream import AbortRequestedError
from xuloom.core.reasoning import configured_profile
from xuloom.core.runtime_policy import policy_for
from xuloom.core.run_result import PersistenceError, RunResult, finish_run_async
from xuloom.core.session_lock import SessionBusyError, SessionConflictError
from xuloom.core.tool_execution import restore_tool_activity
from xuloom.core import tool_feedback, tool_names
from xuloom.observability.metrics import observe_event, measure_run
from xuloom.core.engine_state import EngineState
from xuloom.core.runtime_state import LoopState

NOT_CONFIGURED_MESSAGE = (
    "Model not configured. Python: pass EngineConfig(model=..., model_provider=\"openai\" or \"anthropic\", "
    "api_key=..., api_base_url=...). CLI (xuloom exec/serve/eval): set OPENAI_API_KEY and OPENAI_MODEL "
    "(or ANTHROPIC_API_KEY and ANTHROPIC_MODEL), optionally OPENAI_BASE_URL; interactive xuloom: /model. "
    "Desktop app: Settings -> Model connections.")

# Sentinel returned by loop phases: start the next loop iteration.
_CONTINUE = object()


@contextmanager
def _optional_memory(name):
    """A local extraction failure cannot revoke a persisted result."""
    from xuloom.core.output_limits import ModelBudgetError
    from xuloom.observability.cost import CostLimitError
    try:
        yield
    except (AbortRequestedError, PersistenceError, SessionBusyError, SessionConflictError, CostLimitError, ModelBudgetError):
        raise
    except Exception as exc:
        logging.getLogger(__name__).warning("Skipped %s after final checkpoint (%s)", name, type(exc).__name__)


async def _drain_cancelled(tasks):
    """Wait until cancelled tasks have finished, even if the caller is being cancelled itself."""
    waiter = asyncio.gather(*tasks, return_exceptions=True)
    try:
        await asyncio.shield(waiter)
    except asyncio.CancelledError:
        # Finish cleanup first, then let the caller's cancellation continue.
        await asyncio.wait({waiter})
        raise


class TurnLoopMixin(EngineState):
    """The model/tool turn loop, loop state, budgets, structured output and stop hooks."""

    def set_structured_output_request(self, request: Optional[dict]):
        result = self.structured_output_manager.set_request(request)
        return result

    def clear_structured_output_request(self):
        self.structured_output_manager.clear()

    def _build_structured_output_feedback(self, reason: str) -> str:
        return (
            "<system-reminder>\n"
            "The previous final answer failed the structured output requirement.\n"
            "Retry and return only a valid structured response.\n"
            f"Validation failure:\n{reason}\n"
            "</system-reminder>"
        )

    async def _apply_post_sampling_hooks(
        self,
        *,
        final_answer: str,
        turn: int,
        event_callback=None,
    ):
        result = self.hook_manager.evaluate_post_sampling_hooks({
            "cwd": self.session_cwd,
            "mode": self.get_mode(),
            "agent_id": self.agent_id,
            "agent_role": self.agent_role,
            "final_answer": final_answer,
            "session_token_usage": dict(self.session_token_usage),
        })
        if self.hook_manager.has_callbacks("PostSampling"):
            observed = await self.hook_manager.run_callbacks("PostSampling", self._hook_payload(
                "PostSampling", turn=turn, final_answer=final_answer, session_token_usage=dict(self.session_token_usage)))
            for text in observed.context:
                result.outputs.append({"hook_index": len(result.outputs) + 1, "behavior": "observe",
                                       "severity": "info", "rendered": text})
        if not result.outputs:
            return

        appended_messages = []
        for item in result.outputs:
            severity = item.get("severity", "info")
            rendered = item.get("rendered", "")
            message = {
                "role": "user",
                "content": (
                    "<system-reminder>\n"
                    f"[Hook:PostSamplingHook #{item.get('hook_index')} severity={severity}]\n"
                    f"{rendered}\n"
                    "</system-reminder>"
                ),
            }
            appended_messages.append(message)
            self.post_sampling_history.insert(0, {
                "turn": turn,
                "hook_index": item.get("hook_index"),
                "severity": severity,
                "behavior": item.get("behavior", "observe"),
                "rendered": rendered,
            })

        self.post_sampling_history = self.post_sampling_history[:20]
        self.messages.extend(appended_messages)
        self._sync_message_context()
        await self._record_loop_transition(
            "post_sampling_hook",
            turn=turn,
            event_callback=event_callback,
            count=len(result.outputs),
        )
        await self._emit_stream_event(event_callback, {
            "type": "post_sampling_hook",
            "turn": turn,
            "outputs": result.outputs,
        })


    async def _emit_stream_event(self, event_callback, payload: dict):
        observe_event(self, payload)
        if not callable(event_callback):
            return

        result = event_callback(payload)
        if inspect.isawaitable(result):
            await result


    def _build_loop_state(self) -> LoopState:
        env_max = os.environ.get("XULOOM_MAX_TURNS", "")
        max_turns = None if env_max.strip().lower() == "unlimited" else (int(env_max) if env_max.isdigit() else policy_for(self).max_turns)
        if hasattr(self, "_max_turns_override") and self._max_turns_override:
            max_turns = self._max_turns_override
        output_budget = getattr(self, "_output_budget_override", None) or None
        return {
            "max_turns": max_turns,
            "turn_count": 0,
            "max_tokens": self._get_max_output_tokens(),
            "active_model": self.primary_model,
            "fallback_count": 0,
            "session_output_budget": output_budget,
            "session_input_budget": output_budget,
            "turn_input_tokens": 0,
            "turn_output_tokens": 0,
            "max_tokens_recovery_attempts": 0,
            "max_tokens_escalations": 0,
            "reactive_compact_retries": 0,
            "stop_hook_retries": 0,
            "structured_output_retries": 0,
            "empty_response_streak": 0,
            "continue_reason": "initial_turn",
        }

    async def _record_loop_transition(self, transition_reason: str, *, turn: int, event_callback=None, **details):
        record = {
            "reason": transition_reason,
            "turn": turn,
            **details,
        }
        self.loop_transition_history.insert(0, record)
        self.loop_transition_history = self.loop_transition_history[:20]
        await self._emit_stream_event(event_callback, {
            "type": "loop_transition",
            **record,
        })


    def _build_stop_hook_feedback(self, reason: str) -> str:
        return (
            "<system-reminder>\n"
            "Stop hook blocked the previous answer.\n"
            "Revise the answer and try again.\n"
            f"Blocking reason:\n{reason}\n"
            "</system-reminder>"
        )


    # ------------------------------------------------------------------
    # Turn loop. `_run_loop` orchestrates; each phase lives in its own method
    # and returns either `_CONTINUE` (start the next iteration), a RunResult
    # (finish the run) or ``None`` (fall through to the next phase).
    # ------------------------------------------------------------------

    async def _run_loop(self, user_input: str, sys_print_callback=print, event_callback=None, input_blocks=None, attachments=None, display_text=None, selected_skills=None, resume=False, takeover=False):
        """Run one task inside a ``run`` span; a new top-level task restarts the cost cap."""
        if self.agent_depth == 0 and not resume:
            self.cost_meter.start_task()
        span = self.tracer.start("xuloom.run", "run", **{
            "xuloom.session_id": self.session_id, "xuloom.agent_id": self.agent_id,
            "xuloom.agent_role": self.agent_role, "xuloom.agent_depth": self.agent_depth,
            "xuloom.resume": bool(resume), "gen_ai.request.model": self.primary_model})
        try:
            with self.tracer.activate(span), measure_run(self) as metrics:
                try:
                    result = await self._run_task(
                        user_input, sys_print_callback=sys_print_callback, event_callback=event_callback,
                        input_blocks=input_blocks, attachments=attachments, display_text=display_text,
                        selected_skills=selected_skills, resume=resume, takeover=takeover)
                except PersistenceError as error:
                    # Include inbox/recovery failures and their final publication in run metrics.
                    result = await finish_run_async(self, str(error), "persistence_error")
                metrics.finish(result, takeover)
        except BaseException as error:
            self.tracer.end(span, error=error, **self._run_span_totals())
            raise
        reason = getattr(result, "reason", "")
        if reason not in {"completed", ""}:
            span.status, span.error = "error", reason
        self.tracer.end(span, **{"xuloom.result.reason": reason, **self._run_span_totals()})
        await self._emit_stream_event(event_callback, {"type": "run_metrics", **metrics.snapshot()})
        return result


    async def _run_task(self, user_input: str, sys_print_callback=print, event_callback=None, input_blocks=None, attachments=None, display_text=None, selected_skills=None, resume=False, takeover=False):
        """Run one task: prepare input, then iterate model request -> tools until a final answer.

        Phases: `_begin_run` (gates, skills, user message, recovery), `_drain_inbound_messages`,
        `_build_turn_request`, model sampling, `_run_tool_phase`, `_recover_max_tokens`,
        `_finish_turn` and `_handle_turn_exception`.
        """
        early, user_msg, completion = await self._begin_run(
            user_input, sys_print_callback=sys_print_callback, event_callback=event_callback,
            input_blocks=input_blocks, attachments=attachments, display_text=display_text,
            selected_skills=selected_skills, resume=resume, takeover=takeover)
        if early is not None:
            return early

        loop_state = self._build_loop_state()
        if resume and not takeover:
            from xuloom.core.messages import unfinished_answer
            loop_state["answer_parts"] = unfinished_answer(self.messages)
        counters = {"protocol_failures": 0, "input_failures": 0}

        while loop_state["max_turns"] is None or loop_state["turn_count"] < loop_state["max_turns"]:
            from xuloom.core.steering import consume
            try:
                if await consume(self, event_callback):
                    loop_state.pop("answer_parts", None)
                    loop_state.pop("answer_only", None)
            except PersistenceError as error:
                return await finish_run_async(self, str(error), 'persistence_error')
            mailbox = await self._drain_inbound_messages()
            loop_state["turn_count"] += 1
            turn_count = loop_state["turn_count"]
            assistant_message = None
            streaming_tool_entries: List[Any] = []
            request = None
            loop_state["turn_input_tokens"] = 0
            loop_state["turn_output_tokens"] = 0

            # Recovery may run before a request exists. Bind the actual catalog
            # only after any pending continuation has changed the current mode.
            tools_schema: list = []

            try:
                if self.abort_event.is_set():
                    raise AbortRequestedError("Abort requested before turn start.")
                from xuloom.core.continuation import advance
                if not self.tool_context.get("review_scope"):
                    await advance(self, turn=turn_count, event_callback=event_callback, sys_print_callback=sys_print_callback)
                # Inputs arriving during native continuation must reach the actor
                # before any new reasoning request, using the existing inbox path.
                if self.user_inbox or mailbox and mailbox():
                    continue
                offline = self.vcr_manager.mode == "replay" or (
                    not self.tool_context.get("external_backend") and getattr(self._model_adapter(), "offline_replay", False) is True)
                blocked = None if offline else self.cost_meter.blocked_reason(loop_state.get("active_model"), connection=self.tool_context.get("pricing_connection_id"))
                if blocked:
                    return await self._stop_for_cost(blocked, turn_count, event_callback)
                await self._apply_layered_compaction_if_needed(sys_print_callback, model=loop_state["active_model"], event_callback=event_callback)
                if self.user_inbox: continue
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
                blocked = None if offline else self.cost_meter.blocked_reason(loop_state.get("active_model"), connection=self.tool_context.get("pricing_connection_id"))
                if blocked:  # compaction may have spent the rest of the budget
                    return await self._stop_for_cost(blocked, turn_count, event_callback)
                answer_only = loop_state.get("answer_only", False)
                tools_schema = [] if answer_only else self._get_anthropic_tools_schema()
                request = await self._build_turn_request(
                    loop_state, turn_count, tools_schema, remaining_output_budget, event_callback)

                # Projection may await disk I/O or host callbacks. Rebuild the
                # request with any instructions received before sampling.
                if self.abort_event.is_set():
                    raise AbortRequestedError("Abort requested before sampling.")
                if self.user_inbox or mailbox and mailbox():
                    loop_state["turn_count"] -= 1
                    continue

                model_span = self.tracer.start("xuloom.model", "model", **{
                    "gen_ai.operation.name": "chat", "gen_ai.system": self.model_provider,
                    "gen_ai.request.model": loop_state.get("active_model"),
                    "gen_ai.request.max_tokens": request["max_tokens"], "xuloom.turn": turn_count})
                try:
                    streaming_fallback = False
                    replayed_response = self.vcr_manager.try_replay(request["vcr_payload"])
                    if replayed_response is not None:
                        self.model_request_attempts += 1
                        response = replayed_response
                        streaming_tool_entries = []
                        await self._replay_vcr_response_events(
                            response,
                            turn_count=turn_count,
                            event_callback=event_callback,
                        )
                    else:
                        response, streaming_tool_entries, streaming_fallback = await self._stream_model_response(
                            system_prompt=request["system_prompt"],
                            api_messages=request["api_messages"],
                            tools_schema=tools_schema,
                            turn_count=turn_count,
                            model_name=loop_state["active_model"],
                            max_tokens=request["max_tokens"],
                            thinking_config=request["thinking_config"],
                            sys_print_callback=sys_print_callback,
                            event_callback=event_callback,
                            **({"answer_only": True} if answer_only else {}),
                        )
                        if streaming_fallback:
                            await self._emit_stream_event(event_callback, {
                                "type": "streaming_fallback",
                                "turn": turn_count,
                            })
                        self.vcr_manager.record(
                            request["vcr_payload"],
                            self._serialize_response_for_vcr(response),
                        )
                    replayed = offline or replayed_response is not None
                    self._record_token_usage(
                        response,
                        loop_state,
                        turn_count,
                        system_prompt=request["system_prompt"],
                        api_messages=request["api_messages"],
                        tools_schema=tools_schema,
                        thinking_config=request["thinking_config"],
                        replayed=replayed,
                    )
                    if replayed_response is None and self.response_recorder is not None:
                        try:
                            self.response_recorder.append(turn=turn_count, model=loop_state.get("active_model") or "",
                                                          response=self._serialize_response_for_vcr(response),
                                                          session_id=self.session_id)
                        except OSError as error:
                            raise PersistenceError("Could not save the response recording. Check the recording path.") from error
                except BaseException as error:
                    self.tracer.end(model_span, error=error)
                    raise
                self.tracer.end(model_span, **self._model_span_attributes(response, loop_state, replayed))
                counters["protocol_failures"] = 0
                counters["truncated_batches"] = 0
                # Successful model response ends this overflow incident. Later
                # context growth must have its own bounded recovery stages.
                loop_state["reactive_compact_retries"] = 0
                await self._emit_stream_event(event_callback, {
                    "type": "token_usage",
                    "replayed": replayed,
                    "turn": turn_count,
                    "input_tokens": loop_state["turn_input_tokens"],
                    "output_tokens": loop_state["turn_output_tokens"],
                    "session_input_tokens": self.session_token_usage.get("input_tokens", 0),
                    "session_output_tokens": self.session_token_usage.get("output_tokens", 0),
                    "cost_usd": loop_state.get("turn_cost_usd"),
                    "cost_amount": loop_state.get("turn_cost_amount"),
                    "cost_currency": loop_state.get("turn_cost_currency"),
                    "task_costs": dict(self.cost_meter.task_amounts),
                    "session_costs": dict(self.session_cost.get("amounts", {"USD": self.session_cost.get("usd", 0.0)})),
                    "usage_source": (self.token_usage_history[0].get("source") if self.token_usage_history else None),
                    "session_cost_usd": round(float(self.session_cost.get("usd", 0.0) or 0.0), 6),
                    "task_cost_usd": round(self.cost_meter.task_usd, 6),
                })
                await self._emit_stream_event(event_callback, {
                    "type": "thinking_config",
                    "turn": turn_count,
                    "config": request["thinking_config"],
                    "mode": self.get_mode(),
                })

                content_as_dicts = [self._block_to_dict(b) for b in response.content]
                content_as_dicts = [tool_names.normalize_call(self, b) if b.get("type") == "tool_use" else b
                                    for b in content_as_dicts if b is not None]
                assistant_message = create_assistant_message(
                    content_as_dicts,
                    model=loop_state.get("active_model", ""),
                    stop_reason=getattr(response, "stop_reason", ""),
                )
                if getattr(response, "_empty_response_retryable", True) is False or response.stop_reason in {"refusal", "content_filter"}:
                    assistant_message["_empty_response_retryable"] = False
                if getattr(response, "responses_output", None):
                    assistant_message["_responses_output"] = response.responses_output
                if getattr(response, "_openai_reasoning", None) is not None:
                    assistant_message["_openai_reasoning"] = copy.deepcopy(response._openai_reasoning)
                self.messages.append(assistant_message)
                self._sync_message_context()
                await self._confirm_checkpoint()
                if self.user_inbox and response.stop_reason != "tool_use": continue
                if response.stop_reason != "max_tokens":
                    loop_state.pop("answer_only", None)

                if response.stop_reason == "tool_use":
                    # A preamble before a tool is activity, not part of the eventual answer.
                    loop_state.pop("answer_parts", None)
                    outcome = await self._run_tool_phase(
                        response, content_as_dicts, assistant_message, streaming_tool_entries,
                        loop_state, counters, turn_count, sys_print_callback, event_callback)
                    if isinstance(outcome, RunResult):
                        return outcome
                    content_as_dicts, assistant_message = outcome

                if response.stop_reason == "max_tokens":
                    fragment = "\n".join(b.get("text", "") for b in content_as_dicts if b.get("type") == "text")
                    if fragment:
                        loop_state.setdefault("answer_parts", []).append(fragment)
                    outcome = await self._recover_max_tokens(
                        streaming_tool_entries, loop_state, turn_count, sys_print_callback, event_callback)
                elif response.stop_reason != "tool_use":
                    outcome = await self._finish_turn(
                        content_as_dicts, assistant_message, streaming_tool_entries, completion,
                        loop_state, turn_count, sys_print_callback, event_callback)
                else:
                    outcome = None
                if outcome is _CONTINUE:
                    continue
                if outcome is not None:
                    return outcome

            except asyncio.CancelledError:
                await self._cancel_streaming_tool_tasks(streaming_tool_entries)
                raise
            except Exception as e:
                if streaming_tool_entries:
                    await self._cancel_streaming_tool_tasks(streaming_tool_entries)
                outcome = await self._handle_turn_exception(
                    e, assistant_message, request, tools_schema, loop_state, counters,
                    turn_count, sys_print_callback, event_callback)
                if outcome is _CONTINUE:
                    continue
                return outcome

        return await finish_run_async(self, ("[bold red]System Halt:[/bold red] "
            f"Max internal reasoning turns ({loop_state['max_turns']}) reached without returning an answer."), 'turn_limit')

    async def _begin_run(self, user_input, *, sys_print_callback, event_callback, input_blocks, attachments,
                         display_text, selected_skills, resume, takeover=False):
        """Gate the run, expand selected skills, append (or resume) the user task.

        Returns ``(early_result, user_message, workflow_completion)``; a non-None
        ``early_result`` ends the run before any model request.
        """
        if self.tool_context.get("delegation", {}).get("authority_required") and self.permission_manager.delegated_authorizer is None:
            return RunResult("This is an owned delegated execution. Resume it through its original controller, or fork an independent conversation.",
                "delegation_unavailable", session_id=self.session_id, agent_id=self.agent_id), None, None
        try:
            self.require_writer()
        except (SessionBusyError, SessionConflictError) as error:
            return RunResult(str(error), "session_busy" if isinstance(error, SessionBusyError) else "session_conflict", session_id=self.session_id, agent_id=self.agent_id), None, None
        if resume and (user_input or input_blocks or attachments or selected_skills):
            raise ValueError("Resume cannot replace the original prompt, attachments or skills")
        from xuloom.core.model_inputs import validate_media, validate_transport, UnsupportedInput
        try:
            input_history = self.messages + ([{"content": input_blocks}] if input_blocks else [])
            validate_transport(input_history, self.model_provider)
            validate_media(input_history,
                self._input_contract(self.primary_model))
        except UnsupportedInput as error:
            return await finish_run_async(self, str(error), 'unsupported_input'), None, None
        if self.agent_depth == 0 and not resume:
            from xuloom.agents.collaboration import new_run, policy
            profile = policy(self.collaboration_mode, self.tool_context["skill_registry"].settings(), edition=self.config.edition)
            self.tool_context["collaboration"] = profile
            self.tool_context["collaboration_run"] = new_run(profile)
        self.abort_event.clear()
        completion = self.tool_context["workflow_completion"]
        if not resume:
            completion.reset()
        user_input, input_blocks, display_text = await self._apply_selected_skills(
            user_input, input_blocks, display_text, selected_skills, completion, event_callback)

        if not self.is_configured:
            return await finish_run_async(self, NOT_CONFIGURED_MESSAGE, 'not_configured'), None, None

        if resume:
            from xuloom.core.messages import original_user_message
            user_msg = original_user_message(self.messages)
            if user_msg is None:
                raise ValueError("There is no original user task to resume")
            # Use the existing recovery receipts, never replay uncertain tools.
            restore_tool_activity(self, {"tool_activity": {"in_progress": self.in_progress_tools,
                "recent": self.recent_tool_activity}})
            instruction = (
                "[Task redirected by user] The following user input takes priority. Stop the former task unless "
                "the user explicitly asks to continue it. " if takeover else
                "[Task resumed by user]\nContinue the original interrupted task only as revised by later user instructions. "
                "A prior takeover replaces it. Never revive cancelled work. Use the applicable instructions, "
                "attachments, partial response and saved tool results. Continue the unfinished response without "
                "repeating its existing text or adding a restart announcement. ")
            self.messages.append(create_user_message(
                instruction + "Do not repeat completed operations. "
                "Interrupted tools may have uncertain effects: inspect saved results/current state before any new action. "
                "Cancelled questions or approvals are not answers or authorization; ask again if still needed.",
                is_meta=True, is_continuation=True, origin="resume_control"))
        else:
            prompt_hook = await self._dispatch_hook("UserPromptSubmit", self._hook_payload(
                "UserPromptSubmit", prompt=user_input if display_text is None else display_text,
                attachments=len(attachments or []), selected_skills=list(selected_skills or [])), queue_context=False)
            if prompt_hook.decision == "block":
                return await finish_run_async(self, "已被 UserPromptSubmit Hook 拦截：" + (prompt_hook.reason or "未说明原因"),
                                  'hook_blocked'), None, None
            user_msg = create_user_message(input_blocks if input_blocks is not None else user_input, origin="human")
            if attachments:
                user_msg["_attachments"] = attachments
            if display_text is not None:
                user_msg["_display_text"] = display_text
            if self.tool_context.get("review_scope"):
                user_msg["_review_scope"] = copy.deepcopy(self.tool_context["review_scope"])
            self.messages.append(user_msg)
            self._append_hook_messages("UserPromptSubmit", prompt_hook.context)
        if not self.tool_context.get("review_scope") and "xuloom://chat/" in str(user_msg.get("_display_text", user_msg.get("content", ""))):
            self.activate_tools(["chat_read_tool"])
        if self.active_turn_trace is not None:
            self.active_turn_trace["userMessageId"] = get_msg_uuid(user_msg)
        tool_feedback.begin(self, user_msg, resume=resume and not takeover)
        self._sync_message_context()

        if not hasattr(self, "session_started"):
            self.session_started = False
        if not self.session_started:
            session_start = await self._dispatch_hook("SessionStart", self._hook_payload("SessionStart"), queue_context=False)
            self._append_hook_messages("SessionStart", session_start.context)
            self.session_started = True
        # Recovery and the first model request both depend on this exact input.
        await self._confirm_checkpoint()

        if resume and not takeover and not self.tool_context.get("review_scope"):
            from xuloom.agents.ultra_decision import recover
            try:
                await recover(self, user_msg, event_callback=event_callback, sys_print_callback=sys_print_callback)
            except (ValueError, PersistenceError) as error:
                return await finish_run_async(self, str(error), 'delegation_recovery_error'), None, None
            except AbortRequestedError:
                return await finish_run_async(self, "Ultra recovery cancelled; existing receipts were retained.", 'cancelled'), None, None
        return None, user_msg, completion

    async def _apply_selected_skills(self, user_input, input_blocks, display_text, selected_skills, completion, event_callback):
        """Expand `$skill` mentions and explicit selections into the user turn."""
        registry = self.tool_context["skill_registry"]
        names = list(dict.fromkeys(selected_skills or []))
        # CLI mentions and desktop selections use the same loader and stored input.
        # A Markdown quote is selected/source material, not an invocation.
        mention_input = "\n".join(line for line in user_input.splitlines() if not line.lstrip().startswith(">"))
        for mention in re.finditer(r"(?:^|\s)\$([a-z][a-z0-9]*(?:-[a-z0-9]+)*)(?=\s|$)", mention_input):
            name = mention.group(1)
            if name not in names:
                names.append(name)
        selections, seen = [], set()
        for name in names:
            skill = registry.resolve(name)
            if skill["id"] not in seen:
                selections.append((skill, registry.read(skill["name"])))
                seen.add(skill["id"])
        if selections:
            display_text = user_input if display_text is None else display_text
            instructions = "\n\n<selected-skills>\n" + "\n\n".join(body for _, body in selections) + "\n</selected-skills>"
            if input_blocks is None:
                user_input += instructions
            else:
                input_blocks = copy.deepcopy(input_blocks) + [{"type": "text", "text": instructions}]
            for skill, _ in selections:
                completion.activate(skill)
                loaded = self.tool_context.setdefault("loaded_skills", [])
                if skill["name"] not in loaded:
                    loaded.append(skill["name"])
                await self._emit_stream_event(event_callback, {"type": "skill_loaded", "name": skill["name"]})
        return user_input, input_blocks, display_text

    async def _drain_inbound_messages(self):
        """Move parent, team and background-worker messages into the transcript.

        Returns the delegated mailbox callable (or None) so callers can re-check it.
        """
        mailbox = self.tool_context.get("delegated_mailbox")
        if mailbox:
            incoming = mailbox()
            if incoming:
                seen = {message.get("_delegated_message_id") for message in self.messages}
                for message in incoming:
                    if message["id"] not in seen:
                        item = create_user_message("Parent message: " + message["text"], origin="subagent")
                        item["_delegated_message_id"] = message["id"]
                        self.messages.append(item)
                        seen.add(message["id"])
                self._sync_message_context()
                await self._confirm_checkpoint()
                self.tool_context["ack_delegated_mailbox"]({m["id"] for m in incoming})
            if not self.user_inbox and not mailbox():
                self.user_input_event.clear()
        before_reports = len(self.messages)
        if self.team_manager.is_active:
            while True:
                team_message = await self.team_manager.receive_message(self.agent_id)
                if team_message is None:
                    break
                self.messages.append(create_user_message("Team message from {}: {}".format(team_message.from_name, team_message.text), origin="team"))
        for report in self.tool_context["subagent_tasks"].completed():
            self.messages.append(create_user_message("Background subagent completed: " + str(report), origin="subagent"))
        if len(self.messages) != before_reports:
            self._sync_message_context()
            await self._confirm_checkpoint()
        return mailbox

    async def _build_turn_request(self, loop_state, turn_count, tools_schema, remaining_output_budget, event_callback):
        """Assemble system prompt, API messages and thinking config for one model request."""
        self._flush_hook_context()
        self._inject_turn_attachments(turn_count)
        self.tool_context["request_model"] = loop_state["active_model"]
        # Archive oversized results before request assembly.
        from xuloom.agents import ultra_decision
        boundary_messages = ultra_decision.request_messages(self, self._get_messages_after_compact_boundary())
        boundary_messages = tool_feedback.project(self, boundary_messages)
        if not self.native_context:
            boundary_messages = await self.content_replacement_manager.project_history_async(
                boundary_messages, budget=self._tool_result_budget_chars, context=self.tool_context, enforce_budget=True)
        else:
            boundary_messages = copy.deepcopy(boundary_messages)
            self._apply_tool_result_budget(boundary_messages)
        if self.tool_context.get("side_chat"):
            from xuloom.core.side_context import with_reference
            boundary_messages = with_reference(self, boundary_messages)
        api_messages = self._clean_roles_for_api(boundary_messages)
        if self.model_provider == "anthropic" and self._is_native_anthropic():
            api_messages = self._apply_message_cache_control(api_messages)
        loaded_memory_files = self.refresh_memory_files()
        effective_thinking_config = self._resolve_thinking_config()
        view = tool_names.current(self)
        system_prompt = self.context_builder.generate_system_prompt(
            session_summary=plan_summary(self),
            todo_summary=self.todo_manager.render_prompt_summary(),
            memory_summary=self.get_memory_summary(),
            structured_output_summary=self.structured_output_manager.render_prompt_summary(),
            tool_prompt_summary=self._build_tool_prompt_summary(),
            collaboration_summary=view.prose(self._collaboration_instructions()),
            mcp_instructions=self._build_mcp_instructions(),
        )
        system_prompt += view.prose(self._get_coordinator_system_prompt_addon())
        await self._emit_stream_event(event_callback, {
            "type": "memory_files",
            "turn": turn_count,
            "count": len(loaded_memory_files),
            "files": [
                {
                    "scope": item.get("scope"),
                    "path": item.get("path"),
                    "truncated": item.get("truncated", False),
                }
                for item in loaded_memory_files
            ],
        })
        max_tokens = loop_state["max_tokens"] if remaining_output_budget is None else min(loop_state["max_tokens"], remaining_output_budget)
        vcr_payload = self.vcr_manager.build_request_payload(
            provider=self.model_provider,
            model=loop_state["active_model"],
            system=system_prompt,
            messages=api_messages,
            tools=tools_schema,
            max_tokens=max_tokens,
            thinking=effective_thinking_config,
            reasoning={"profile": self.reasoning_profile if loop_state["active_model"] == self.primary_model else configured_profile(self.model_provider, loop_state["active_model"], self.api_base_url),
                "effort": self.reasoning_effort if loop_state["active_model"] == self.primary_model else None},
        )
        return {"system_prompt": system_prompt, "api_messages": api_messages, "max_tokens": max_tokens,
                "thinking_config": effective_thinking_config, "vcr_payload": vcr_payload}

    async def _run_tool_phase(self, response, content_as_dicts, assistant_message, streaming_tool_entries,
                              loop_state, counters, turn_count, sys_print_callback, event_callback):
        """Execute requested tools and append their results.

        Returns a RunResult to stop, or ``(content_as_dicts, assistant_message)``
        (possibly replaced by an Ultra direct answer that ends the turn).
        """
        from xuloom.agents import ultra_decision
        loop_state["empty_response_streak"] = 0
        loop_state["workflow_guard_stalls"] = 0
        if streaming_tool_entries:
            if self.abort_event.is_set():
                raise AbortRequestedError("Abort requested while awaiting tool results.")
            tool_results = await asyncio.gather(*(item["task"] for item in streaming_tool_entries))
        else:
            tool_calls = [b for b in content_as_dicts if isinstance(b, dict) and b.get("type") == "tool_use"]
            tool_results = []
            results = await self._execute_tool_batches(
                tool_calls,
                sys_print_callback,
                turn=turn_count,
                event_callback=event_callback,
            )
            tool_results.extend(results)

        feedback_before = copy.deepcopy(self.tool_context.get("tool_feedback"))
        collaboration_before = copy.deepcopy(self.tool_context.get("collaboration_run"))
        tool_result_msg = create_tool_result_message(
            tool_results,
            source_assistant_uuid=get_msg_uuid(assistant_message),
        )
        self.messages.append(tool_result_msg)
        projected_messages = len(self.messages)
        await tool_feedback.observe(self, content_as_dicts, tool_result_msg, turn_count, event_callback)
        ultra_decision.receipts_saved(self, tool_results)
        self._flush_hook_context()
        self._sync_message_context()
        if not any(item.get("_input_error") for item in tool_results):
            from xuloom.agents.progress import observe
            stalled = await observe(self, tool_results, loop_state, turn=turn_count, event_callback=event_callback)
            if stalled is not None:
                return stalled
        if any(item.get("_input_error") for item in tool_results):
            counters["input_failures"] += 1
            input_failures = counters["input_failures"]
            message = "工具参数校验失败，正在请求模型修正。已完成的操作保留。"
            await self._record_loop_transition("tool_input_repair",
                turn=turn_count, event_callback=event_callback, attempt=input_failures, retrying=True)
            await self._emit_stream_event(event_callback, {"type": "tool_protocol_error", "message": message,
                "retrying": True, "attempt": input_failures,
                "detail": "Invalid tool input; see the rejected call's tool result."})
            sys_print_callback(message)
        else:
            counters["input_failures"] = 0

        assessment = self.tool_context.get('collaboration_run', {}).get('assessment', {})
        if assessment.get('kind') == 'direct' and any(b.get('name')=='ultra_answer' for b in content_as_dicts) and not any(item.get('is_error') for item in tool_results):
            # The simple answer was produced in the assessment request;
            # reuse the normal finalization/StopHook path without another model call.
            content_as_dicts = [{'type':'text','text':assessment['answer']}]
            response.stop_reason = 'end_turn'
            assistant_message = create_assistant_message(content_as_dicts, model=loop_state['active_model'], stop_reason='end_turn')
            if getattr(response, '_openai_reasoning', None) is not None:
                assistant_message['_openai_reasoning'] = copy.deepcopy(response._openai_reasoning)
            self.messages.append(assistant_message)
            self._sync_message_context()
            await self._emit_stream_event(event_callback, {'type':'message_start','turn':turn_count})
            await self._emit_stream_event(event_callback, {'type':'text_delta','turn':turn_count,'text':assessment['answer']})
            await self._emit_stream_event(event_callback, {'type':'message_stop','turn':turn_count,'stop_reason':'end_turn'})

        # Diagnostics exist only after a language-server tool was explicitly used.
        if hasattr(self, 'lsp_manager'):
            diags_msg = self.lsp_manager.consume_diagnostics()
            if diags_msg:
                self.messages.append(create_user_message(
                    f"[System Observation]\n{diags_msg}",
                    is_meta=True,
                    origin="lsp_diagnostics",
                ))
                self._sync_message_context()
                sys_print_callback("[bold red]⚠ Active Compiler Diagnostics intercepted and fed to agent loop![/bold red]")

        # The receipt barrier already persists enough state to rebuild a plain
        # tool-result projection. Any additional durable state retains this barrier.
        from xuloom.core import tool_publication
        mailbox = self.tool_context.get("delegated_mailbox")
        projection_only = (
            len(self.messages) == projected_messages
            and feedback_before == self.tool_context.get("tool_feedback")
            and collaboration_before == self.tool_context.get("collaboration_run")
            and not self.hook_manager.has_callbacks("AfterToolUse")
            and not self.hook_manager.has_configured("AfterToolUse")
            and not self.user_inbox
            and not self.abort_event.is_set()
            and not (mailbox and mailbox())
            and tool_publication.results_settled(self, tool_results)
        )
        if not projection_only:
            await self._confirm_checkpoint()
        loop_state["continue_reason"] = "next_turn"
        await self._record_loop_transition(
            "next_turn",
            turn=turn_count,
            event_callback=event_callback,
            stop_reason="tool_use",
        )
        return content_as_dicts, assistant_message


    async def _finish_turn(self, content_as_dicts, assistant_message, streaming_tool_entries, completion,
                           loop_state, turn_count, sys_print_callback, event_callback):
        """Apply completion guards (workers, workflow, plan mode, structured output, StopHook) and finish."""
        if streaming_tool_entries:
            await self._cancel_streaming_tool_tasks(streaming_tool_entries)
        # Normal completion without Tool calls => Return final answer
        texts = [b.get("text", "") for b in content_as_dicts if isinstance(b, dict) and b.get("type") == "text"]
        final_answer = "\n".join(texts)
        # Preserve the individual wire messages for accounting and replay. Only
        # join the completed answer, before schema checks, hooks and publication.
        if final_answer.strip() and loop_state.get("answer_parts"):
            final_answer = "".join(loop_state.pop("answer_parts")) + final_answer
        from xuloom.context.tool_history import validate_completion
        try:
            validate_completion(final_answer, self.messages)
        except ValueError:
            assistant_message["_stop_reason"] = "protocol_error"
            raise
        if await self._collect_subagents_before_final(turn=turn_count, event_callback=event_callback):
            assistant_message["_stop_reason"] = "awaiting_subagents"
            await self._confirm_checkpoint()
            return _CONTINUE

        if not final_answer.strip():
            return await self._recover_empty_response(assistant_message, loop_state, turn_count, event_callback)
        loop_state["empty_response_streak"] = 0

        completion.refresh(self.tool_context["command_sessions"], self.agent_id)
        if completion.pending:
            return await self._guard_workflow_completion(completion, assistant_message, loop_state, turn_count, event_callback)

        # Plan mode guard: model ended with text-only output while plan mode
        # is active. It should have called exit_plan_mode or ask_user_question_tool.
        if (
            self.get_mode() == "plan"
            and not self.tool_context.get("review_scope")
            and not self.tool_context.get("delegation")
        ):
            from xuloom.core.messages import plan_action_availability, plan_actions
            can_clarify, can_request_approval = plan_action_availability(self)
            if not can_clarify and not can_request_approval:
                message = "计划草稿已保留。当前没有可用的澄清或审批工具，无法提交计划审批；请查看计划文件后继续。"
                await self._record_loop_transition("plan_mode_actions_unavailable", turn=turn_count, event_callback=event_callback)
                return await finish_run_async(self, message, "plan_incomplete")
            if loop_state.get("plan_mode_guard_retries", 0) >= 2:
                message = "计划尚未完成，已停止自动重试。请查看已有内容后继续规划。"
                await self._record_loop_transition("plan_mode_guard_exhausted", turn=turn_count, event_callback=event_callback)
                await self._emit_stream_event(event_callback, {"type": "model_retry", "retrying": False,
                    "message": message, "attempt": 2, "limit": 2})
                return await finish_run_async(self, message, "plan_incomplete")
            loop_state["plan_mode_guard_retries"] = loop_state.get("plan_mode_guard_retries", 0) + 1
            pfp = self.plan_manager.plan_file_path
            guard_msg = (
                "<system-reminder>\n"
                "You are in PLAN MODE. You must NOT answer the user's question directly.\n\n"
                f"{plan_actions(self)}\n\n"
                "Do NOT output a plain-text answer. Instead:\n"
                f"  - Inspect relevant materials with read-only tools\n"
                f"  - Write your plan to the plan file at {pfp}\n"
                "</system-reminder>"
            )
            self.messages.append(create_user_message(
                guard_msg, is_meta=True, origin="plan_mode_guard",
            ))
            self._sync_message_context()
            await self._confirm_checkpoint()
            await self._record_loop_transition(
                "plan_mode_guard",
                turn=turn_count,
                event_callback=event_callback,
                retries=loop_state["plan_mode_guard_retries"],
            )
            sys_print_callback(
                "[dim yellow]↳ Plan mode guard: model ended without calling exit_plan_mode; injecting reminder.[/dim yellow]"
            )
            return _CONTINUE

        structured_ok, structured_reason = self.structured_output_manager.validate(final_answer)
        if not structured_ok:
            if loop_state["structured_output_retries"] >= 2:
                message = "输出格式连续修正失败，已停止重试。已有操作和回复保留，可调整要求后继续。"
                await self._record_loop_transition("structured_output_exhausted", turn=turn_count,
                    event_callback=event_callback, retries=loop_state["structured_output_retries"], detail=structured_reason)
                await self._emit_stream_event(event_callback, {"type": "model_retry", "retrying": False,
                    "message": message, "attempt": 2, "limit": 2, "detail": structured_reason})
                return await finish_run_async(self, message, "structured_output_error")
            loop_state["structured_output_retries"] += 1
            self.messages.append(create_user_message(
                self._build_structured_output_feedback(structured_reason),
                is_meta=True,
                origin="structured_output_retry",
            ))
            self._sync_message_context()
            await self._confirm_checkpoint()
            await self._record_loop_transition(
                "structured_output_retry",
                turn=turn_count,
                event_callback=event_callback,
                retries=loop_state["structured_output_retries"],
                detail=structured_reason,
            )
            sys_print_callback(
                "[dim yellow]↳ Structured output validation failed; retrying with feedback.[/dim yellow]"
            )
            await self._emit_stream_event(event_callback, {"type": "model_retry",
                "message": "输出格式校验未通过，正在请求模型修正。", "attempt": loop_state["structured_output_retries"], "limit": 2})
            return _CONTINUE
        hook_payload = {
            "cwd": self.session_cwd,
            "mode": self.get_mode(),
            "agent_id": self.agent_id,
            "agent_role": self.agent_role,
            "final_answer": final_answer,
            "turn_input_tokens": loop_state["turn_input_tokens"],
            "turn_output_tokens": loop_state["turn_output_tokens"],
            "session_token_usage": dict(self.session_token_usage),
        }
        stop_hook_decision = await self.hook_manager.evaluate_stop_hooks_async(dict(hook_payload))
        if stop_hook_decision.behavior == "allow" and self.hook_manager.has_callbacks("Stop"):
            from xuloom.core.hooks import StopHookDecision
            stop_callbacks = await self.hook_manager.run_callbacks("Stop", self._hook_payload("Stop", **hook_payload))
            self._queue_hook_context("Stop", stop_callbacks)
            if stop_callbacks.decision in {"block", "retry"}:
                stop_hook_decision = StopHookDecision(stop_callbacks.decision, stop_callbacks.reason)
        from xuloom.context.delivery import review_delivery
        stop_hook_decision = await review_delivery(self, stop_hook_decision, loop_state, turn_count, event_callback)
        if stop_hook_decision.behavior in {"block", "retry"}:
            if loop_state["stop_hook_retries"] >= 2:
                message = "结束检查仍未通过，已停止自动重试。已有结果保留，请检查 Hook 反馈后继续。"
                await self._record_loop_transition("stop_hook_exhausted", turn=turn_count,
                    event_callback=event_callback, detail=stop_hook_decision.reason)
                await self._emit_stream_event(event_callback, {"type": "model_retry", "retrying": False,
                    "message": message, "attempt": 2, "limit": 2, "detail": stop_hook_decision.reason})
                return await finish_run_async(self, message, "stop_hook_blocked")
            loop_state["stop_hook_retries"] += 1
            self.messages.append(create_user_message(
                self._build_stop_hook_feedback(
                    stop_hook_decision.reason or "Blocked by stop hook."
                ),
                is_meta=True,
                origin="stop_hook",
            ))
            self._sync_message_context()
            await self._confirm_checkpoint()
            await self._record_loop_transition(
                "stop_hook_blocking",
                turn=turn_count,
                event_callback=event_callback,
                retries=loop_state["stop_hook_retries"],
                behavior=stop_hook_decision.behavior,
            )
            sys_print_callback(
                "[dim yellow]↳ StopHook blocked the current answer; retrying with feedback.[/dim yellow]"
            )
            return _CONTINUE
        turn_end = await self._dispatch_hook("TurnEnd", self._hook_payload("TurnEnd", **hook_payload), queue_context=False)
        self._append_hook_messages("TurnEnd", turn_end.context)
        await self._apply_post_sampling_hooks(
            final_answer=final_answer,
            turn=turn_count,
            event_callback=event_callback,
        )
        if self.abort_event.is_set():
            raise AbortRequestedError("Abort requested before turn finalization.")
        mailbox = self.tool_context.get("delegated_mailbox")
        pending = mailbox() if mailbox else []
        # A pending delivery must not be acknowledged before the reply is durable.
        if pending or self.user_inbox:
            await self._confirm_checkpoint()
        def needs_turn(messages):
            # A validated final result satisfies a synthesis request, including
            # one that arrived while the final checkpoint was being written.
            settled = {m["id"] for m in messages if m.get("kind") == "settle"}
            if settled:
                self.tool_context["ack_delegated_mailbox"](settled)
            return self.user_inbox or any(m.get("kind") != "settle" for m in messages)

        if needs_turn(pending):
            # A message accepted while the model was streaming is
            # still part of this assignment, not a completed reply.
            return _CONTINUE
        if self.abort_event.is_set():
            raise AbortRequestedError("Abort requested before completion checkpoint.")
        # Count eligible turns in the checkpoint, but never launch auxiliary
        # model calls on behalf of an unconfirmed or superseded reply.
        remember = not any(self.tool_context.get(key) for key in ("delegation", "review_scope", "side_chat"))
        if remember:
            self.memory_extractor.record_turn()
        result = await finish_run_async(self, final_answer, "completed")
        if result.ok and needs_turn(mailbox() if mailbox else []):
            return _CONTINUE
        if self.abort_event.is_set():
            raise AbortRequestedError("Abort requested during completion checkpoint.")
        if result.ok and remember:
            with _optional_memory("session summary"):
                estimated_tokens = self.compactor.estimate_tokens(self.messages)
                await self.session_memory_manager.maybe_extract(self.messages, estimated_tokens)
            if self.abort_event.is_set():
                raise AbortRequestedError("Abort requested during final memory extraction.")
            with _optional_memory("memory extraction"):
                await self.memory_extractor.maybe_extract(self.messages)
            if self.abort_event.is_set():
                raise AbortRequestedError("Abort requested after memory extraction.")
        return result

    async def _guard_workflow_completion(self, completion, assistant_message, loop_state, turn_count, event_callback):
        """Ask the model to continue an unfinished skill workflow, or halt after repeated early stops."""
        if self.abort_event.is_set():
            raise AbortRequestedError("Abort requested before workflow completion check.")
        stalls = loop_state.get("workflow_guard_stalls", 0) + 1
        retries = loop_state.get("workflow_guard_retries", 0)
        retrying = stalls <= 2 and retries < 6
        loop_state["workflow_guard_stalls"] = stalls
        assistant_message["_stop_reason"] = "workflow_incomplete"
        message = (f"技能流程尚未完成，正在请求模型继续执行（{stalls}/2）。" if retrying else
                   "技能流程尚未完成，模型多次提前结束，任务已中断。已有结果保留，可继续当前会话。")
        await self._emit_stream_event(event_callback, {"type": "workflow_incomplete", "message": message,
            "retrying": retrying, "attempt": stalls, "limit": 2})
        await self._record_loop_transition("workflow_completion_guard" if retrying else "workflow_completion_exhausted",
            turn=turn_count, event_callback=event_callback, retrying=retrying, attempt=stalls)
        if retrying:
            loop_state["workflow_guard_retries"] = retries + 1
            self.messages.append(create_user_message(completion.feedback(), is_meta=True, origin="workflow_completion"))
        else:
            halted = create_assistant_message(message, model=loop_state["active_model"], stop_reason="workflow_incomplete")
            halted["_is_meta"] = True
            self.messages.append(halted)
        self._sync_message_context()
        if retrying:
            await self._confirm_checkpoint()
            return _CONTINUE
        return await finish_run_async(self, ("[bold red]System Halt:[/bold red] " + message), 'workflow_incomplete')
