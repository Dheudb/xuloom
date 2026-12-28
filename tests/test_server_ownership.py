"""HTTP response and cleanup lifetimes keep their session owner."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from xuloom.server.app import HttpError, XuloomServer, _Request, _Session


class ServerOwnershipTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.server = XuloomServer(root=self.temp.name)
        self.engine = SimpleNamespace(has_active_turn=lambda: False, request_abort=AsyncMock(), aclose=AsyncMock())
        self.session = _Session('owned', self.engine, Path(self.temp.name))
        self.server.sessions['owned'] = self.session

    def request(self, text):
        return _Request('POST', '/v1/sessions/owned/messages', {}, json.dumps({'text': text}).encode())

    async def test_final_reply_in_delivery_still_owns_the_session(self):
        sending, release = asyncio.Event(), asyncio.Event()
        requests = []

        async def drive(session, text):
            requests.append(text)
            await session.events.put({'type': 'final', 'text': text, 'result': {'ok': True}})

        async def deliver(writer, status, body):
            if body['text'] == 'first':
                sending.set()
                await release.wait()

        with patch.object(self.server, '_drive', side_effect=drive), patch.object(self.server, '_send_json', side_effect=deliver):
            first = asyncio.create_task(self.server._message(self.session, self.request('first'), None))
            try:
                await asyncio.wait_for(sending.wait(), 2)
                self.assertTrue(self.session.run.done())
                with self.assertRaises(HttpError) as caught:
                    await self.server._message(self.session, self.request('second'), None)
                self.assertEqual(caught.exception.status, 409)
                self.assertEqual(requests, ['first'])
            finally:
                release.set()
                await first
            await self.server._message(self.session, self.request('second'), None)
            self.assertEqual(requests, ['first', 'second'])

    async def test_failed_close_keeps_session_reachable_for_retry(self):
        self.engine.aclose.side_effect = OSError('cleanup failed')
        with self.assertRaisesRegex(OSError, 'cleanup failed'):
            await self.server._close_session(self.session)
        self.assertIs(self.server.sessions.get('owned'), self.session)
        self.engine.aclose.side_effect = None
        await self.server._close_session(self.session)
        self.assertNotIn('owned', self.server.sessions)

    async def test_close_waiter_cancellation_does_not_abandon_cleanup(self):
        entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def close():
            entered.set()
            await release.wait()
            finished.set()

        self.engine.aclose.side_effect = close
        waiter = asyncio.create_task(self.server._close_session(self.session))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter
            release.set()
            await self.server._close_session(self.session)
            self.assertEqual(self.engine.aclose.await_count, 1)
            self.assertTrue(finished.is_set())
        finally:
            release.set()
            await asyncio.gather(waiter, return_exceptions=True)

    async def test_server_close_cleans_other_sessions_after_one_failure(self):
        other_engine = SimpleNamespace(aclose=AsyncMock(), request_abort=AsyncMock())
        other = _Session('other', other_engine, Path(self.temp.name))
        self.server.sessions['other'] = other
        self.engine.aclose.side_effect = OSError('first close failed')
        with self.assertRaisesRegex(OSError, 'first close failed'):
            await self.server.close()
        other_engine.aclose.assert_awaited_once()
        self.assertNotIn('other', self.server.sessions)
        self.assertIn('owned', self.server.sessions)
        self.engine.aclose.side_effect = None
        await self.server.close()
        self.assertFalse(self.server.sessions)

    async def test_cancelled_blocking_response_stops_its_producer(self):
        entered = asyncio.Event()
        async def drive(session, text):
            entered.set()
            await asyncio.Event().wait()
        with patch.object(self.server, '_drive', side_effect=drive):
            response = asyncio.create_task(self.server._message(self.session, self.request('wait'), None))
            await asyncio.wait_for(entered.wait(), 2)
            response.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await response
            self.assertTrue(self.session.run.cancelled())
            self.assertIsNone(self.session.response)
            self.engine.request_abort.assert_awaited_once()

    async def test_cancelled_producer_wakes_waiting_http_consumer(self):
        async def drive(session, text):
            await session.events.put({"type": "text_delta", "text": "partial"})
            await asyncio.sleep(0)
            raise asyncio.CancelledError

        for reader in (None, asyncio.StreamReader()):
            with patch.object(self.server, '_drive', side_effect=drive), patch.object(
                    self.server, '_send_json', new_callable=AsyncMock) as send:
                await asyncio.wait_for(self.server._message(self.session, self.request('stop'), None, reader), 1)
                result = send.await_args.args[2]["result"]
                self.assertFalse(result["ok"])
                self.assertEqual(result["reason"], "cancelled")
                self.assertFalse(self.session.running)

    async def test_paused_http_consumer_bounds_queue_and_closes_stream_on_disconnect(self):
        closed = asyncio.Event()
        sent = []

        async def stream(*args, **kwargs):
            try:
                for index in range(4096):
                    sent.append(index)
                    yield {"type": "text_delta", "text": str(index)}
            finally:
                closed.set()

        self.engine.submit_message = stream
        self.session.run = asyncio.create_task(self.server._drive(self.session, 'test'))
        await asyncio.sleep(0)
        try:
            self.assertLess(len(sent), 512)
        finally:
            await asyncio.wait_for(self.server._abandon(self.session), timeout=2)
        self.assertTrue(closed.is_set())
        self.assertTrue(self.session.run.done())

    async def test_cancel_during_approval_enqueue_clears_pending_futures(self):
        self.session.events = asyncio.Queue(maxsize=1)
        self.session.events.put_nowait({"type": "text_delta"})
        task = asyncio.create_task(self.server._ask(self.session, 'approval', {}, default="deny"))
        await asyncio.sleep(0)
        self.assertTrue(self.session.pending)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.session.pending)
        self.assertFalse(self.session.futures)

    async def test_close_cancels_pending_question_without_fabricated_answer(self):
        question = asyncio.create_task(self.server._ask(self.session, 'question', {}, default=None))
        await asyncio.wait_for(self.session.events.get(), 2)
        await self.server._close_session(self.session)
        with self.assertRaises(asyncio.CancelledError):
            await question
        self.assertFalse(self.session.pending)
        self.assertFalse(self.session.futures)

    async def test_cancelled_server_close_waiter_still_cleans_connections(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def close():
            entered.set()
            await release.wait()
        self.engine.aclose.side_effect = close
        connection = asyncio.create_task(asyncio.Event().wait())
        self.server._connections.add(connection)
        waiter = asyncio.create_task(self.server.close())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter
            release.set()
            # Await the session's cleanup, then allow the server owner to settle.
            await self.server._close_session(self.session)
            for _ in range(10):
                await asyncio.sleep(0)
            self.assertTrue(connection.done(), 'server cleanup was abandoned with an open connection')
        finally:
            release.set()
            connection.cancel()
            await asyncio.gather(connection, waiter, return_exceptions=True)
            self.server._connections.clear()

    async def test_shutdown_rejects_new_session_from_preaccepted_connection(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def close():
            entered.set()
            await release.wait()
        self.engine.aclose.side_effect = close
        closing = asyncio.create_task(self.server.close())
        request = _Request('POST', '/v1/sessions', {'authorization': 'Bearer ' + self.server.token}, b'{}')
        try:
            await asyncio.wait_for(entered.wait(), 2)
            with patch.object(self.server, '_create_session', new_callable=AsyncMock) as create, patch.object(self.server, '_send_json', new_callable=AsyncMock):
                with self.assertRaises(HttpError) as caught:
                    await self.server._route(request, None)
                self.assertEqual(caught.exception.status, 503)
                create.assert_not_awaited()
        finally:
            release.set()
            await closing

    async def test_completed_server_can_restart(self):
        self.server.port = 0
        await self.server.start()
        try:
            await self.server.close()
            await self.server.start()
            self.assertIsNone(self.server._shutdown_task)
            self.assertTrue(self.server._server.is_serving())
        finally:
            await self.server.close()
