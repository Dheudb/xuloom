"""Streaming consumer cleanup must not clear a newer turn's ownership."""
import asyncio
from unittest.mock import patch
from tests.test_model_adapters import AdapterFixture
from xuloom.models import model_response


class StreamingOwnershipTests(AdapterFixture):
    async def test_closing_old_final_stream_keeps_new_turn_owned(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def blocked(request):
            entered.set()
            await release.wait()
            return model_response(text='second completed')
        self.adapter.script = [model_response(text='first completed'), blocked]
        async with self.engine() as engine:
            first = engine.submit_message('first', sys_print_callback=lambda _: None)
            second = None
            try:
                while (await anext(first))['type'] != 'final':
                    pass
                second = asyncio.create_task(engine.run('second', sys_print_callback=lambda _: None))
                await asyncio.wait_for(entered.wait(), 3)
                self.assertTrue(engine.has_active_turn())
                await first.aclose()
                self.assertTrue(engine.has_active_turn(), 'Old stream cleared the active second turn')
                self.assertIs(engine.active_run_task, second)
                rejected = await engine.run('third', sys_print_callback=lambda _: None)
                self.assertEqual(rejected.reason, 'session_busy')
                release.set()
                self.assertEqual((await second).text, 'second completed')
            finally:
                release.set()
                await first.aclose()
                if second is not None:
                    await asyncio.gather(second, return_exceptions=True)

    async def test_cancelled_stream_finishes_worker_cleanup_before_next_turn(self):
        entered, cleanup_entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def blocked(request):
            entered.set()
            await asyncio.Event().wait()
        async def close_workers():
            cleanup_entered.set()
            await release.wait()
        self.adapter.script = [blocked, model_response(text='next completed')]
        async with self.engine() as engine:
            stream = engine.submit_message('first', sys_print_callback=lambda _: None)
            pending = asyncio.create_task(anext(stream))
            closing = None
            try:
                await asyncio.wait_for(entered.wait(), 3)
                await pending
                with patch.object(engine.tool_context['subagent_tasks'], 'close', side_effect=close_workers):
                    closing = asyncio.create_task(stream.aclose())
                    await asyncio.wait_for(cleanup_entered.wait(), 3)
                    result = await engine.run('next', sys_print_callback=lambda _: None)
                    self.assertEqual(result.reason, 'session_busy')
                    self.assertEqual(len(self.adapter.requests), 1)
                    release.set()
                    await closing
                self.assertFalse(engine.has_active_turn())
                self.assertEqual((await engine.run('next', sys_print_callback=lambda _: None)).text, 'next completed')
            finally:
                release.set()
                if closing is not None:
                    await asyncio.gather(closing, return_exceptions=True)
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                await stream.aclose()
