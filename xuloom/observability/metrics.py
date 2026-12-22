"""Per-engine, per-run numeric counters. Export no event bodies, ids or tool arguments."""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from math import isfinite
from threading import get_ident
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps

_PROTOCOL = ("attempts", "raw_errors", "alias_hits", "pre_execution_rejections",
             "repeated_errors", "repairs", "restored_repairs", "protocol_errors",
             "unknown_tool_calls", "compatibility_repairs", "parser_rejections", "invalid_json", "argument_errors")
_COMMANDS = ("command_starts", "command_completions", "command_cancelled", "command_failures",
             "command_duration_ms", "command_timeouts", "command_repeated_failures")
_USAGE = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
_COUNTERS = (*_PROTOCOL, *_COMMANDS, *_USAGE, "model_requests", "model_errors", "replayed_responses",
             "auxiliary_requests", "tool_calls", "tool_errors", "repeated_operations", "stalls",
             "compactions", "compaction_errors", "compaction_ms", "delegation_submissions",
             "delivery_checks", "delivery_retries", "delivery_blocks", "tool_executions", "cached_receipts",
             "tool_execution_failures", "tool_cancellations", "tool_interruptions", "tool_uncertain",
             "artifact_delivery_failures", "filtered_deliveries", "permission_denials", "sandbox_denials",
             "schema_errors", "hook_denials", "scope_changes", "dependency_errors", "tool_timeouts",
             "repeated_tool_calls", "tool_handler_starts",
             "framework_errors", "persistence_calls", "persistence_failures", "persistence_cancellations", "receipt_failures",
             "agent_completed", "agent_cancelled", "agent_failed", "agent_interrupted", "agent_uncertain",
             "human_interventions", "task_completed", "task_cancelled", "task_failed", "task_waiting",
             "task_blocked", "task_persisted", "unpriced_requests")
_TIMERS = ("model_ms", "tool_ms", "queue_ms", "elapsed_ms", "persistence_ms")
_TOOL_CODES = {
    "invalid_json_arguments": "invalid_json", "invalid_json": "invalid_json",
    "invalid_arguments": "argument_errors", "invalid_tool_input": "argument_errors",
    "schema_validation": "schema_errors", "schema_validation_failure": "schema_errors",
    "validation_error": "schema_errors", "permission_denied": "permission_denials",
    "sandbox_denied": "sandbox_denials", "dependency_unavailable": "dependency_errors",
    "timeout": "tool_timeouts", "timed_out": "tool_timeouts", "framework_error": "framework_errors",
    "persistence_failure": "receipt_failures", "hook_denied": "hook_denials", "tool_scope_changed": "scope_changes",
}


def _count(value) -> int:
    return value if type(value) is int and value >= 0 else 0


class RunMetrics:
    def __init__(self) -> None:
        self.closed = False
        self.costs = {"cost_usd": 0.0, "cost_cny": 0.0}
        self._fingerprints: dict[str, None] = {}
        self._scheduled: dict[tuple[int, str], float] = {}
        self.counts = dict.fromkeys(_COUNTERS, 0)
        self.timers = dict.fromkeys(_TIMERS, 0.0)

    def finish(self, result, takeover=False) -> None:
        status = getattr(result, "status", "")
        category = {"completed": "completed", "cancelled": "cancelled", "waiting_approval": "waiting",
                    "waiting_input": "waiting", "busy": "waiting", "blocked": "blocked",
                    "budget_exhausted": "blocked"}.get(status, "failed")
        self.counts["task_" + category] = 1
        self.counts["task_persisted"] = int(bool(getattr(result, "persisted", False)))
        self.counts["human_interventions"] += int(bool(takeover))

    def receipt(self, receipt: dict, started: bool) -> None:
        counts = self.counts
        if receipt.get("_cached"):
            counts["cached_receipts"] += 1
            return
        status = receipt.get("execution_status")
        delivery = receipt.get("delivery_status")
        code = receipt.get("error_code") or receipt.get("_input_error_code")
        # Execution flags on a resumed uncertain record describe the earlier run.
        executed = started and receipt.get("execution_started", True) is True and not receipt.get("_not_executed")
        counts["tool_executions"] += int(executed)
        counts["tool_execution_failures"] += int(executed and status == "failed")
        counts["tool_cancellations"] += int(status == "cancelled")
        counts["tool_interruptions"] += int(status == "interrupted")
        counts["tool_uncertain"] += int(status == "uncertain")
        counts["artifact_delivery_failures"] += int(delivery == "failed")
        counts["filtered_deliveries"] += int(delivery == "filtered")
        if isinstance(code, str) and code in _TOOL_CODES:
            counts[_TOOL_CODES[code]] += 1

    def observe(self, payload: dict) -> None:
        kind = payload.get("type")
        counts = self.counts
        if kind == "tool_scheduled":
            identity = payload.get("tool_use_id")
            if isinstance(identity, str):
                self._scheduled[_count(payload.get("turn")), identity] = time.perf_counter()
        elif kind == "message_start":
            # Drop abandoned schedules after a broken stream. Never export call ids.
            self._scheduled.clear()
        elif kind == "tool_protocol_stats":
            for name in _PROTOCOL:
                counts[name] += _count(payload.get(name))
        elif kind == "token_usage":
            counts["replayed_responses"] += int(payload.get("replayed") is True)
        elif kind == "tool_observation":
            counts["repeated_operations"] += _count(payload.get("repeats"))
        elif kind == "loop_transition" and payload.get("reason") in ("main_stalled", "worker_stalled"):
            counts["stalls"] += 1
        elif kind == "delivery_check":
            counts["delivery_checks"] += 1
            counts["delivery_retries"] += int(payload.get("decision") == "retry")
            counts["delivery_blocks"] += int(payload.get("decision") == "block")
        elif kind == "context_compaction" and payload.get("status") in ("completed", "failed", "cancelled"):
            counts["compactions" if payload["status"] == "completed" else "compaction_errors"] += 1
            counts["compaction_ms"] += _count(payload.get("elapsedMs"))

    def snapshot(self) -> dict:
        counts = self.counts

        def rate(key, denominator="attempts"):
            n = counts[denominator]
            return round(counts[key] / n, 6) if n else 0.0

        return {**counts, **self.costs, **{k: round(v, 3) for k, v in self.timers.items()},
                "raw_error_rate": rate("raw_errors"), "alias_rate": rate("alias_hits"),
                "rejection_rate": rate("pre_execution_rejections"),
                "repeat_error_rate": rate("repeated_errors", "protocol_errors"),
                "repair_rate": rate("repairs", "protocol_errors"),
                "command_failure_rate": rate("command_failures", "command_completions")}


