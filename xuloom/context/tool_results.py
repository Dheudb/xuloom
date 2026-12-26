from __future__ import annotations

from typing import TYPE_CHECKING
from dataclasses import dataclass, replace
import json
from weakref import WeakValueDictionary
import os
from xuloom.core.runtime_policy import DEFAULT_POLICY
from xuloom.tools.result import ExecutionStatus, ToolResult, ToolErrorText, legacy_envelope, normalize_result
import uuid
import copy
from typing import Any, Dict
from xuloom.core.storage import artifact_directory

if TYPE_CHECKING:
    import asyncio


def native_tool_content(payload, *, errors=None, **serialization):
    """Preserve provider-native media blocks; archive oversized text through the existing path."""
    blocks = payload.get("content") if isinstance(payload, dict) and legacy_envelope(payload) else payload
    if not isinstance(blocks, list):
        return None
    result = []
    def text_block(text):
        rendered = serialize_tool_result(text, errors=errors, **serialization)
        return {"type": "text", "text": rendered}
    if isinstance(payload, dict):
        summary = {**payload, "content": ""}
        result.append({"type": "text", "text": serialize_tool_result(summary, **serialization)})
    for block in blocks:
        if not isinstance(block, dict):
            result.append(text_block(str(block)))
        elif block.get("type") == "text":
            result.append(text_block(block.get("text", "")))
        elif block.get("type") in {"image", "document"}:
            result.append(copy.deepcopy(block))
        else:
            result.append(text_block(str(block)))
    return result


def build_tool_result(
    *,
    ok: bool,
    content: str,
    metadata: Dict[str, Any] | None = None,
    is_error: bool = False,
) -> Dict[str, Any]:
    return {
        "ok": ok,
        "content": content,
        "metadata": metadata or {},
        "is_error": is_error,
    }


def serialize_tool_result(
    payload: Any,
    *,
    spill_threshold_chars: int = DEFAULT_POLICY.spill_threshold_chars,
    artifact_dir: str | None = None,
    spill_recorder=None,
    reader="file_read_tool",
    errors: list[str] | None = None,
    execution_status: ExecutionStatus | None = None,
) -> str:
    if isinstance(payload, ToolErrorText) and len(payload) > spill_threshold_chars:
        execution_status = payload.execution_status
        payload = payload.outcome.as_legacy()
    if isinstance(payload, ToolResult):
        execution_status = payload.execution_status
        payload = payload.as_legacy()
    if isinstance(payload, str) and len(payload) > spill_threshold_chars:
        payload = build_tool_result(ok=True, content=payload)
    if isinstance(payload, dict) and legacy_envelope(payload):
        content = str(payload.get("content", ""))
        metadata = dict(payload.get("metadata", {}) or {})
        # Producers can mark links already present in their content. Other
        # tools may supply sources only as metadata; that evidence stays visible.
        if metadata.pop("sources_in_content", False) is True:
            metadata.pop("sources", None)
        is_error = bool(payload.get("is_error", False))
        ok = bool(payload.get("ok", False))

        if content and len(content) > spill_threshold_chars:
            try:
                artifact_dir = artifact_dir if artifact_dir is not None else str(artifact_directory())
                os.makedirs(artifact_dir, exist_ok=True)
                file_path = os.path.abspath(
                    os.path.join(
                        artifact_dir,
                        f"tool-result-{uuid.uuid4().hex}.txt",
                    )
                )
                from xuloom.core.storage import atomic_text
                atomic_text(file_path, content)
                metadata["content_spilled"] = True
                metadata["content_spilled_path"] = file_path
                metadata["original_content_chars"] = len(content)
                metadata["inline_preview_chars"] = min(800, len(content))
                metadata["truncated"] = True
                if callable(spill_recorder):
                    try:
                        spill_recorder(
                            file_path=file_path,
                            original_content_chars=len(content),
                            metadata=metadata,
                        )
                    except Exception:
                        pass
                preview = content[:800]
                content = (
                    "Tool result was too large for inline context and has been written to disk.\n"
                    f"Reference path: {file_path}\n"
                    f"Read the complete result with {reader} using offset and limit for lines, or char_offset and char_limit for long single lines; this preview is not the full result.\n"
                    f"Preview:\n{preview}"
                )
            except Exception as e:
                if errors is not None:
                    errors.append("content_archive_failed")
                metadata["content_spill_error"] = type(e).__name__
                metadata["execution_status"] = execution_status or ("failed" if is_error or not ok else "success")
                metadata["truncated"] = False
                ok = False
                is_error = True
                content = "Full result could not be archived. Do not repeat the operation. Original content follows without truncation.\n" + content

        lines = [f"Status: {'ok' if ok and not is_error else 'error'}"]
        if metadata:
            lines.append("Metadata:")
            for key, value in metadata.items():
                lines.append(f"- {key}: {value}")
        if content:
            lines.append("Content:")
            lines.append(content)

        return "\n".join(lines).strip()

    return str(payload)


