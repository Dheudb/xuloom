"""Offline result contracts: execution and delivery are independent."""
import asyncio
import base64
import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from xuloom import tool
from tests.test_model_adapters import AdapterFixture


class ResultWireTests(AdapterFixture):
    async def test_display_text_never_controls_execution(self):
        @tool(read_only=True)
        def logs(size: int):
            """Return a log verbatim."""
            return "Error: ".ljust(size, "x")

        async with self.engine(extra_tools=(logs,)) as engine:
            for size in (5000, 5001):
                with self.subTest(size=size):
                    result = await engine._execute_tool_wrapper(
                        {"id": str(size), "name": "logs", "input": {"size": size}}, lambda _: None)
                    self.assertFalse(result["is_error"])
                    self.assertIn("Error:", result["content"])

    async def test_short_engine_delivery_does_not_build_tool_vocabulary(self):
        from xuloom.core.tool_catalog import visible
        from xuloom.core.tool_execution import _deliver

        async with self.engine() as engine:
            engine.tool_context.pop("_wire_tools", None)
            with patch("xuloom.core.tool_names.visible", wraps=visible) as calculate:
                delivery, cancelled = await _deliver(engine, "short result", "fixture", {}, None, True)
        self.assertFalse(cancelled)
        self.assertIsNone(delivery.delivery_error)
        self.assertIn("short result", delivery.text)
        self.assertEqual(calculate.call_count, 0)

    async def test_explicit_old_envelope_survives_function_tool(self):
        @tool(read_only=True)
        async def probe():
            """Produce an explicit failure."""
            return {"ok": False, "is_error": True, "content": "x" * 6000, "metadata": {"code": "fixture"}}

        async with self.engine(extra_tools=(probe,)) as engine:
            result = await engine._execute_tool_wrapper({"id": "a", "name": "probe", "input": {}}, lambda _: None)
            self.assertTrue(result["is_error"])
            self.assertIn("fixture", result["content"])
            self.assertIn("content_spilled", result["content"])

    async def test_business_json_is_data_even_with_status_names(self):
        data = {"ok": False, "is_error": True, "error": "not paid", "status": "closed"}
        @tool(read_only=True)
        def invoice():
            """Return a business record."""
            return data

        async with self.engine(extra_tools=(invoice,)) as engine:
            result = await engine._execute_tool_wrapper({"id": "a", "name": "invoice", "input": {}}, lambda _: None)
            self.assertFalse(result["is_error"])
            self.assertEqual(json.loads(result["content"]), data)

    async def test_public_result_and_business_json_with_all_four_reserved_fields(self):
        from xuloom import ToolResult

        @tool(read_only=True)
        async def dispatch(mode: str):
            """Return explicit data or an explicit failure."""
            if mode == "business":
                return ToolResult.success({"ok": False, "is_error": True, "content": "customer", "metadata": {}})
            return ToolResult.failure("x" * 7000, error_code="exhausted", metadata={"jobs": 3})

        async with self.engine(extra_tools=(dispatch,)) as engine:
            for mode in ("business", "fail"):
                result = await engine._execute_tool_wrapper({"id": mode, "name": "dispatch", "input": {"mode": mode}}, lambda _: None)
                self.assertEqual(result["is_error"], mode == "fail")
                self.assertEqual(result["execution_status"], "failed" if mode == "fail" else "success")
                if mode == "fail":
                    self.assertEqual(result["error_code"], "exhausted")
                    self.assertEqual(result["metadata"]["jobs"], 3)
                    self.assertIn("content_spilled", result["content"])
                else:
                    self.assertIn('"content": "customer"', result["content"])

    async def test_encoding_failure_does_not_turn_a_finished_action_into_an_unknown_operation(self):
        calls = []
        @tool
        def submit():
            """Submit once and return an invalid circular reference."""
            calls.append(1)
            data = []
            data.append(data)
            return data

        async with self.engine(extra_tools=(submit,)) as engine:
            engine.permission_manager.approval_policy.set_mode("full")
            result = await engine._execute_tool_wrapper({"id": "bad", "name": "submit", "input": {}}, lambda _: None)
            self.assertEqual(calls, [1])
            self.assertTrue(result["is_error"])
            self.assertEqual(result["execution_status"], "success")
            self.assertEqual(result["delivery_status"], "failed")
            self.assertIn("do not repeat", result["content"].lower())


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    async def send(self, raw, *, inputs=None, name="fixture", **options):
        from xuloom.context.tool_results import deliver_tool_result
        return await deliver_tool_result(raw, tool_name=name, inputs=inputs, artifact_dir=str(self.directory),
                                         media_dir=self.directory, **options)

    def picture(self):
        buffer = io.BytesIO()
        Image.new("RGB", (5, 2)).save(buffer, "PNG")
        return {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                "data": base64.b64encode(buffer.getvalue()).decode("ascii")}}

    async def test_lazy_reader_is_used_only_for_spilled_results_on_owner_loop(self):
        calls = []

        def reader():
            calls.append(threading.get_ident())
            return "ReadAlias"

        short = await self.send("short", reader=reader)
        self.assertIn("short", short.text)
        self.assertEqual(calls, [])

        large = await self.send("x" * 6000, reader=reader)
        self.assertEqual(calls, [threading.get_ident()])
        self.assertIn("ReadAlias", large.text)

    async def test_archive_is_off_loop_and_registration_is_on_owner_loop(self):
        from xuloom.core.storage import atomic_text
        from xuloom.tools.result import ToolResult
        writer = []
        records = []
        def archive(*args):
            writer.append(threading.get_ident())
            atomic_text(*args)
        def register(**record):
            records.append((threading.get_ident(), record))

        with patch("xuloom.core.storage.atomic_text", side_effect=archive):
            raw = ToolResult.failure("Error: " + "x" * 5001 + "TAIL", error_code="fixture")
            delivery = await self.send(raw, spill_recorder=register)
        self.assertEqual(delivery.result.execution_status, "failed")
        self.assertEqual(delivery.result.delivery_status, "delivered")
        self.assertEqual(delivery.result.error_code, "fixture")
        self.assertEqual(len(writer), 1)
        self.assertNotEqual(writer[0], threading.get_ident())
        self.assertEqual(records[0][0], threading.get_ident())
        self.assertEqual(Path(records[0][1]["file_path"]).read_text(encoding="utf8"), raw.content)
        self.assertNotIn("TAIL", delivery.text)
        self.assertIn("Status: error", delivery.text)

    async def test_archive_failure_does_not_erase_original_status_or_text(self):
        from xuloom.tools.result import ToolResult
        text = "x" * 6000 + "TAIL"
        with patch("xuloom.core.storage.atomic_text", side_effect=OSError("sensitive disk location")):
            for raw in (ToolResult.success(text), ToolResult.failure(text)):
                delivered = await self.send(raw)
                self.assertEqual(delivered.result.execution_status, raw.execution_status)
                self.assertEqual(delivered.result.delivery_status, "failed")
                self.assertEqual(delivered.delivery_error, "artifact_delivery_failure")
                self.assertIn("TAIL", delivered.text)
                self.assertNotIn("sensitive disk location", delivered.text)

    async def test_native_media_filter_does_not_change_execution(self):
        from xuloom.tools.result import ToolResult
        original = ToolResult.success([{"type": "text", "text": "Error: sample text"}, self.picture()])
        filtered = await self.send(original, inputs=["text"])
        self.assertEqual(filtered.result.execution_status, "success")
        self.assertEqual(filtered.result.delivery_status, "filtered")
        self.assertNotIn("base64", repr(filtered.raw))
        self.assertNotIn("base64", repr(filtered.native_content))
        self.assertTrue(filtered.result.is_error)
        self.assertIn("Error: sample text", filtered.text)
        unfiltered = await self.send(original, inputs=["text", "image"])
        self.assertFalse(unfiltered.result.is_error)
        self.assertEqual(unfiltered.media[0]["width"], 5)

    async def test_native_media_decoded_once_off_loop_and_kept_in_order(self):
        picture = self.picture()
        writers = []
        from xuloom.context.tool_media import atomic_bytes
        def record(*args):
            writers.append(threading.get_ident())
            atomic_bytes(*args)

        with patch("xuloom.context.tool_media.atomic_bytes", side_effect=record):
            value = await self.send([picture, {"type": "text", "text": "Error: sample"}, picture])
        self.assertFalse(value.result.is_error)
        self.assertEqual(len(writers), 1)
        self.assertNotEqual(writers[0], threading.get_ident())
        self.assertEqual(len(value.media), 2)
        self.assertEqual(value.media[0]["id"], value.media[1]["id"])
        self.assertEqual(value.native_content[1]["type"], "text")

    async def test_legacy_command_and_block_errors_keep_diagnostics(self):
        from xuloom.tools.result import ToolErrorBlocks, ToolErrorText
        native = await self.send(ToolErrorBlocks([{"type": "text", "text": "fixture"}], error_code="fixture"))
        self.assertTrue(native.result.is_error)
        self.assertEqual(native.result.error_code, "fixture")
        raw = json.dumps({"status": "error", "process_status": "completed", "id": "job", "log": "x" * 8000,
                          "stderr": {"text": "tail-marker"}})
        issue = await self.send(ToolErrorText(raw, delivery_status="failed", execution_status="success",
                                             error_code="output_page_unavailable"), name="command_tool")
        self.assertEqual(issue.result.execution_status, "success")
        self.assertTrue(issue.result.is_error)
        self.assertEqual(issue.command_receipt["id"], "job")
        self.assertIn("tail-marker", issue.text)
        self.assertIn("output_page_unavailable", issue.text)

    async def test_cancellation_does_not_release_slot_before_settlement(self):
        loop = asyncio.get_running_loop()
        ready = asyncio.Event()
        finish = threading.Event()
        completed = []
        def slow(*args):
            loop.call_soon_threadsafe(ready.set)
            if finish.wait(5):
                completed.append(True)
        with patch("xuloom.core.storage.atomic_text", side_effect=slow):
            task = asyncio.create_task(self.send("x" * 6000))
            try:
                await asyncio.wait_for(ready.wait(), 4)
                task.cancel()
                await asyncio.sleep(0)
                task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(task.done())
            finally:
                finish.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(completed, [True])

    async def test_invalid_metadata_or_tracking_does_not_reclassify_execution(self):
        from xuloom.tools.result import ToolResult
        raw = ToolResult.success("saved", metadata={"unsupported": threading.Lock()})
        value = await self.send(raw)
        self.assertEqual(value.result.execution_status, "success")
        self.assertEqual(value.result.delivery_status, "failed")
        self.assertEqual(value.delivery_error, "artifact_delivery_failure")
        self.assertNotIn("unsupported", value.result.metadata)
        self.assertIn("do not repeat", value.text)
        self.assertIn("saved", value.text)

        def faulty_tracker(**record):
            raise RuntimeError("not for model")

        issue = await self.send("x" * 5500 + "tail", spill_recorder=faulty_tracker)
        self.assertEqual(issue.result.execution_status, "success")
        self.assertEqual(issue.result.delivery_status, "failed")
        self.assertIn("Reference path:", issue.text)
        self.assertNotIn("not for model", issue.text)
        self.assertIn("do not repeat", issue.text)
        self.assertTrue(next(self.directory.glob("*.txt")).read_text().endswith("tail"))

    async def test_scope_of_legacy_envelopes_and_markers(self):
        from xuloom.tools.result import ToolErrorText
        for raw in ("Error: example", "Status: error", "Permission denied", "Tool Exception Caught"):
            self.assertFalse((await self.send(raw)).result.is_error)
        failed = await self.send(ToolErrorText("plain" * 1200, error_code="fixture"))
        self.assertEqual(failed.result.execution_status, "failed")
        self.assertIn("Status: error", failed.text)
        old = {"ok": False, "is_error": True, "content": "Could not transmit a receipt",
               "metadata": {"execution_status": "success", "delivery_status": "failed"}}
        delivered = await self.send(old)
        self.assertTrue(delivered.result.is_error)
        self.assertEqual(delivered.result.execution_status, "success")
        self.assertEqual(delivered.result.delivery_status, "failed")

    async def test_only_two_media_workers_can_be_active_on_the_loop(self):
        from xuloom.context.tool_media import archive_images
        running = peak = 0
        barrier = threading.Event()
        entered = asyncio.Event()
        lock = threading.Lock()
        loop = asyncio.get_running_loop()

        def blocked(*args, **kwargs):
            nonlocal running, peak
            with lock:
                running += 1
                peak = max(peak, running)
                if running >= 2:
                    loop.call_soon_threadsafe(entered.set)
            try:
                barrier.wait(5)
                return archive_images(*args, **kwargs)
            finally:
                with lock:
                    running -= 1

        with patch("xuloom.context.tool_media.archive_images", side_effect=blocked):
            tasks = [asyncio.create_task(self.send([self.picture()])) for _ in range(8)]
            try:
                await asyncio.wait_for(entered.wait(), 4)
                await asyncio.sleep(.03)
            finally:
                barrier.set()
            await asyncio.gather(*tasks)
        self.assertEqual(peak, 2)
        self.assertEqual(running, 0)
