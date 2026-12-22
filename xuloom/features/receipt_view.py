"""Allowlisted presentation of persisted and live tool outcomes, including 0.3.0 receipts."""

_STATUS = {
    "success": "completed", "failed": "error", "not_executed": "error",
    "cancelled": "cancelled", "interrupted": "interrupted", "uncertain": "uncertain",
    # A completed poll can report a running process. The tool call itself no longer needs a spinner.
    "running": "background",
}


def outcome_fields(receipt: dict) -> dict:
    """Keep execution distinct from output delivery. Never include raw exception or private metadata."""
    fields = {}
    execution = receipt.get("execution_status")
    if isinstance(execution, str) and execution in _STATUS:
        fields["execution_status"] = execution
    elif receipt.get("status") == "cancelled":
        fields["execution_status"] = "cancelled"
    elif receipt.get("_not_executed"):
        fields["execution_status"] = "not_executed"
    if type(receipt.get("execution_started")) is bool:
        fields["execution_started"] = receipt["execution_started"]
    if receipt.get("delivery_status") in ("delivered", "failed", "filtered"):
        fields["delivery_status"] = receipt["delivery_status"]
    if isinstance(receipt.get("error_code"), str):
        fields["error_code"] = receipt["error_code"][:100]
    return fields


def activity_status(receipt: dict) -> dict:
    fields = outcome_fields(receipt)
    legacy = "error" if receipt.get("is_error") else "completed"
    return {"status": _STATUS.get(fields.get("execution_status"), legacy), **fields}
