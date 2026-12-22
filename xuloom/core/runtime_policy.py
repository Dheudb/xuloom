"""Per-engine tuning. Authority, durability and storage format limits are not tunable."""
from dataclasses import dataclass, field, fields


@dataclass(frozen=True)
class RuntimePolicy:
    """Scheduling and feedback thresholds. No setting grants permission to retry a tool."""

    max_turns: int = field(default=1000, metadata={"max": 1_000_000})
    main_stall_after: int = field(default=3, metadata={"max": 10_000})
    main_stall_interval: int = field(default=12, metadata={"max": 10_000})
    worker_stall_after: int = field(default=3, metadata={"max": 10_000})
    worker_block_after: int = field(default=5, metadata={"max": 10_000})
    observation_limit: int = field(default=512, metadata={"max": 65_536})
    prior_turn_receipts: int = field(default=12, metadata={"max": 1_024})
    spill_threshold_chars: int = field(default=5000, metadata={"max": 1_000_000})
    output_escalation_after: int = field(default=2, metadata={"max": 1_000})

    def __post_init__(self) -> None:
        for spec in fields(self):
            value = getattr(self, spec.name)
            ceiling = spec.metadata["max"]
            if type(value) is not int or not 1 <= value <= ceiling:
                raise ValueError(f"{spec.name} must be an integer in 1..{ceiling}")
        if self.worker_block_after <= self.worker_stall_after:
            raise ValueError("worker_block_after must be greater than worker_stall_after")


DEFAULT_POLICY = RuntimePolicy()


def policy_for(engine: object) -> RuntimePolicy:
    """Older hosts and small protocol fixtures may have no EngineConfig."""
    policy = getattr(getattr(engine, "config", None), "runtime_policy", None)
    return policy if isinstance(policy, RuntimePolicy) else DEFAULT_POLICY
