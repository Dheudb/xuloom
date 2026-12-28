"""Exhaust the small two-instruction state space, including storage failures."""

import asyncio
import unittest
import uuid
from collections import deque
from types import SimpleNamespace

from xuloom.core import steering
from xuloom.core.run_result import PersistenceError


IDS = tuple(str(uuid.UUID(int=i)) for i in (10, 11))
ACTIONS = ("first", "second", "conflict", "withdraw", "withdraw_second",
           "deliver", "stop", "restart", "compact", "fail_add", "fail_withdraw", "fail_deliver",
           "raise_add", "raise_withdraw", "raise_deliver")


def write_error():
    raise OSError("storage unavailable")


def nothing():
    pass


def harness():
    return SimpleNamespace(
        active_run_task=SimpleNamespace(done=lambda: False),
        abort_event=asyncio.Event(), user_input_event=asyncio.Event(),
        user_inbox=[], applied_user_inputs={}, messages=[], tool_context={},
        _assert_open=nothing, require_writer=nothing, _sync_message_context=nothing,
    )


class SteeringTransitions(unittest.IsolatedAsyncioTestCase):
    async def test_every_reachable_transition(self):
        # Replay a shortest path to each state. The independent model keeps
        # ordered, visible, and already delivered messages separate.
        todo = deque([()])
        visited = set()
        while todo:
            path = todo.popleft()
            engine = harness()
            pending, applied, visible = {}, {}, []
            stopped = False
            delivered = []

            def event(row):
                if row["type"] == "user_input_applied":
                    delivered.extend(item["id"] for item in row["inputs"])

            engine.tool_context["capability_event"] = event
            for action in path:
                failing = action.startswith(("fail_", "raise_"))
                engine.persist_session_state = write_error if action.startswith("raise_") else lambda: not failing
                action = action.replace("raise_", "fail_")
                if action in ("first", "second", "conflict", "fail_add"):
                    key = IDS[int(action == "second")]
                    text = "different" if action == "conflict" else "补充 " + key[-1]
                    known = pending.get(key, applied.get(key))
                    if (known is not None and known != text) or (stopped and known is None):
                        with self.assertRaises(ValueError, msg=path):
                            steering.enqueue(engine, text, key)
                    elif failing and known is None:
                        with self.assertRaises(PersistenceError, msg=path):
                            steering.enqueue(engine, text, key)
                        stopped = True
                    else:
                        result = steering.enqueue(engine, text, key.upper())
                        if key not in applied:
                            pending[key] = text
                        expected = "queued" if key in pending else "applied"
                        self.assertEqual(result, {"id": key, "text": text, "status": expected}, path)
                elif action in ("withdraw", "withdraw_second", "fail_withdraw"):
                    key = IDS[int(action == "withdraw_second")]
                    if failing and key in pending:
                        with self.assertRaises(PersistenceError, msg=path):
                            steering.withdraw(engine, key)
                    else:
                        self.assertEqual(steering.withdraw(engine, key), key in pending, path)
                        pending.pop(key, None)
                elif action in ("deliver", "fail_deliver"):
                    if pending and not stopped and failing:
                        with self.assertRaises(PersistenceError, msg=path):
                            await steering.consume(engine)
                    else:
                        sent = await steering.consume(engine)
                        self.assertEqual([item["id"] for item in sent], [] if stopped else list(pending), path)
                        if not stopped:
                            visible.extend(pending)
                            applied.update(pending)
                            pending.clear()
                elif action == "stop":
                    engine.abort_event.set()
                    stopped = True
                elif action == "restart":
                    engine.user_inbox = steering.restore(engine.user_inbox)
                    engine.applied_user_inputs = steering.restore_applied(
                        engine.applied_user_inputs, engine.messages, engine.user_inbox)
                    engine.abort_event.clear()
                    stopped = False
                elif action == "compact":
                    engine.messages.clear()
                    visible.clear()
            self.assertEqual(engine.abort_event.is_set(), stopped, path)
            self.assertEqual(engine.user_input_event.is_set(), bool(pending), path)
            self.assertEqual(delivered, list(applied), path)
            self.assertEqual([m["_steering_id"] for m in engine.messages], visible, path)
            self.assertEqual(engine.user_inbox, [{"id": k, "text": v} for k, v in pending.items()], path)
            self.assertEqual(engine.applied_user_inputs, {k: steering.input_digest(v) for k, v in applied.items()}, path)
            state = (tuple(pending.items()), tuple(applied.items()), tuple(visible), stopped)
            if state not in visited:
                visited.add(state)
                todo.extend((*path, action) for action in ACTIONS)
        self.assertEqual(len(visited), 68)