@dataclass(frozen=True, slots=True)
class Delivery:
    """Presentation plus the immutable execution outcome, before checkpointing."""

    result: ToolResult
    raw: object
    text: str
    native_content: list[dict] | None
    media: list[dict]
    command_receipt: dict | None
    delivery_error: str | None


def _command(raw: str, result: ToolResult, threshold: int) -> tuple[ToolResult, dict | None, object]:
    """Only the command tool has a JSON control protocol. Preserve small receipts verbatim."""
    body = json.loads(raw)
    if not isinstance(body, dict):
        return result, None, raw
    status = body.get("status")
    if not isinstance(raw, ToolErrorText):
        if status == "running":
            result = replace(result, execution_status="running")
        elif status in {"error", "failed", "cancelled", "interrupted", "timed_out", "output_limit", "storage_error", "output_incomplete"}:
            started = body.get("executed") is not False
            execution: ExecutionStatus = "failed" if started else "not_executed"
            if status in {"cancelled", "interrupted"}:
                execution = status
            error = body.get("error") or {}
            result = replace(result, execution_status=execution, execution_started=started,
                             error_code=error.get("code") or ("timeout" if status == "timed_out" else "execution_failure"))
    if len(raw) <= threshold:
        return result, body, raw
    metadata = {key: body[key] for key in ("id", "status", "exit_code", "executed", "shell_syntax_hint",
        "wait_interrupted", "recovery_hint", "cleanup_error", "same_failure_count", "output_complete") if key in body}
    tails = [label + ": " + block["text"][-600:]
             for label, block in (("stderr", body.get("stderr") or {}), ("stdout", body.get("stdout_tail") or {}))
             if block.get("text")]
    diagnostic = (body.get("error") or {}).get("message") or body.get("output_error")
    if not diagnostic and result.is_error:
        diagnostic = (body.get("output") or {}).get("text")
    if tails:
        metadata["diagnostic_tail"] = "\n".join(tails)
    elif diagnostic:
        metadata["diagnostic_tail"] = str(diagnostic)[-600:]
    return result, body, replace(result, metadata={**result.metadata, **metadata}).as_legacy()


