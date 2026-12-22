"""Own background subagent tasks and their cancellation lifecycle."""
import asyncio
from collections import deque
import inspect

from xuloom.observability.metrics import record_agent_result


def cancelled_worker(agent_id):
    """Keep registry and foreground/background receipts consistent after a stop."""
    return {"agent_id": agent_id, "status": "cancelled", "phase": "cancelled",
            "receipt": {"status": "cancelled", "legacy_status": "cancelled", "reason": "cancelled", "ok": False}}


class SubagentTasks:
    def __init__(self, limit=None, queue_limit=None):
        self.limit = limit
        self.queue_limit = queue_limit
        self.tasks = {}
        self.results = {}
        self.backends = {}  # Optional transport handles; admission still uses this FIFO.
        self.input_events = {}  # Live local workers only; messages remain in the durable registry.
        self.delivered = set()
        self.running = set()
        self.pending = deque()
        self._condition = None
        self._closing = False
        self._close_task = None
        self._stopping = set()
        self._awaiting_callback = set()
        self._finalizers = {}

    def has_unsettled_work(self):
        return (self._closing or bool(self._finalizers) or bool(self.pending) or bool(self.running)
                or any(task.cancelled() for task in self._awaiting_callback)
                or any(not task.done() for task in self.tasks.values())
                or any(not getattr(backend, "proven_closed", False) for backend in self.backends.values()))

    def check_capacity(self, count):
        if self._closing:
            raise ValueError("Subagent task owner is closing; new tasks are not accepted")
        if self.limit is not None and self.limit <= 0:
            raise ValueError("Subagent execution is disabled")
        if self.limit is not None and self.queue_limit is not None:
            outstanding = sum(not task.done() for task in self.tasks.values())
            if max(0, outstanding + count - self.limit) > self.queue_limit:
                raise ValueError("Subagent queue capacity is exhausted")

    async def _enter(self, identity):
        if self._condition is None:
            self._condition = asyncio.Condition()
        async with self._condition:
            await self._condition.wait_for(lambda: self._closing or
                bool(self.pending) and self.pending[0] == identity and (self.limit is None or len(self.running) < self.limit))
            if self._closing:
                raise asyncio.CancelledError()
            self.pending.popleft()
            self.running.add(identity)
            self._condition.notify_all()

    async def _leave(self, identity):
        if self._condition is None:
            return
        async with self._condition:
            self.running.discard(identity)
            if identity in self.pending:
                self.pending.remove(identity)
            self._condition.notify_all()

    def _start_receipt(self, task, writer, receipt):
        async def persist():
            value = writer(receipt)
            if inspect.isawaitable(value):
                value = await value
            if value is False:
                raise OSError("Could not persist subagent cancellation receipt")

        self._finalizers[task] = (writer, receipt, asyncio.create_task(persist()))

    async def _flush_receipt(self, task):
        if task.cancelled() and task in self._awaiting_callback:
            await asyncio.sleep(0)
        if task not in self._finalizers:
            return
        writer, receipt, pending = self._finalizers[task]
        if pending is None:
            # Only an explicit subsequent stop retries a failed write, never the worker.
            self._start_receipt(task, writer, receipt)
            pending = self._finalizers[task][2]
        try:
            await asyncio.shield(pending)
        except BaseException:
            current = self._finalizers.get(task)
            if current and current[2] is pending and pending.done() and (pending.cancelled() or pending.exception() is not None):
                self._finalizers[task] = (writer, receipt, None)
            raise
        self._finalizers.pop(task, None)

    async def _await_cancellation_callbacks(self):
        # gather() on already-done tasks can return before their callbacks have
        # registered the cancellation receipts on newer event loops.
        if any(task.cancelled() for task in self._awaiting_callback):
            await asyncio.sleep(0)

    async def settle_before_final(self):
        await self._await_cancellation_callbacks()
        for task in list(self._finalizers):
            if task not in self._finalizers:
                continue
            if self._finalizers[task][2] is None:
                raise OSError("Unconfirmed subagent cancellation receipt")
            await self._flush_receipt(task)

    def receipt_pending(self, agent_id):
        task = self.tasks.get(agent_id)
        return task in self._finalizers or (task in self._awaiting_callback and task.cancelled())

    def check_receipt_settled(self, agent_id):
        if self.receipt_pending(agent_id):
            raise ValueError("Subagent cancellation receipt has not settled")

    def launch_batch(self, coroutines, on_cancelled_before_start=None):
        try:
            self.check_capacity(len(coroutines))
            for identity in coroutines:
                self.check_receipt_settled(identity)
            if any(identity in self.tasks and not self.tasks[identity].done() for identity in coroutines):
                raise ValueError("Subagent is already running")
        except ValueError:
            for coroutine in coroutines.values():
                coroutine.close()
            raise
        # No awaits: capacity validation and allocation are atomic on this loop.
        for agent_id, coroutine in coroutines.items():
            self.launch(agent_id, coroutine, on_cancelled_before_start)

    def launch(self, agent_id, coroutine, on_cancelled_before_start=None):
        try:
            self.check_receipt_settled(agent_id)
            if agent_id in self.tasks and not self.tasks[agent_id].done():
                raise ValueError("Subagent is already running")
            self.check_capacity(1)
        except ValueError:
            coroutine.close()
            raise

        self.results.pop(agent_id, None)
        self.delivered.discard(agent_id)
        self.pending.append(agent_id)
        started = False
        entered = False
        async def run():
            nonlocal started, entered
            started = True
            try:
                await self._enter(agent_id)
                entered = True
                result = await coroutine
                self.results[agent_id] = result
                return result
            except asyncio.CancelledError:
                self.results[agent_id] = {**cancelled_worker(agent_id), "result": "Cancelled by user"}
                if not entered:
                    coroutine.close()
                raise
            except Exception as exc:
                if not entered:
                    coroutine.close()
                self.results[agent_id] = {"agent_id": agent_id, "status": "crashed", "result": str(exc)}
                return self.results[agent_id]
            finally:
                await self._leave(agent_id)

        task = asyncio.create_task(run())
        self._awaiting_callback.add(task)
        def settled(completed):
            self._awaiting_callback.discard(completed)
            self._stopping.discard(completed)
            if completed.cancelled() and not started:
                coroutine.close()
                if agent_id in self.pending:
                    self.pending.remove(agent_id)
                self.results[agent_id] = {**cancelled_worker(agent_id), "result": "Cancelled before execution"}
                if self._condition is not None and not self._closing:
                    async def wake():
                        async with self._condition:
                            self._condition.notify_all()
                    asyncio.create_task(wake())
            if completed.cancelled() and not entered and on_cancelled_before_start:
                self._start_receipt(completed, on_cancelled_before_start, self.results[agent_id])
            if completed.cancelled():
                status = "cancelled"
            elif completed.exception() is not None:
                status = "crashed"
            else:
                result = completed.result()
                status = "completed"
                if isinstance(result, dict):
                    status = "uncertain" if result.get("outcome_unknown") else result.get("status", status)
            record_agent_result(status)
        task.add_done_callback(settled)
        self.tasks[agent_id] = task

    def _request_stop(self, task):
        # A second cancel() can inject CancelledError into the worker's finally
        # while it persists a receipt or closes an owned resource.
        if not task.done() and task not in self._stopping:
            self._stopping.add(task)
            if not getattr(task, "cancelling", lambda: 0)():
                task.cancel()

    async def join(self, identities):
        """Join a foreground batch without treating one worker's stop as a parent abort."""
        owned = {identity: self.tasks[identity] for identity in identities}
        group = asyncio.gather(*owned.values(), return_exceptions=True)
        try:
            outcomes = await asyncio.shield(group)
        except asyncio.CancelledError:
            for task in owned.values():
                self._request_stop(task)
            await asyncio.shield(group)
            for task in owned.values():
                await self._flush_receipt(task)
            raise
        for index, (identity, task) in enumerate(owned.items()):
            if isinstance(outcomes[index], asyncio.CancelledError):
                await self._flush_receipt(task)
                outcomes[index] = {**cancelled_worker(identity), "result": "Cancelled"}
            elif isinstance(outcomes[index], BaseException):
                raise outcomes[index]
        self.delivered.update(identity for identity, task in owned.items() if self.tasks.get(identity) is task)
        return outcomes

    async def cancel(self, agent_id):
        task = self.tasks.get(agent_id)
        if task is None:
            raise ValueError("Unknown background subagent")
        self._request_stop(task)
        outcome = (await asyncio.shield(asyncio.gather(task, return_exceptions=True)))[0]
        await self._flush_receipt(task)
        if isinstance(outcome, BaseException) and not isinstance(outcome, asyncio.CancelledError):
            raise outcome
        return self.results.get(agent_id, cancelled_worker(agent_id))

    async def close(self):
        if self._close_task is None:
            self._closing = True
            tasks = list(self.tasks.values())
            for task in tasks:
                self._request_stop(task)
            self._close_task = asyncio.create_task(self._close(tasks))
        await asyncio.shield(self._close_task)

    async def _close(self, tasks):
        try:
            outcomes = await asyncio.gather(*tasks, return_exceptions=True)
            await self._await_cancellation_callbacks()
            receipts = await asyncio.gather(*(self._flush_receipt(task) for task in list(self._finalizers)),
                                            return_exceptions=True)
            failures = [value for value in outcomes if isinstance(value, BaseException)
                        and not isinstance(value, asyncio.CancelledError)]
            failures.extend(value for value in receipts if isinstance(value, BaseException))
            for identity, backend in list(self.backends.items()):
                try:
                    await backend.close()
                    self.backends.pop(identity, None)
                except Exception as error:
                    failures.append(error)
            if failures:
                raise failures[0]
        finally:
            self._closing = False
            self._close_task = None

    def completed(self):
        ready = {key: row for key, row in self.results.items()
                 if key not in self.delivered and not self.receipt_pending(key)}
        self.delivered.update(ready)
        return list(ready.values())