# Only the current run measures child model spans. Nested agents use their own context.
_active: ContextVar[RunMetrics | None] = ContextVar("xuloom_run_metrics", default=None)


def observe_model(span) -> None:
    metrics = _active.get()
    if metrics is not None and not metrics.closed:
        metrics.timers["model_ms"] += max(0.0, span.duration_ms or 0.0)
        metrics.counts["model_errors"] += int(span.status == "error")


def _current(engine) -> RunMetrics | None:
    metrics = _active.get()
    return metrics if getattr(engine, "_run_metrics", None) is metrics else None


def observe_event(engine, payload: dict) -> None:
    metrics = _current(engine)
    if metrics is not None:
        metrics.observe(payload)


@dataclass
class _Write:
    owner: int
    metrics: RunMetrics | None
    failed: bool = False


_writing: ContextVar[_Write | None] = ContextVar("xuloom_write", default=None)
_started: ContextVar[bool] = ContextVar("xuloom_tool_started", default=False)


@contextmanager
def measure_persistence(engine):
    """Time the outer call, including lock waits, and deduplicate nested saves."""
    metrics = _current(engine)
    # ContextVars are copied into new asyncio tasks and worker threads. Only
    # synchronous nesting in this task belongs to the same physical save.
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    owner = id(task) if task else get_ident()
    previous = _writing.get()
    if previous is not None and previous.metrics is metrics and previous.owner == owner:
        yield previous
        return
    write = _Write(owner, metrics)
    start = time.perf_counter()
    token = _writing.set(write)
    try:
        yield write
    except asyncio.CancelledError:
        if metrics is not None and not metrics.closed:
            metrics.counts["persistence_cancellations"] += 1
        raise
    except BaseException:
        write.failed = True
        raise
    finally:
        _writing.reset(token)
        if metrics is not None and not metrics.closed:
            metrics.timers["persistence_ms"] += (time.perf_counter() - start) * 1000
            metrics.counts["persistence_calls"] += 1
            metrics.counts["persistence_failures"] += int(write.failed)


def record_agent_result(status: str) -> None:
    """Called by the parent task's completion callback, including pre-start cancellation."""
    metrics = _active.get()
    if metrics is not None and not metrics.closed:
        if not isinstance(status, str):
            status = "unknown"
        outcome = {"completed": "completed", "cancelled": "cancelled", "interrupted": "interrupted",
                   "uncertain": "uncertain", "unknown": "uncertain"}.get(status, "failed")
        metrics.counts["agent_" + outcome] += 1


def record_steering(engine, count: int) -> None:
    metrics = _current(engine)
    if metrics is not None:
        metrics.counts["human_interventions"] += _count(count)


def tool_started(engine, digest: str | None = None) -> None:
    """Record a dispatch, reusing the engine's digest instead of encoding arguments again."""
    metrics = _current(engine)
    if metrics is None or _started.get():
        return
    _started.set(True)
    metrics.counts["tool_handler_starts"] += 1
    if isinstance(digest, str) and len(digest) == 64:
        from xuloom.core.runtime_policy import policy_for
        seen = metrics._fingerprints
        if digest in seen:
            metrics.counts["repeated_tool_calls"] += 1
            del seen[digest]
        seen[digest] = None
        if len(seen) > policy_for(engine).observation_limit:
            del seen[next(iter(seen))]


