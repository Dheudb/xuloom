"""The execution outcome is determined once, before display or archival."""
from __future__ import annotations

from dataclasses import KW_ONLY, dataclass, field
from typing import Literal, get_args

ExecutionStatus = Literal["success", "failed", "cancelled", "interrupted", "uncertain", "not_executed", "running"]
DeliveryStatus = Literal["delivered", "failed", "filtered"]
_EXECUTION = frozenset(get_args(ExecutionStatus))
_DELIVERY = frozenset(get_args(DeliveryStatus))
_LEGACY_KEYS = {"ok", "is_error", "content", "metadata"}


@dataclass(frozen=True, slots=True)
class ToolResult:
    """Explicit return contract for @tool functions, plugins and built-in tools.

    Use success(data) to return arbitrary business JSON, even if its shape
    matches the reserved legacy envelope. A list of native blocks is supported.
    """

    content: object
    _: KW_ONLY
    execution_status: ExecutionStatus = "success"
    metadata: dict[str, object] = field(default_factory=dict)
    error_code: str | None = None
    execution_started: bool = True
    delivery_status: DeliveryStatus = "delivered"

    def __post_init__(self) -> None:
        if self.execution_status not in _EXECUTION or self.delivery_status not in _DELIVERY:
            raise ValueError("Unknown execution or delivery status")
        if type(self.execution_started) is not bool or self.error_code is not None and not isinstance(self.error_code, str):
            raise TypeError("ToolResult requires boolean execution_started and an optional string error_code")
        if not isinstance(self.metadata, dict):
            raise TypeError("ToolResult metadata must be a dictionary")
        if self.execution_status == "not_executed":
            object.__setattr__(self, "execution_started", False)
        elif not self.execution_started and self.execution_status in {"success", "running", "uncertain"}:
            raise ValueError("Execution status conflicts with execution_started")

    @classmethod
    def success(cls, content: object, *, metadata: dict[str, object] | None = None) -> ToolResult:
        return cls(content, metadata=metadata or {})

    @classmethod
    def failure(cls, content: object, *, error_code: str = "execution_failure",
                metadata: dict[str, object] | None = None) -> ToolResult:
        return cls(content, execution_status="failed", error_code=error_code, metadata=metadata or {})

    @property
    def is_error(self) -> bool:
        return self.execution_status not in {"success", "running"} or self.delivery_status != "delivered"

    def as_legacy(self) -> dict[str, object]:
        metadata = dict(self.metadata)
        if self.error_code:
            metadata["code"] = self.error_code
        if self.execution_status not in {"success", "failed"} or self.delivery_status != "delivered" or "execution_status" in metadata:
            metadata["execution_status"] = self.execution_status
        if self.delivery_status != "delivered" or "delivery_status" in metadata:
            metadata["delivery_status"] = self.delivery_status
        if not self.execution_started or "executed" in metadata:
            metadata["executed"] = self.execution_started
        return {"ok": not self.is_error, "is_error": self.is_error, "content": self.content, "metadata": metadata}


def legacy_envelope(value: object) -> bool:
    """Only the complete historical build_tool_result contract controls status."""
    return (isinstance(value, dict) and _LEGACY_KEYS.issubset(value)
            and type(value["ok"]) is bool and type(value["is_error"]) is bool
            and isinstance(value["metadata"], dict))


class ToolErrorText(str):
    """Preserve the public str return of a migrated legacy tool."""

    outcome: ToolResult

    def __new__(cls, text: str, *, error_code: str = "execution_failure", execution_status: ExecutionStatus = "failed",
                execution_started: bool = True, metadata: dict[str, object] | None = None, delivery_status: DeliveryStatus = "delivered"):
        value = str.__new__(cls, text)
        value.outcome = ToolResult(str(text), execution_status=execution_status, metadata=metadata or {},
                                   execution_started=execution_started, error_code=error_code, delivery_status=delivery_status)
        return value

    @property
    def execution_started(self) -> bool:
        return self.outcome.execution_started

    @property
    def execution_status(self) -> ExecutionStatus:
        return self.outcome.execution_status

    @property
    def error_code(self) -> str | None:
        return self.outcome.error_code

    @property
    def metadata(self) -> dict[str, object]:
        return self.outcome.metadata


class ToolErrorBlocks(list):
    """Preserve the public list return of a migrated native-media tool."""

    def __init__(self, blocks, *, error_code: str = "execution_failure", execution_status: ExecutionStatus = "failed",
                 execution_started: bool = True, metadata: dict[str, object] | None = None):
        super().__init__(blocks)
        self.error_code = error_code
        self.execution_status = execution_status
        self.execution_started = execution_started
        self.metadata = metadata or {}


def normalize_result(value: object) -> ToolResult:
    if isinstance(value, ToolResult):
        return value
    if isinstance(value, ToolErrorText):
        return value.outcome
    if isinstance(value, ToolErrorBlocks):
        return ToolResult(list(value), execution_status=value.execution_status, execution_started=value.execution_started,
                          error_code=value.error_code, metadata=value.metadata)
    if isinstance(value, dict) and legacy_envelope(value):
        metadata = value["metadata"]
        started = metadata.get("executed") is not False
        status = metadata.get("execution_status")
        delivery = metadata.get("delivery_status")
        code = metadata.get("code")
        failed = not value["ok"] or value["is_error"]
        if (status not in ("uncertain", "interrupted", "failed", "cancelled", "not_executed")
                and not (status in ("success", "running") and (not failed or delivery in ("failed", "filtered")))):
            status = ("failed" if started else "not_executed") if failed else "success"
        return ToolResult(value["content"], execution_status=status, execution_started=started or status in ("success", "running", "uncertain"),
                          metadata=metadata, delivery_status=delivery if delivery in ("failed", "filtered") else "delivered",
                          error_code=(code if isinstance(code, str) and code else "execution_failure") if failed else None)
    return ToolResult.success(value)