def _render(raw_result, *, tool_name, inputs, media_dir, media_name, **serialization) -> Delivery:
    # No engine state access here. Classification precedes filtering, spilling and previews.
    from xuloom.core.model_inputs import filter_tool_media
    from xuloom.context.tool_media import archive_images

    result = normalize_result(raw_result)
    errors: list[str] = []
    if result.metadata:
        try:
            json.dumps(result.metadata, ensure_ascii=False, allow_nan=False)
        except Exception:
            result = replace(result, delivery_status="failed", metadata={"metadata_delivery_failed": True})
            errors.append("artifact_delivery_failure")
    raw = result.as_legacy() if isinstance(raw_result, ToolResult) or errors else raw_result
    if isinstance(raw_result, ToolResult) and not isinstance(result.content, str):
        if not isinstance(result.content, list) or not result.content or not all(
                isinstance(b, dict) and b.get("type") in ("text", "image", "document") for b in result.content):
            raw["content"] = json.dumps(result.content, ensure_ascii=False, default=str)
    command_receipt = None
    threshold = serialization["spill_threshold_chars"]
    payload = raw
    if tool_name == "command_tool" and isinstance(raw, str):
        result, command_receipt, payload = _command(raw, result, threshold)
    elif isinstance(raw, ToolErrorText) and len(raw) > threshold:
        payload = result.as_legacy()
    elif isinstance(raw, list) or legacy_envelope(raw):
        filtered = filter_tool_media(raw, inputs)
        if filtered is not raw:
            result = replace(result, delivery_status="filtered")
            errors.append("unsupported_input")
            raw = payload = filtered
    serialization["execution_status"] = result.execution_status
    native = native_tool_content(payload, errors=errors, **serialization)
    media = []
    if native is not None:
        media = archive_images(native, media_dir, name=media_name)
        if any("error" in item for item in media):
            errors.append("media_preview_failed")
        payload = "\n".join(part["text"] for part in native if part.get("type") == "text") + "\n[Media blocks retained in tool receipt.]"
    text = serialize_tool_result(payload, errors=errors, **serialization)
    error: str | None
    if "content_archive_failed" in errors:
        result = replace(result, delivery_status="failed")
        error = "artifact_delivery_failure"
    elif errors:
        error = errors[0]
    else:
        error = (result.error_code or "artifact_delivery_failure") if result.delivery_status != "delivered" else None
    if "artifact_delivery_failure" in errors:
        text = _delivery_warning(text, native, result, "The tool metadata could not be encoded.")
    return Delivery(result, raw, text, native, media, command_receipt, error)


def _delivery_warning(text, native, result, detail):
    notice = (f"Tool execution status: {result.execution_status}. {detail} "
              "Inspect existing effects; do not repeat the operation automatically.")
    if native is not None:
        native.insert(0, {"type": "text", "text": notice})
    return notice + "\n" + text


# One gate per event loop across engines. Idle gates have no owner or retained loop.
_gates: WeakValueDictionary[int, asyncio.BoundedSemaphore] = WeakValueDictionary()


async def deliver_tool_result(raw_result, *, tool_name, inputs, artifact_dir, media_dir, media_name="",
                              spill_threshold_chars=DEFAULT_POLICY.spill_threshold_chars, reader="file_read_tool",
                              spill_recorder=None) -> Delivery:
    """Limit outstanding archive/decoder jobs. Never post engine mutations to a worker."""
    spills: list[dict] = []
    options = dict(tool_name=tool_name, inputs=inputs, media_dir=media_dir, media_name=media_name,
                   spill_threshold_chars=spill_threshold_chars, reader=reader, artifact_dir=artifact_dir,
                   spill_recorder=lambda **record: spills.append(record))
    content = (raw_result.content if isinstance(raw_result, ToolResult) else
               raw_result.get("content") if isinstance(raw_result, dict) else raw_result)
    if isinstance(content, str) and len(content) <= spill_threshold_chars:
        return _render(raw_result, **options)
    # Resolve engine-owned names on the owner loop, never in the archive worker.
    # Short plain results never need the reader name and skip catalog construction.
    if callable(reader):
        options["reader"] = reader()

    # The offline Windows file worker imports this module without Winsock.
    import asyncio

    key = id(asyncio.get_running_loop())
    gate = _gates.get(key)
    if gate is None:
        gate = _gates[key] = asyncio.BoundedSemaphore(2)
    async with gate:
        task = asyncio.create_task(asyncio.to_thread(_render, raw_result, **options))
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        value = task.result()
    if spill_recorder is not None:
        for record in spills:
            try:
                spill_recorder(**record)
            except Exception:
                warning = _delivery_warning(value.text, value.native_content, value.result,
                                            "The content was archived but its reference could not be registered.")
                value = replace(value, text=warning, result=replace(value.result, delivery_status="failed"),
                                delivery_error="artifact_delivery_failure")
    if cancelled:
        raise asyncio.CancelledError()
    return value
