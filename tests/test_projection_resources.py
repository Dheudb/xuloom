"""Bounded projection, page cursors and independent evidence under cancellation."""
import asyncio
import copy
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from xuloom.agents.progress import observation_fields, observe
from xuloom.context.file_state_cache import FileStateCache
from xuloom.core.storage import atomic_text
from xuloom.features.content_replacement import ContentReplacementManager
from xuloom.tools.file_read_tool import FileReadTool
from xuloom.tools.grep_tool import GrepTool


class ProjectionResourceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.manager = ContentReplacementManager(temp.name, "one")

    def test_retry_transient_archive_failure_keeps_original_and_recovers(self):
        messages = [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "first",
                                                    "content": "data" * 5000}]}]
        view = copy.deepcopy(messages)
        with self.assertLogs("xuloom.context", "WARNING"), patch("xuloom.core.storage.atomic_text", side_effect=OSError("disk unavailable")):
            self.assertEqual(self.manager.enforce_budget(view, 4096), 0)
        self.assertEqual(view, messages)
        self.assertEqual(self.manager.enforce_budget(view, 4096), 1)
        self.assertIn("persisted-output", view[0]["content"][0]["content"])
        self.assertEqual(Path(next(iter(self.manager.registry))).read_text(), messages[0]["content"][0]["content"])

    async def test_short_history_with_large_payload_archives_off_the_loop(self):
        thread = threading.get_ident()
        writes = []
        def store(*args, **kwargs):
            writes.append(threading.get_ident())
            return atomic_text(*args, **kwargs)
        messages = []
        for index in range(3):
            messages.extend([{"role": "assistant", "content": [{"type": "tool_use", "id": str(index), "name": "inspect"}]},
                             {"role": "user", "_is_tool_result": True, "content": [
                                 {"type": "tool_result", "tool_use_id": str(index), "content": "large" * 100000}]}])
        with patch("xuloom.core.storage.atomic_text", store):
            view = await self.manager.project_history_async(messages, 3000, context={})
        self.assertNotEqual(view, messages)
        self.assertTrue(writes)
        self.assertNotIn(thread, writes)

    async def test_worker_budget_preview_is_restorable_and_does_not_mutate_transcript(self):
        messages = [{"role": "user", "_is_tool_result": True, "content": [
            {"type": "tool_result", "tool_use_id": "large", "content": "A" * 500000}]}]
        original = copy.deepcopy(messages)
        thread = threading.get_ident()
        writes = []
        def store(*args, **kwargs):
            writes.append(threading.get_ident())
            return atomic_text(*args, **kwargs)
        with patch("xuloom.core.storage.atomic_text", store):
            view = await self.manager.project_history_async(messages, 4000, context={}, enforce_budget=True)
        self.assertTrue(writes)
        self.assertNotIn(thread, writes)
        self.assertIn("persisted-output", view[0]["content"][0]["content"])
        self.assertEqual(messages, original)
        restored = ContentReplacementManager(str(self.root), "one")
        restored.load_state(self.manager.export_state())
        self.assertEqual(restored.project_history(messages), view)
        restored.set_session("other")
        self.assertEqual(restored.project_history(messages), messages)

    async def test_budget_cancel_does_not_publish_any_preview_state(self):
        loop = asyncio.get_running_loop()
        started, release = asyncio.Event(), threading.Event()
        jobs = {}
        def store(*args, **kwargs):
            loop.call_soon_threadsafe(started.set)
            release.wait(timeout=4)
            return atomic_text(*args, **kwargs)
        messages = [{"role": "user", "_is_tool_result": True, "content": [
            {"type": "tool_result", "tool_use_id": str(n), "content": "x" * 30000} for n in range(6)]}]
        before = self.manager.export_state()
        with patch("xuloom.core.storage.atomic_text", store):
            job = asyncio.create_task(self.manager.project_history_async(messages, 4096,
                                      context={"sync_tool_jobs": jobs}, enforce_budget=True))
            try:
                await asyncio.wait_for(started.wait(), 2)
                job.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await job
            finally:
                release.set()
                await asyncio.gather(*jobs, return_exceptions=True)
        self.assertEqual(before, self.manager.export_state())
        self.assertLessEqual(len(list(self.root.rglob("tool-result-*"))), 1)

    async def test_large_lines_obey_page_budget_and_repeated_page_keeps_cursor(self):
        reader = FileReadTool()
        reader.context = {"file_state_cache": FileStateCache()}
        path = self.root / "rows.txt"
        rows = [str(i) + "x" * 100000 for i in range(27)]
        path.write_bytes(("\n".join(rows)).encode())
        page = await reader.execute(str(path))
        self.assertLess(len(page), 1_100_000)
        cursor = int(page.split("next offset=")[1].split("]")[0])
        self.assertIn(f"next offset={cursor}", await reader.execute(str(path)))
        next_page = await reader.execute(str(path), offset=cursor)
        self.assertIn(f"{cursor}: {rows[cursor-1]}", next_page)

    def test_char_page_reads_one_pass_and_keeps_crlf_multibyte_boundaries(self):
        path = self.root / "chars.txt"
        text = "a" * 65535 + "😀\r\n中文" + "b" * 5000
        path.write_bytes(text.encode())
        cache = FileStateCache()
        original = open
        opened = []
        def counted(name, *args, **kwargs):
            if os.path.normcase(os.fspath(name)) == os.path.normcase(str(path)):
                opened.append(name)
            return original(name, *args, **kwargs)
        with patch("builtins.open", counted):
            snapshot, page, more = cache.char_page(path, 65534, 6)
        self.assertEqual(page, text[65534:65540])
        self.assertTrue(more)
        self.assertEqual(snapshot, cache.snapshot(path))
        self.assertEqual(len(opened), 1)
        self.assertEqual(cache.char_page(path, len(text), 8)[1:], ("", False))
        with self.assertRaisesRegex(ValueError, "beyond"):
            cache.char_page(path, len(text) + 1, 8)

    def test_negative_search_evidence_is_scoped_to_actual_question(self):
        for name, negative in (("grep_tool", "No matches found."),
                               ("glob_tool", "Directory is empty or no files matched the layout constraints.")):
            def probe(pattern):
                return observation_fields(None, name, {"path": ".", "pattern": pattern}, negative, "ok")
            self.assertNotEqual(probe("A"), probe("B"))
            self.assertEqual(probe("A"), probe("A"))

    async def test_grep_file_and_count_pagination_is_stable_across_worker_order(self):
        for mode in ("count", "files_with_matches"):
            process = SimpleNamespace(returncode=0, communicate=AsyncMock(side_effect=[
                (b"b\na\nc\n", b""), (b"c\nb\na\n", b"")]))
            with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=process)):
                pages = [await GrepTool().execute("proof", path=str(self.root), output_mode=mode, offset=i, head_limit=2)
                         for i in (0, 2)]
            self.assertEqual(pages[0].splitlines()[:2] + pages[1].splitlines(), ["a", "b", "c"])

    async def test_search_process_errors_and_bad_images_have_engine_error_marker(self):
        process = SimpleNamespace(returncode=2, communicate=AsyncMock(return_value=(b"", b"bad pattern")))
        with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=process)):
            out = await GrepTool().execute("(", path=str(self.root))
        self.assertTrue(out.startswith("Error:"), out)
        self.assertIn("bad pattern", out)
        with patch("asyncio.create_subprocess_exec", AsyncMock(side_effect=PermissionError("denied"))):
            out = await GrepTool().execute("x", path=str(self.root))
        self.assertTrue(out.startswith("Error:"), out)
        image = self.root / "broken.png"
        image.write_bytes(b"not an image")
        reader = FileReadTool()
        reader.context = {"model_input_modalities": ["image", "text"]}
        out = await reader.execute(str(image))
        self.assertTrue(out.startswith("Error:"), out)

    async def test_refused_id_reuse_cannot_be_mistaken_for_observed_evidence(self):
        row = {"tool_use_id": "shared", "user_turn_id": "task", "observation_digest": "seen",
               "tool_name": "file_read_tool"}
        engine = SimpleNamespace(tool_context={}, agent_depth=0, recent_tool_activity=[row],
                                 _emit_stream_event=AsyncMock())
        state = {}
        await observe(engine, [{"tool_use_id": "shared"}], state, turn=1)
        await observe(engine, [{"tool_use_id": "shared", "_not_executed": True, "is_error": True}], state, turn=2)
        engine._emit_stream_event.assert_not_awaited()

    async def test_grep_repeated_cancel_finishes_draining(self):
        started, killing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def communicate():
            started.set()
            await release.wait()
            return b"", b""
        child = SimpleNamespace(communicate=communicate, wait=AsyncMock(), kill=Mock(side_effect=killing.set), returncode=None)
        with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=child)):
            task = asyncio.create_task(GrepTool().execute("proof", path=str(self.root)))
            await asyncio.wait_for(started.wait(), 2)
            task.cancel()
            await asyncio.wait_for(killing.wait(), 2)
            task.cancel()
            await asyncio.sleep(0)
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
        child.wait.assert_awaited_once()
