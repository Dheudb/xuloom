"""Per-engine, per-run numeric counters. Export no event bodies, ids or tool arguments."""
from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps

_PROTOCOL = ("attempts", "raw_errors", "alias_hits", "pre_execution_rejections",
             "repeated_errors", "repairs", "restored_repairs", "protocol_errors")
_COMMANDS = ("command_starts", "command_completions", "command_cancelled", "command_failures",
             "command_duration_ms", "command_timeouts", "command_repeated_failures")
_USAGE = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
_COUNTERS = (*_PROTOCOL, *_COMMANDS, *_USAGE, "model_requests", "model_errors", "replayed_responses",
             "auxiliary_requests", "tool_calls", "tool_errors", "repeated_operations", "stalls",
             "compactions", "compaction_errors", "compaction_ms", "delegation_submissions",
             "delivery_checks", "delivery_retries", "delivery_blocks")
_TIMERS = ("model_ms", "tool_ms", "queue_ms", "elapsed_ms")


def _count(value) -> int:
    return value if type(value) is int and value >= 0 else 0


class RunMetrics:
    def __init__(self) -> None:
        self._scheduled: dict[tuple[int, str], float] = {}
        self.counts = dict.fromkeys(_COUNTERS, 0)
        self.timers = dict.fromkeys(_TIMERS, 0.0)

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

        return {**counts, **{k: round(v, 3) for k, v in self.timers.items()},
                "raw_error_rate": rate("raw_errors"), "alias_rate": rate("alias_hits"),
                "rejection_rate": rate("pre_execution_rejections"),
                "repeat_error_rate": rate("repeated_errors", "protocol_errors"),
                "repair_rate": rate("repairs", "protocol_errors"),
                "command_failure_rate": rate("command_failures", "command_completions")}


# Only the current run measures child model spans. Nested agents use their own context.
_active: ContextVar[RunMetrics | None] = ContextVar("xuloom_run_metrics", default=None)


def observe_model(span) -> None:
    metrics = _active.get()
    if metrics is not None:
        metrics.timers["model_ms"] += max(0.0, span.duration_ms or 0.0)
        metrics.counts["model_errors"] += int(span.status == "error")


def _current(engine) -> RunMetrics | None:
    metrics = _active.get()
    return metrics if getattr(engine, "_run_metrics", None) is metrics else None


def observe_event(engine, payload: dict) -> None:
    metrics = _current(engine)
    if metrics is not None:
        metrics.observe(payload)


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
        try:
            receipt = await execute(self, tool_block, *args, **kwargs)
            failed = isinstance(receipt, dict) and bool(receipt.get("is_error"))
            return receipt
        finally:
            metrics.timers["tool_ms"] += (time.perf_counter() - start) * 1000
            metrics.counts["tool_errors"] += int(failed)
    return measured


def _totals(engine) -> dict:
    manager = engine.tool_context.get("command_sessions")
    commands = manager.counters(engine.agent_id) if hasattr(manager, "counters") else {}
    # Optional auxiliary metadata loaded from older session files can be null.
    auxiliary = engine.auxiliary_usage if isinstance(engine.auxiliary_usage, dict) else {}
    return {"model_requests": engine.model_request_attempts,
            "auxiliary_requests": sum(_count(row.get("calls")) for row in auxiliary.values() if isinstance(row, dict)),
            **{name: _count(engine.session_token_usage.get(name)) for name in _USAGE},
            **{name: _count(commands.get(name)) for name in _COMMANDS}}


@contextmanager
def measure_run(engine):
    """Report deltas, including on cancellation. Parallel durations may overlap."""
    metrics = RunMetrics()
    start = time.perf_counter()
    before = _totals(engine)
    previous = engine.tool_context.get("collaboration_run", {})
    submitted = _count(previous.get("submitted"))
    token = _active.set(metrics)
    engine._run_metrics = metrics
    try:
        yield metrics
    finally:
        _active.reset(token)
        metrics.timers["elapsed_ms"] = (time.perf_counter() - start) * 1000
        for name, total in _totals(engine).items():
            metrics.counts[name] = max(0, total - before[name])
        current = engine.tool_context.get("collaboration_run", {})
        prior = submitted if current is previous else 0
        metrics.counts["delegation_submissions"] = max(0, _count(current.get("submitted")) - prior)
        metrics._scheduled.clear()
        engine._last_run_metrics_session = engine.session_id
        engine._last_run_metrics = metrics.snapshot()
        engine._run_metrics = None
