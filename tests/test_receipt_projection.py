"""Cache invalidation and repeated ID tests for the model-only receipt view."""
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from xuloom.core.messages import create_assistant_message, create_tool_result_message
from xuloom.features.content_replacement import ContentReplacementManager


def exchange(index, identity="shared"):
    owner = f"assistant-{index}"
    call = create_assistant_message([{"type": "tool_use", "id": identity, "name": "inspect",
                                     "input": {"nested": [index]}}], msg_uuid=owner)
    call["_openai_reasoning"] = {"content": "reasoning-" + str(index)}
    receipt = create_tool_result_message([{"type": "tool_result", "tool_use_id": identity,
                                           "content": f"evidence {index} " * 500, "is_error": index == 0}],
                                         source_assistant_uuid=owner)
    return [call, receipt]


class ReceiptProjectionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.manager = ContentReplacementManager(folder.name, "first")

    def test_reused_ids_only_archive_their_own_completed_batch(self):
        messages = sum((exchange(n) for n in range(6)), [])
        original = copy.deepcopy(messages)
        view = self.manager.project_history(messages, 1)
        self.assertEqual(len(self.manager.registry), 4)
        self.assertEqual(view[-4:], original[-4:])
        for i in range(4):
            self.assertNotIn("_openai_reasoning", view[2*i])
            note = view[2*i + 1]["content"][0]["content"]
            path = next(name for name in self.manager.registry if name in note)
            saved = json.loads(Path(path).read_text(encoding="utf8"))
            self.assertEqual(saved["tool_use"], original[2*i]["content"][0])
            self.assertEqual(saved["tool_result"], original[2*i + 1]["content"][0])
            self.assertEqual(saved["reasoning_content"], f"reasoning-{i}")
        view[0]["content"][0]["input"]["nested"].clear()
        self.manager.enforce_budget(view, 2500)
        self.assertEqual(messages, original)

    def test_foreign_result_link_and_ambiguous_batch_are_left_intact(self):
        messages = sum((exchange(n, str(n)) for n in range(6)), [])
        messages[1]["_source_assistant_uuid"] = "different"
        messages[2]["content"].append(copy.deepcopy(messages[2]["content"][0]))
        self.assertEqual(self.manager.project_history(messages, 1)[:4], messages[:4])

    def test_unchanged_payloads_are_not_serialized_or_registered_again(self):
        messages = sum((exchange(n, str(n)) for n in range(7)), [])
        first = self.manager.project_history(messages, 1)
        before = self.manager.export_state()
        with patch("xuloom.context.tool_history.json.dumps", wraps=json.dumps) as encode, \
             patch.object(self.manager, "register_spill", side_effect=AssertionError("already registered")):
            second = self.manager.project_history(messages, 1)
            self.assertEqual([c for c in encode.call_args_list if "tool_use" in c.args[0]], [])
        self.assertEqual(second, first)
        self.assertEqual(before, self.manager.export_state())
        messages[0]["content"][0]["input"]["nested"][0] = False  # False equals 0 under loose equality.
        messages[3]["content"][0]["content"] = "changed" * 1000
        changed = self.manager.project_history(messages, 1)
        self.assertNotEqual(changed[1], first[1])
        self.assertNotEqual(changed[3], first[3])
        self.assertEqual(changed[4:], first[4:])
        path = next(name for name in self.manager.registry if name in changed[1]["content"][0]["content"])
        stat = Path(path).stat()
        Path(path).write_bytes(b"x" * stat.st_size)
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.assertEqual(self.manager.project_history(messages, 1, persist=False)[:2], messages[:2])

    def test_result_previews_do_not_replace_later_turns_or_trust_broken_archives(self):
        messages = exchange(0)
        preview = copy.deepcopy(messages)
        self.assertEqual(self.manager.enforce_budget(preview, 2500), 1)
        newer = exchange(1)
        view = self.manager.project_history(messages + newer)
        self.assertEqual(view, preview + newer)
        self.manager.enforce_budget(view, 2500)
        self.assertIn("evidence 1", view[-1]["content"][0]["content"])
        restored = ContentReplacementManager(self.manager.base_dir, "first")
        restored.load_state(self.manager.export_state())
        self.assertEqual(restored.project_history(messages + newer), view)
        for path in restored.registry:
            Path(path).write_text("broken")
        self.assertEqual(restored.project_history(messages + newer), messages + newer)

    def test_session_switch_and_old_id_only_preview_cannot_claim_new_output(self):
        messages = exchange(1)
        self.manager.enforce_budget(copy.deepcopy(messages), 2500)
        old = self.manager.export_state()
        self.manager.set_session("second")
        self.assertEqual(self.manager.project_history(messages), messages)
        self.assertEqual(self.manager.registry, {})
        old["session_id"] = "second"
        old["replacements"] = {"shared": "unknown old receipt"}
        self.manager.load_state(old)
        self.assertEqual(self.manager.project_history(messages), messages)


class AsyncReceiptProjectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_yields_while_archiving_and_preserves_concurrent_spills(self):
        import asyncio
        import threading
        from xuloom.core.storage import atomic_text
        with tempfile.TemporaryDirectory() as folder:
            manager = ContentReplacementManager(folder, "first")
            messages = sum((exchange(i) for i in range(40)), [])
            loop = asyncio.get_running_loop()
            started, resume = asyncio.Event(), threading.Event()
            def write(*args, **kwargs):
                loop.call_soon_threadsafe(started.set)
                self.assertTrue(resume.wait(5))
                return atomic_text(*args, **kwargs)

            with patch("xuloom.core.storage.atomic_text", write):
                job = asyncio.create_task(manager.project_history_async(messages, 1, context={}))
                try:
                    await asyncio.wait_for(started.wait(), 3)
                    manager.register_spill(file_path=folder, tool_name="other")
                    self.assertEqual(len(manager.export_state()["registry"]), 1)
                finally:
                    resume.set()
                view = await job
            self.assertNotEqual(view, messages)
            self.assertEqual(len(manager.registry), 39)
            self.assertEqual(manager.registry[folder]["tool_name"], "other")

    async def test_cancelled_projection_does_not_publish_or_outlive_tracked_work(self):
        import asyncio
        import threading
        from xuloom.core.storage import atomic_text
        with tempfile.TemporaryDirectory() as folder:
            manager = ContentReplacementManager(folder, "first")
            messages = sum((exchange(i) for i in range(40)), [])
            loop = asyncio.get_running_loop()
            started, resume = asyncio.Event(), threading.Event()
            def write(*args, **kwargs):
                loop.call_soon_threadsafe(started.set)
                self.assertTrue(resume.wait(5))
                return atomic_text(*args, **kwargs)

            jobs = {}
            with patch("xuloom.core.storage.atomic_text", write):
                job = asyncio.create_task(manager.project_history_async(messages, 1, context={"sync_tool_jobs": jobs}))
                try:
                    await asyncio.wait_for(started.wait(), 3)
                    job.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await job
                    self.assertEqual(len(jobs), 1)
                finally:
                    resume.set()
                    await asyncio.gather(*jobs, return_exceptions=True)
            self.assertEqual(manager.registry, {})
            self.assertEqual(manager._exchange_cache, {})
            self.assertLessEqual(len(list(Path(folder).rglob("tool-history-*"))), 1)
