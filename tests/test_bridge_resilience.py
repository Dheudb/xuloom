"""A bad RPC must not drop another task, block a confirmation, or persist invalid input."""
import asyncio
import io
import json
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from xuloom.desktop import bridge


class WireTests(unittest.IsolatedAsyncioTestCase):
    async def exchange(self, requests):
        seen = []
        stream = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        chunks = iter([*requests, b'{"id":99,"method":"ping"}\n', b""])

        class Fixture:
            def __init__(self, emit):
                self.emit = emit

            async def dispatch(self, method, params):
                seen.append(method)
                if method == "result":
                    return float("nan")
                if method == "circular":
                    row = {}
                    row["bad"] = row
                    return row
                if method == "event":
                    self.emit({"type": "text_delta", "text": "hello\ud800"})
                if method == "cancel":
                    raise asyncio.CancelledError
                if method == "bad_exception":
                    class BrokenError(Exception):
                        def __str__(self):
                            raise RuntimeError("bad error formatting")
                    raise BrokenError
                if method == "error":
                    raise ValueError()
                return "ok"

            async def close(self):
                pass

        with patch.object(bridge, "pipe_reader", return_value=lambda: next(chunks)), \
                patch("sys.stdin", Mock(fileno=lambda: 0)), patch("sys.stdout", stream):
            await bridge.serve(Fixture)
        stream.seek(0)
        rows = [json.loads(line, parse_constant=lambda value: self.fail(value)) for line in stream]
        replies = {r["id"]: r for r in rows if "id" in r}
        self.assertEqual(replies[99]["result"], "ok")
        return seen, rows, replies

    async def test_eof_does_not_stream_cleanup_events_into_an_unread_pipe(self):
        stream = io.StringIO()
        released = asyncio.Event()

        class Fixture:
            def __init__(self, emit):
                self.emit = emit

            async def close(self):
                self.emit({"type": "turn_trace", "text": "x" * 65536})
                released.set()

        with patch.object(bridge, "pipe_reader", return_value=lambda: b""), \
                patch("sys.stdin", Mock(fileno=lambda: 0)), patch("sys.stdout", stream):
            await bridge.serve(Fixture)
        self.assertTrue(released.is_set())
        self.assertEqual(stream.tell(), 0)

    async def test_split_utf8_and_multiple_lines_in_a_chunk(self):
        frames = ('{"id":1,"method":"分片"}\n{"id":2,"method":"ack"}\n').encode()
        seen, _, replies = await self.exchange([frames[i:i + 1] for i in range(21)] + [frames[21:]])
        self.assertEqual(seen, ["分片", "ack", "ping"])
        self.assertEqual(set(replies), {1, 2, 99})

    async def test_deep_line_does_not_close_bridge(self):
        seen, rows, _ = await self.exchange([b"[" * 3000 + b"]" * 3000 + b"\n"])
        self.assertEqual(seen, ["ping"])
        self.assertEqual(rows[0]["event"]["type"], "protocol_error")

    async def test_nonportable_input_never_dispatched(self):
        bad = [b'{"value": NaN}', b'{"value":1e999}', b'{"value":"\\udfff"}',
               b'{"\\ud800": 0}', b'["not a mapping"]', b'false']
        requests = [b'{"method":"mutate","id":%d,"params":%s}\n' % (i, value) for i, value in enumerate(bad)]
        seen, _, replies = await self.exchange(requests)
        self.assertEqual(seen, ["ping"])
        for i in range(len(bad)):
            self.assertEqual(replies[i]["errorCode"], "invalid_request")

    async def test_interrupted_requests_still_get_one_failure_reply(self):
        _, rows, replies = await self.exchange([
            b'{"id":1,"method":"cancel"}\n{"id":2,"method":"bad_exception"}\n'
        ])
        self.assertEqual(len(rows), 3)
        for i in (1, 2):
            self.assertTrue(replies[i]["error"])

    async def test_plugin_errors_cannot_silently_drop_a_reply(self):
        methods = ["result", "circular", "event", "error"]
        _, rows, replies = await self.exchange(
            [(json.dumps({"id": i, "method": m}) + "\n").encode() for i, m in enumerate(methods)])
        self.assertEqual(len(replies), 5)
        for i in (0, 1, 3):
            self.assertTrue(replies[i]["error"])
        self.assertTrue(any(r.get("event", {}).get("type") == "protocol_error" for r in rows))


class StartTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_goal_cannot_report_started(self):
        with tempfile.TemporaryDirectory() as home:
            app = bridge.DesktopBridge(lambda event: None, home)
            app.ensure_engine = AsyncMock(return_value=Mock(goal=None))
            app.goal_turn = AsyncMock()
            try:
                with self.assertRaises(ValueError):
                    await app.dispatch("goal.run", {})
                self.assertIsNone(app.turn_task)
            finally:
                await app.close()

    async def test_invalid_control_fields_rejected_before_loading_engine(self):
        required = {
            "agents.cancel": "agentId", "agents.read": "name", "skills.read": "name",
            "goal.control": "action", "goal.create": "objective", "schedule.add": "prompt",
            "schedule.control": "id", "schedule.deliver": "id", "respond": "requestId",
            "browser.capture_result": "requestId", "mcp.install": "id", "mcp.remove": "name",
            "mcp.test": "name", "mcp.oauth.login": "name", "mcp.oauth.logout": "name",
            "permissions.set": "mode", "execution.set": "mode", "storage.mutate": "action",
        }
        with tempfile.TemporaryDirectory() as home:
            app = bridge.DesktopBridge(lambda event: None, home)
            app.ensure_engine = AsyncMock(side_effect=AssertionError("opened engine"))
            try:
                for method, field in required.items():
                    for params in ({}, {field: []}, {field: True}):
                        with self.subTest(method=method, field=field, params=params), self.assertRaises(ValueError):
                            await app.dispatch(method, params)
                for method, params in [
                    ("goal.create", {"objective": "work"}),
                    ("goal.update", {"objective": "work", "resume": "false"}),
                    ("mcp.market", {"query": 1}),
                    ("prompt", {"text": {}}),
                    ("prompt", {"text": "hello", "skills": "not-an-array"}),
                    ("prompt", {"text": "hello", "attachments": {}}),
                    ("prompt", {"text": "hello", "mode": []}),
                    ("initialize", {"permissionMode": []}),
                ]:
                    with self.subTest(method=method, params=params), self.assertRaises(ValueError):
                        await app.dispatch(method, params)
                app.ensure_engine.assert_not_called()
            finally:
                await app.close()

    async def test_stop_while_opening_engine_cannot_start_a_turn_afterwards(self):
        with tempfile.TemporaryDirectory() as home:
            app = bridge.DesktopBridge(lambda event: None, home)
            opened, release = asyncio.Event(), asyncio.Event()

            async def prepare(write):
                opened.set()
                await release.wait()
                return Mock()

            app.ensure_engine = prepare
            app.turn = AsyncMock()
            pending = asyncio.create_task(app.dispatch("prompt", {"text": "first"}))
            await asyncio.wait_for(opened.wait(), 3)
            try:
                await asyncio.wait_for(app.dispatch("stop", {}), 3)
                release.set()
                with self.assertRaises(ValueError):
                    await pending
                self.assertIsNone(app.turn_task)
                app.turn.assert_not_called()
                self.assertTrue((await app.dispatch("prompt", {"text": "next"}))["started"])
                await app.turn_task
                app.turn.assert_awaited_once()
            finally:
                release.set()
                await asyncio.gather(pending, return_exceptions=True)
                await app.close()

    async def test_stop_also_invalidates_pending_managed_starts(self):
        for method in ("goal.run", "agents.pipeline", "schedule.deliver", "prompt.resume"):
            with self.subTest(method=method), tempfile.TemporaryDirectory() as home:
                app = bridge.DesktopBridge(lambda event: None, home)
                opening, release = asyncio.Event(), asyncio.Event()
                engine = Mock(goal=None, messages=[], turn_traces=[])

                async def prepare(write):
                    opening.set()
                    await release.wait()
                    return engine

                app.ensure_engine = prepare
                app.pipeline_control = app.goal_turn = AsyncMock()
                task = asyncio.create_task(app.dispatch(method, {"id": "job"}))
                await asyncio.wait_for(opening.wait(), 3)
                await app.dispatch("stop", {})
                release.set()
                try:
                    with self.assertRaisesRegex(ValueError, "stopped"):
                        await task
                    self.assertIsNone(app.turn_task)
                finally:
                    await app.close()
                    if app.turn_task:
                        await asyncio.gather(app.turn_task, return_exceptions=True)

    async def test_simultaneous_starts_must_not_overwrite_owner(self):
        with tempfile.TemporaryDirectory() as home:
            app = bridge.DesktopBridge(lambda event: None, home)
            opening, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

            async def prepare(write):
                opening.set()
                await release.wait()
                return Mock()

            async def held(*args):
                await finished.wait()

            app.ensure_engine = prepare
            app.pipeline_control = held
            starters = [asyncio.create_task(app.dispatch("agents.pipeline", {})) for _ in range(2)]
            await asyncio.wait_for(opening.wait(), 3)
            release.set()
            try:
                results = await asyncio.gather(*starters, return_exceptions=True)
                self.assertEqual(results.count({"started": True}), 1)
                self.assertEqual(sum(isinstance(r, ValueError) for r in results), 1)
            finally:
                finished.set()
                await app.close()
