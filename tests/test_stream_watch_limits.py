"""Stream timeout defaults and deterministic deadlines; no API calls or long waits."""
import asyncio
import os
import time
import unittest
from unittest.mock import patch

from xuloom.protocols.stream_watch import StreamInterrupted, StreamWatch, stream_limits


class StreamLimitTests(unittest.TestCase):
    def test_default_idle_timeout_is_ten_minutes(self):
        with patch.dict(os.environ, {}, clear=True), patch('xuloom.protocols.stream_watch.load_config', return_value={}):
            self.assertEqual(stream_limits(), (480, 600, 1))

    def test_explicit_config_and_environment_overrides_remain_supported(self):
        with patch.dict(os.environ, {}, clear=True), patch('xuloom.protocols.stream_watch.load_config', return_value={'stream_idle_timeout_sec': 90}):
            self.assertEqual(stream_limits()[1], 90)
            with patch.dict(os.environ, {'XULOOM_STREAM_IDLE_TIMEOUT_SEC': '120'}):
                self.assertEqual(stream_limits()[1], 120)

    def test_invalid_override_uses_new_default(self):
        for value in ['bad', 'nan', 'inf', '0', '-1', '3601']:
            with self.subTest(value=value), patch.dict(os.environ, {'XULOOM_STREAM_IDLE_TIMEOUT_SEC': value}, clear=True), patch('xuloom.protocols.stream_watch.load_config', return_value={}):
                self.assertEqual(stream_limits()[1], 600)


class StreamDeadlineTests(unittest.IsolatedAsyncioTestCase):
    def watch(self):
        async def emit(_metrics):
            pass
        with patch.dict(os.environ, {}, clear=True), patch('xuloom.protocols.stream_watch.load_config', return_value={}):
            return StreamWatch(asyncio.Event(), emit)

    async def test_sixty_one_seconds_without_progress_keeps_waiting(self):
        watch = self.watch()
        # Freeze only the watch clock. Real monotonic timestamps can round the
        # 539-second remainder up by a few picoseconds on Windows.
        watch.last_progress = 1000
        future = asyncio.get_running_loop().create_future()

        async def receive(_tasks, *, timeout, return_when):
            self.assertEqual(timeout, 539)
            future.set_result('next useful chunk')
            return {future}, set()

        with patch('xuloom.protocols.stream_watch.time') as clock, \
                patch('xuloom.protocols.stream_watch.asyncio.wait', side_effect=receive):
            clock.monotonic.return_value = 1061
            self.assertEqual(await watch.wait(future), 'next useful chunk')

    async def test_six_hundred_seconds_still_bounds_a_stalled_stream(self):
        watch = self.watch()
        watch.last_progress = time.monotonic() - 601
        future = asyncio.get_running_loop().create_future()
        with self.assertRaisesRegex(StreamInterrupted, '600 秒'):
            await watch.wait(future)
        self.assertTrue(future.cancelled())


if __name__ == '__main__':
    unittest.main()
