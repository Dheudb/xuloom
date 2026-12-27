"""Per-turn counters and the compatibility mapping seen by bound tools."""
from __future__ import annotations

from collections.abc import Iterator, MutableMapping
import copy
from typing import TYPE_CHECKING, TypedDict

if TYPE_CHECKING:
    from xuloom.core.engine_state import EngineState


SHARED_MANAGER_FIELDS = (
    "session_manager", "sync_tool_jobs", "lsp_manager", "sandbox_manager", "browser_manager",
    "shell_task_manager", "incremental_write_queue", "memory_file_manager", "artifact_tracker",
    "content_replacement_manager", "command_sessions",
)


class InitialLoopState(TypedDict):
    max_turns: int | None
    turn_count: int
    max_tokens: int
    active_model: str
    fallback_count: int
    session_output_budget: int | None
    session_input_budget: int | None
    turn_input_tokens: int
    turn_output_tokens: int
    max_tokens_recovery_attempts: int
    max_tokens_escalations: int
    reactive_compact_retries: int
    stop_hook_retries: int
    structured_output_retries: int
    empty_response_streak: int
    continue_reason: str


class LoopState(InitialLoopState, total=False):
    answer_parts: list[str]
    answer_only: bool
    observations: dict[tuple[str, str, str | None], None]
    main_stall_count: int
    worker_stall_count: int
    observation_owner: str | None
    plan_mode_guard_retries: int
    workflow_guard_retries: int
    workflow_guard_stalls: int
    turn_cost_usd: float | None
    turn_cost_amount: float | None
    turn_cost_currency: str | None


class _ContextCopy(dict):
    """Remember the origin of projected values during clear/update round trips."""

    def __init__(self, context: ToolContext):
        super().__init__(context)
        self.projected = {key: self[key] for key in context._bound}


class ToolContext(MutableMapping):
    """Project a fixed allowlist of engine fields; keep plugin slots local.

    The compatibility surface is a mutable mapping, not a second session.
    Replacing an engine collection during a rollback or model switch changes
    what the next lookup returns, including for previously bound tools.
    """

    _live = (
        "messages", "in_progress_tools", "recent_tool_activity", "subagent_registry",
        "loop_transition_history", "post_sampling_history", "token_usage_history",
        "session_token_usage", "session_id", "parent_agent_id", "agent_depth",
        "mode_thinking_overrides", "agent_role", "session_cwd", "primary_model", "model_provider", "fallback_model",
        "local_tokenizer_path", "abort_event", "sync_tool_jobs",
        "subagent_state_lock", "artifact_tracker", "file_state_cache", "execution_sandbox",
        "session_manager", "permission_manager", "hook_manager", "incremental_write_queue",
        "auto_commit_manager", "content_replacement_manager", "plan_manager",
        "structured_output_manager", "security_classifier", "todo_manager", "browser_manager",
        "shell_task_manager", "attachment_collector", "sandbox_manager", "ultraplan_manager",
    )
    _snapshots = {
        "permission_state": "permission_manager",
        "memory_files": "memory_file_manager",
        "structured_output_state": "structured_output_manager",
        "security_classifier_state": "security_classifier",
        "file_state_cache_state": "file_state_cache",
        "artifact_tracker_state": "artifact_tracker",
        "incremental_write_queue_state": "incremental_write_queue",
        "auto_commit_state": "auto_commit_manager",
        "content_replacement_state": "content_replacement_manager",
        "vcr_state": "vcr_manager",
    }
    _aliases = {"thinking_config": "default_thinking_config", "thinking_config_explicit": "_thinking_config_explicit"}
    _bound = frozenset((*_live, *_snapshots, *_aliases, "runtime_policy"))

    def __init__(self, engine: EngineState, extensions: dict[str, object]):
        self._engine = engine
        if self._bound.intersection(extensions):
            raise ValueError("Reserved tool context key")
        self._extensions = extensions

    def __getitem__(self, key: str):
        if key not in self._bound:
            return self._extensions[key]
        if key == "runtime_policy":
            return self._engine.config.runtime_policy
        if key in self._snapshots:
            data = getattr(self._engine, self._snapshots[key]).export_state()
            # Some managers return internal containers for persistence.
            return copy.deepcopy(data)
        return getattr(self._engine, self._aliases.get(key, key))

    def __contains__(self, key: object) -> bool:
        return key in self._bound or key in self._extensions

    def __iter__(self) -> Iterator[str]:
        yield from self._live
        yield from self._snapshots
        yield from self._aliases
        yield "runtime_policy"
        yield from self._extensions

    def __len__(self) -> int:
        return len(self._bound) + len(self._extensions)

    def __setitem__(self, key: str, value: object) -> None:
        if key in self._bound:
            if key not in self._snapshots and self[key] is value:
                return  # Legacy host code may publish the already bound manager.
            raise TypeError(f"{key} is bound to the engine and cannot be replaced by a tool")
        self._extensions[key] = value

    def __delitem__(self, key: str) -> None:
        if key in self._bound:
            raise TypeError(f"{key} is bound to the engine and cannot be removed by a tool")
        del self._extensions[key]

    def copy(self) -> dict:
        return _ContextCopy(self)

    def clear(self) -> None:
        # Only the mutable side belongs to the caller. Bound fields survive
        # bulk replacement even if the engine replaces them in the meantime.
        self._extensions.clear()

    def update(self, other=(), /, **kwargs) -> None:
        if isinstance(other, _ContextCopy):
            other = {k: v for k, v in other.items() if k not in other.projected or v is not other.projected[k]}
        super().update(other, **kwargs)

    def checkpoint_slots(self) -> dict[str, object]:
        """Live plugin/callback slots for the owner's in-place rollback."""
        return self._extensions
