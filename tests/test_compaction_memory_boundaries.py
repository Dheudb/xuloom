"""Memory jobs must survive a no-op context check and resume after shrinking history."""
import asyncio
from unittest.mock import AsyncMock, patch

from tests.test_model_adapters import AdapterFixture
from xuloom.context.compaction import compact
from xuloom.memory.session_memory import SessionMemoryConfig


class CompactionMemoryTests(AdapterFixture):
    async def test_noop_check_does_not_hash_archived_history(self):
        async with self.engine(model_contract={"context": {"window": 1000000}}) as engine:
            engine.messages.extend([{"role": "user", "content": "old" * 400000},
                                    {"role": "user", "_is_meta": True, "_origin": "system",
                                     "content": "[CompactionBoundary: test]"}])
            engine._update_compact_boundary()
            with patch("xuloom.context.compaction.stable", side_effect=AssertionError("full-history hash")):
                self.assertFalse(await compact(engine, lambda _: None))

    async def test_noop_compaction_keeps_pending_memory_work(self):
        async with self.engine(model_contract={"context": {"window": 1000000}}) as engine:
            manager = engine.session_memory_manager
            manager.config = SessionMemoryConfig(0, 0, 0)
            entered, release = asyncio.Event(), asyncio.Event()
            async def update(*args):
                entered.set()
                await release.wait()
                return 'Completed memory'
            with patch.object(manager, '_call_llm_for_update', side_effect=update):
                await manager.maybe_extract([{'role': 'user', 'content': 'Remember this', '_uuid': 'new'}], 100)
                job = manager._task
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    self.assertFalse(await compact(engine, lambda _: None))
                    await asyncio.sleep(0)  # Let cancellation settle; works on Python 3.10 too.
                    self.assertFalse(job.done(), 'No-op check cancelled a useful background request')
                finally:
                    release.set()
                    await asyncio.gather(job, return_exceptions=True)

    async def test_summary_updates_resume_after_history_shrinks(self):
        async with self.engine() as engine:
            engine.require_writer()
            manager = engine.session_memory_manager
            manager.config = SessionMemoryConfig(100, 50, 1)
            messages = [{'role': 'user', 'content': 'Remember this', '_uuid': 'before'}]
            with patch.object(manager, '_call_llm_for_update', AsyncMock(return_value='Memory')) as model:
                manager.record_tool_call()
                await manager.maybe_extract(messages, 1000)
                await manager._task
                self.assertEqual(model.await_count, 1)
                manager.record_tool_call()
                await manager.maybe_extract(messages, 200)
                self.assertEqual(model.await_count, 1)
                messages = [{'role': 'user', 'content': 'New preference', '_uuid': 'after'}]
                await manager.maybe_extract(messages, 250)
                await manager._task
                self.assertEqual(model.await_count, 2, 'Old high-water mark disabled updates after compaction')
                self.assertEqual(manager._last_summarised_msg_uuid, 'after')