def last_run_metrics(engine) -> dict:
    """JSON-ready copy of the last finalized measurement for the loaded session."""
    if getattr(engine, "_last_run_metrics_session", None) != engine.session_id:
        return {}
    return dict(getattr(engine, "_last_run_metrics", {}))


def measure_tool(execute):
    """Measure through receipt creation, also when span exporters are disabled."""
    @wraps(execute)
    async def measured(self, tool_block, *args, **kwargs):
        metrics = _current(self)
        if metrics is None:
            return await execute(self, tool_block, *args, **kwargs)
        start = time.perf_counter()
        identity = self._tb_get(tool_block, "id", "")
        if isinstance(identity, str):
            key = (_count(kwargs.get("turn")), identity)
            metrics.timers["queue_ms"] += (start - metrics._scheduled.pop(key, start)) * 1000
        metrics.counts["tool_calls"] += 1
        failed = True
        token = _started.set(False)
        try:
            receipt = await execute(self, tool_block, *args, **kwargs)
            failed = isinstance(receipt, dict) and bool(receipt.get("is_error"))
            if isinstance(receipt, dict):
                metrics.receipt(receipt, _started.get())
            return receipt
        except BaseException as error:
            from xuloom.core.run_result import PersistenceError
            invoked = _started.get()
            metrics.counts["tool_executions"] += int(invoked)
            if isinstance(error, asyncio.CancelledError):
                metrics.counts["tool_cancellations"] += 1
            elif isinstance(error, PersistenceError):
                metrics.counts["receipt_failures"] += int(invoked)
            else:
                metrics.counts["framework_errors"] += 1
            raise
        finally:
            _started.reset(token)
            metrics.timers["tool_ms"] += (time.perf_counter() - start) * 1000
            metrics.counts["tool_errors"] += int(failed)
    return measured


def _costs(engine) -> dict[str, float]:
    record = getattr(engine, "session_cost", None) or {}
    amounts = record.get("amounts")
    if not isinstance(amounts, dict):
        amounts = {}
    costs = {}
    for key in ("usd", "cny"):
        value = amounts.get(key.upper(), record.get(key, 0))
        # Optional legacy session values must not make a metric fail a run.
        amount = 0.0
        if type(value) in (int, float):
            try:
                if value >= 0 and isfinite(value):
                    amount = float(value)
            except OverflowError:
                pass
        costs["cost_" + key] = amount
    return costs


def _totals(engine) -> dict:
    manager = engine.tool_context.get("command_sessions")
    commands = manager.counters(engine.agent_id) if hasattr(manager, "counters") else {}
    # Optional auxiliary metadata loaded from older session files can be null.
    auxiliary = engine.auxiliary_usage if isinstance(engine.auxiliary_usage, dict) else {}
    return {"model_requests": engine.model_request_attempts,
            "unpriced_requests": _count((getattr(engine, "session_cost", None) or {}).get("unpriced_requests")),
            "auxiliary_requests": sum(_count(row.get("calls")) for row in auxiliary.values() if isinstance(row, dict)),
            **{name: _count(engine.session_token_usage.get(name)) for name in _USAGE},
            **{name: _count(commands.get(name)) for name in _COMMANDS}}


@contextmanager
def measure_run(engine):
    """Report deltas, including on cancellation. Parallel durations may overlap."""
    metrics = RunMetrics()
    start = time.perf_counter()
    before = _totals(engine)
    costs = _costs(engine)
    previous = engine.tool_context.get("collaboration_run", {})
    submitted = _count(previous.get("submitted"))
    token = _active.set(metrics)
    engine._run_metrics = metrics
    try:
        yield metrics
    except BaseException as error:
        metrics.counts["task_cancelled" if isinstance(error, asyncio.CancelledError) else "task_failed"] = 1
        raise
    finally:
        metrics.closed = True
        _active.reset(token)
        for currency, amount in _costs(engine).items():
            metrics.costs[currency] = round(max(0.0, amount - costs[currency]), 10)
        metrics.timers["elapsed_ms"] = (time.perf_counter() - start) * 1000
        for name, total in _totals(engine).items():
            metrics.counts[name] = max(0, total - before[name])
        current = engine.tool_context.get("collaboration_run", {})
        prior = submitted if current is previous else 0
        metrics.counts["delegation_submissions"] = max(0, _count(current.get("submitted")) - prior)
        metrics._scheduled.clear()
        metrics._fingerprints.clear()
        engine._last_run_metrics_session = engine.session_id
        engine._last_run_metrics = metrics.snapshot()
        engine._run_metrics = None
