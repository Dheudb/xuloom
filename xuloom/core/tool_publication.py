"""Durability barriers shared by streaming, batched and host tool dispatch."""
import asyncio
from contextlib import asynccontextmanager

from xuloom.core.run_result import PersistenceError


class ToolPersistenceError(PersistenceError):
    """A delivery failure must never change what happened at the handler."""

    error_code = "persistence_failure"
    delivery_status = "failed"

    def __init__(self, detail, receipt=None):
        super().__init__(detail)
        self.execution_started = bool(receipt and receipt.get("execution_started"))
        self.execution_status = receipt.get("execution_status", "not_executed") if receipt else "not_executed"


def _lock(engine):
    lock = getattr(engine, "_tool_publication_lock", None)
    if lock is None:
        lock = engine._tool_publication_lock = asyncio.Lock()
    return lock


async def wait_publication(engine):
    """Don't read a staged receipt while its checkpoint can still roll back."""
    lock = getattr(engine, "_tool_publication_lock", None)
    if lock is not None and lock.locked():
        async with lock:
            pass


async def settle(task):
    # A cancelled tool still owns its write. Drain even on repeated cancellation.
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    task.result()
    if cancelled:
        raise asyncio.CancelledError


def results_settled(engine, results):
    """Whether each current receipt has its own completed durability barrier."""
    if not results:
        return False
    from xuloom.core.receipt_store import candidates
    from xuloom.core.tool_execution import tool_identity
    owner, _ = tool_identity(engine, "", {})
    for receipt in results:
        if receipt.get("_cached"):
            return False
        rows = [row for row in candidates(engine.recent_tool_activity, owner, receipt.get("tool_use_id"))
                if row.get("user_turn_id") == owner]
        if len(rows) != 1 or rows[0].get("tool_result") != receipt:
            return False
    return True


async def checkpoint(engine, detail, receipt=None):
    try:
        if await engine._persist_checkpoint():
            return
    except Exception as error:
        raise ToolPersistenceError(detail, receipt) from error
    raise ToolPersistenceError(detail, receipt)


@asynccontextmanager
async def stage_receipt(engine):
    """Hold the rollback boundary, never the handler itself, under this lock."""
    async with _lock(engine):
        yield


async def save_result(engine, receipt):
    detail = ("Tool may have executed but its result could not be persisted; do not replay it automatically."
              if receipt["execution_started"] else "Tool was not executed and its error could not be persisted.")
    await checkpoint(engine, detail, receipt)


async def save_intent(engine, tool_id, *, read_only, digest):
    async with _lock(engine):
        intent = engine.in_progress_tools[tool_id]
        intent.update(phase="executing", read_only=read_only, execution_digest=digest)
        try:
            await checkpoint(engine, "Could not persist execution intent; tool was not executed.")
        except BaseException:
            # No handler has been called. A disk-only intent left by an abrupt
            # shutdown remains conservative when read by an older engine.
            engine.in_progress_tools.pop(tool_id, None)
            raise


async def read_checkpoint(engine, row=None, raw_result=None):
    """Coalesce ready reads, retaining a strong owner until their flush settles."""
    group = getattr(engine, "_read_checkpoints", None)
    if group is None or group[1].done():
        queue: list[tuple[asyncio.Future, dict | None, object]] = []
        task = asyncio.create_task(_flush_reads(engine, queue))
        group = engine._read_checkpoints = (queue, task)

        def finish(flush):
            # A task cancelled before its first tick never enters a try/finally.
            # Only detach this batch, never a newer one queued during the write.
            if engine._read_checkpoints is group:
                engine._read_checkpoints = None
            error = None if flush.cancelled() else flush.exception()
            for future, entry, _ in queue:
                if future.done():
                    continue
                if flush.cancelled():
                    future.cancel()
                elif error is not None:
                    future.set_exception(ToolPersistenceError(str(error), entry and entry["tool_result"]))
                else:
                    future.set_result(None)

        task.add_done_callback(finish)
    queue, task = group
    waiter = asyncio.get_running_loop().create_future()
    queue.append((waiter, row, raw_result))
    try:
        await waiter
    except asyncio.CancelledError:
        await settle(task)
        raise


async def _flush_reads(engine, queue):
    from xuloom.core.tool_execution import _ReceiptStage, _stage_result
    if not queue:
        # Eager task factories may run inline before the first caller has
        # attached its waiter and published ownership of this batch.
        await asyncio.sleep(0)
    engine._read_checkpoints = None
    async with _lock(engine):
        active = [item for item in queue if not item[0].cancelled()]
        if not active:
            return
        receipts = [(row, raw) for _, row, raw in active if row is not None]
        stage = None
        try:
            if receipts:
                stage = _ReceiptStage(engine, [row for row, _ in receipts])
                for row, raw in receipts:
                    _stage_result(engine, row, raw)
                    engine.in_progress_tools.pop(row["tool_use_id"])
                engine._sync_message_context()
            await checkpoint(engine, "Could not persist the read-only tool checkpoint.")
        except BaseException:
            if stage is not None:
                stage.rollback(engine)
                engine._sync_message_context()
            raise
