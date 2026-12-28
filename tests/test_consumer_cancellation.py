import asyncio
import unittest
from unittest.mock import patch

from xuloom.core.run_result import RunResult
from tests import test_tool_recovery as recovery


class ConsumerCancellationTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = recovery.RecoveryTests.asyncSetUp
    asyncTearDown = recovery.RecoveryTests.asyncTearDown
    fixture = recovery.RecoveryTests.fixture

    async def test_closing_event_consumer_persists_cancellation_and_keeps_original_task(self):
        self.fixture(['DONE'])
        stream = self.engine.submit_message('Original task', sys_print_callback=lambda _: None)
        await stream.__anext__()
        await stream.aclose()
        self.assertEqual(self.engine.last_run_result['reason'], 'cancelled')
        self.assertTrue(self.engine.last_run_result['persisted'])
        self.assertFalse(self.engine.has_active_turn())
        saved = self.engine.session_manager.load_session_state(self.engine.session_id)
        self.assertEqual(saved['metadata']['last_run_result']['reason'], 'cancelled')

    async def test_slow_consumer_limits_pending_events_without_changing_order(self):
        seen = []
        async def produce(*args, event_callback, **kwargs):
            for index in range(4096):
                await event_callback({"type": "text_delta" if index % 17 else "tool_result", "index": index})
                seen.append(index)
            return RunResult("done", "completed", True)

        with patch.object(self.engine, "_run_streamed_turn", new=produce):
            stream = self.engine.submit_message("bounded")
            try:
                first = await anext(stream)
                await asyncio.sleep(0)
                self.assertLess(len(seen), 512)
                events = [first] + [event async for event in stream]
            finally:
                await stream.aclose()
        self.assertEqual([event["index"] for event in events[:-1]], list(range(4096)))
        self.assertEqual(events[-1]["type"], "final")
        self.assertEqual(events[-1]["text"], "done")

    async def test_new_tool_notification_does_not_overtake_a_blocked_delta(self):
        notifications = []

        async def produce(*args, event_callback, **kwargs):
            for index in range(1024):
                if index == 128:
                    notifications.append(asyncio.create_task(event_callback({"type": "tool_result"})))
                await event_callback({"type": "text_delta", "index": index})
            await notifications[0]
            return RunResult("done", "completed", True)

        with patch.object(self.engine, "_run_streamed_turn", new=produce):
            stream = self.engine.submit_message("mixed events")
            events = [event async for event in stream]
        self.assertGreater(events.index({"type": "tool_result"}), 128)

    async def test_full_queue_consumer_close_cannot_block_cleanup_events(self):
        stopped = asyncio.Event()

        async def produce(*args, event_callback, **kwargs):
            try:
                for _ in range(1024):
                    await event_callback({"type": "text_delta", "text": "chunk"})
                await asyncio.Future()
            finally:
                await event_callback({"type": "cleanup"})
                stopped.set()

        with patch.object(self.engine, "_run_streamed_turn", new=produce):
            stream = self.engine.submit_message("close")
            await anext(stream)
            await asyncio.sleep(0)
            await asyncio.wait_for(stream.aclose(), timeout=2)
        self.assertTrue(stopped.is_set())
        self.assertFalse(self.engine.has_active_turn())
