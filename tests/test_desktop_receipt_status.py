"""Tool outcome remains independent of displayed text, delivery, and legacy flags."""
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from xuloom.desktop.activity import transcript_activity
from xuloom.desktop.turns import TurnRecorder, conversation_history
from xuloom.features.agent_history import events
from xuloom.features.session_summary import project_summary, record_receipt


def exchange(owner, **receipt):
    return [
        {"role": "assistant", "_uuid": owner, "content": [
            {"type": "tool_use", "id": "shared", "name": "fixture", "input": {"owner": owner}}]},
        {"role": "user", "_source_assistant_uuid": owner, "content": [
            {"type": "tool_result", "tool_use_id": "shared", "content": "Error: literal log", **receipt}]}]


class DesktopReceiptTests(TestCase):
    def test_delivery_and_execution_are_independent_on_live_and_saved_views(self):
        for outcome, expected in (("success", "completed"), ("not_executed", "error"), ("failed", "error"),
                                  ("uncertain", "uncertain"), ("cancelled", "cancelled"),
                                  ("interrupted", "interrupted"), ("running", "background")):
            with self.subTest(outcome=outcome):
                fields = dict(execution_status=outcome, delivery_status="failed",
                              execution_started=outcome != "not_executed", error_code="artifact_delivery_failure")
                messages = exchange("a", is_error=outcome == "success", **fields)
                recorder = TurnRecorder()
                recorder.accept(messages[1]["content"][0])
                recorder.accept({"type": "turn_finished"})
                history = list(events("native", None, {"messages": messages}, None))
                for row in (history[-1], transcript_activity(messages)[0], recorder.record["steps"][0]["tool"]):
                    self.assertEqual(row["status"], expected)
                    for key, value in fields.items():
                        self.assertEqual(row[key], value)

    def test_reused_id_stays_with_own_assistant_and_wrong_link_cannot_replace_it(self):
        first = exchange("a", execution_status="success")
        second = exchange("b", execution_status="failed", is_error=True)
        wrong = exchange("a", execution_status="success")[-1]
        messages = first + second + [wrong]
        tools = transcript_activity(messages)
        self.assertEqual([r["status"] for r in tools], ["completed", "error"])
        self.assertEqual(len({r["id"] for r in tools}), 2)
        trace = conversation_history(messages)[0]["trace"]
        self.assertEqual([step["tool"]["input"]["owner"] for step in trace["steps"]], ["a", "b"])
        self.assertEqual(transcript_activity(first + second[:1] + [wrong])[-1]["status"], "interrupted")

    def test_execution_counts_ignore_delivery_failure_and_reused_ids(self):
        messages = (exchange("a", execution_status="success", delivery_status="failed", is_error=True)
                    + exchange("b", execution_status="failed", is_error=False)
                    + exchange("c", execution_status="running") + [exchange("a", is_error=True)[-1]])
        refs = {}
        for status in ("success", "failed", "running"):
            record_receipt(refs, turn_id="host", agent_id="main", tool_name="fixture", tool_use_id="shared",
                           result=None, status=status)
        for raw in (messages, {"metadata": {"artifacts": {"references": refs}}}):
            self.assertEqual(project_summary(raw, ".")["tools"], [{"name": "fixture", "count": 3, "errors": 1}])

    def test_reused_live_call_gets_a_new_step(self):
        turn = TurnRecorder()
        for owner in ("a", "b"):
            turn.accept({"type": "tool_started", "tool_use_id": "shared", "input": {"owner": owner}})
            turn.accept({"type": "tool_result", "tool_use_id": "shared", "result": owner})
        self.assertEqual([step["tool"]["result"] for step in turn.record["steps"]], ["a", "b"])

    def test_legacy_receipt_without_status_uses_old_flag_only(self):
        self.assertEqual(transcript_activity(exchange("a", is_error=False))[0]["status"], "completed")
        self.assertEqual(transcript_activity(exchange("a", is_error=True))[0]["status"], "error")


class MediaReceiptTests(IsolatedAsyncioTestCase):
    async def test_media_status_exposes_uncertainty_and_delivery_failure(self):
        from xuloom.media.cli import dispatch
        engine = SimpleNamespace(aclose=AsyncMock())
        args = SimpleNamespace(action="status", job_id="one", wait_ms=0)
        for execution, delivery, reason in (("uncertain", "failed", "uncertain"),
                                             ("success", "failed", "delivery_failed"),
                                             ("success", "filtered", "delivery_filtered"),
                                             ("running", "delivered", "running")):
            receipt = dict(execution_status=execution, execution_started=True,
                           is_error=delivery != "delivered", delivery_status=delivery)
            with patch("xuloom.cli.open_engine", AsyncMock(return_value=engine)), patch(
                    "xuloom.media.plugin.run_control", AsyncMock(return_value=(receipt, {"phase": "active"}))):
                result = await dispatch(args, AsyncMock())
            self.assertEqual(result["ok"], reason == "running")
            self.assertEqual(result["reason"], reason)
            self.assertEqual(result["execution_status"], execution)
            self.assertEqual(result["delivery_status"], delivery)
