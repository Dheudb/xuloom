"""Durable tool evidence must survive returning mutable results to the caller."""
import copy
import json
from unittest.mock import patch

from tests.test_model_adapters import AdapterFixture
from xuloom.core.messages import create_assistant_message, create_user_message
from xuloom.core.tool_execution import restore_tool_activity, tool_identity


def read_call(key):
    return {"type": "tool_use", "id": key, "name": "file_read_tool", "input": {"file_path": "a.txt"}}


class ReceiptTests(AdapterFixture):
    async def test_changed_return_value_cannot_corrupt_previous_receipt(self):
        async with self.engine() as engine:
            engine.messages.append(create_user_message("same id"))
            with patch.object(engine.available_tools["file_read_tool"], "execute", return_value="first") as execute:
                result = await engine._execute_tool_wrapper(read_call("same"), lambda _: None)
                initial = copy.deepcopy(result)
                result["content"] = "wrong"
                restored = await engine._execute_tool_wrapper(read_call("same"), lambda _: None)
                self.assertTrue(restored.pop("_cached"))
                self.assertEqual(restored, initial)
                self.assertEqual(execute.call_count, 1)

    async def test_restore_never_attaches_a_mismatched_nested_result(self):
        async with self.engine() as engine:
            engine.messages[:] = [create_user_message("read"), create_assistant_message([read_call("first")])]
            owner, digest = tool_identity(engine, "file_read_tool", {"file_path": "a.txt"})
            row = {"tool_use_id": "first", "user_turn_id": owner, "input_digest": digest,
                   "tool_result": {"type": "tool_result", "tool_use_id": "second", "content": "FOREIGN_OUTPUT"}}
            restore_tool_activity(engine, {"tool_activity": {"recent": [row]}})
            self.assertNotIn("FOREIGN_OUTPUT", json.dumps(engine.messages))
            with patch.object(engine.available_tools["file_read_tool"], "execute") as tool:
                result = await engine._execute_tool_wrapper(read_call("first"), lambda _: None)
                self.assertTrue(result["is_error"])
                self.assertTrue(result["_not_executed"])
                tool.assert_not_called()

    async def test_recovery_records_side_effect_uncertainty_separately_from_prepare(self):
        async with self.engine() as engine:
            for phase, read_only, status in (("preparing", False, "not_executed"), ("executing", False, "uncertain"),
                                             ("executing", True, "interrupted")):
                engine.messages[:] = [create_user_message("read"), create_assistant_message([read_call("key")])]
                row = {"phase": phase, "read_only": read_only, "tool_use_id": "key"}
                restore_tool_activity(engine, {"tool_activity": {"in_progress": {"key": row}}})
                result = engine.messages[2]["content"][0]
                self.assertTrue(result["is_error"])
                self.assertEqual(result["execution_status"], status)
                self.assertEqual(result["execution_started"], phase == "executing")

    async def test_snapshot_reuses_only_unchanged_rows_in_the_current_owner(self):
        from xuloom.core.receipt_store import ReceiptList
        async with self.engine() as engine:
            freeze = engine.session_manager._make_json_safe
            items = ReceiptList()
            previous = []
            for i in range(1000):
                key = str(i)
                raw = {"user_turn_id": "owner", "tool_use_id": key,
                       "tool_result": {"tool_use_id": key, "content": [{"value": i, "media": ["proof"]}]}}
                items = items.record(raw, 3)
                saved = freeze(items)
                self.assertEqual(len(saved), i + 1)
                if previous:
                    self.assertIs(saved[1], previous[0])
                previous = saved

            raw["tool_result"]["content"][0]["media"][0] = "external"
            self.assertEqual(items[0]["tool_result"]["content"][0]["media"], ["proof"])
            self.assertIs(items.lookup("owner", "0"), items[-1])
            self.assertIsNone(items.lookup("other", "0"))
            items[-1]["tool_result"]["content"][0]["value"] = False
            items[1]["tool_result"]["content"][0]["media"].append("changed")
            items[0].update(tool_use_id="new")
            self.assertIsNone(items.lookup("owner", "999"))
            self.assertIs(items.lookup("owner", "new"), items[0])
            changed = freeze(items)
            self.assertIs(type(saved[-1]["tool_result"]["content"][0]["value"]), int)
            self.assertIs(changed[-1]["tool_result"]["content"][0]["value"], False)
            self.assertEqual(changed[1]["tool_result"]["content"][0]["media"], ["proof", "changed"])
            self.assertEqual(saved[1]["tool_result"]["content"][0]["media"], ["proof"])
            self.assertEqual(json.loads(json.dumps(items)), changed)

            next_turn = items.record({"tool_use_id": "new", "user_turn_id": "other",
                                      "tool_result": {"content": "distinct"}}, 3)
            self.assertEqual(len(next_turn), 4)
            self.assertIs(next_turn.lookup("owner", "new"), next_turn[1])
            self.assertIs(next_turn.lookup("other", "new"), next_turn[0])
            next_turn.clear()
            self.assertIsNone(next_turn.lookup("other", "new"))
            self.assertEqual(freeze(next_turn), [])
            self.assertEqual(len(items), 1000)

    async def test_copy_keeps_lookup_ownership_local(self):
        from xuloom.core.receipt_store import ReceiptList
        items = ReceiptList([{"user_turn_id": "a", "tool_use_id": "key", "tool_result": {"content": ["x"]}}])
        for duplicate in (copy.copy(items), copy.deepcopy(items)):
            self.assertIs(duplicate.lookup("a", "key"), duplicate[0])
            duplicate[0]["tool_use_id"] = "changed"
            self.assertIsNone(duplicate.lookup("a", "key"))
            self.assertIs(items.lookup("a", "key"), items[0])
            self.assertEqual(items[0]["tool_use_id"], "key")
        self.assertIs(type(copy.copy(items[0])), dict)
        self.assertIs(type(copy.copy(items[0]["tool_result"]["content"])), list)

    async def test_same_turn_rollback_discards_only_new_and_retired_rows(self):
        from xuloom.core.tool_execution import _ReceiptStage, _stage_result
        async with self.engine() as engine:
            def row(key):
                return {"tool_name": "read", "tool_use_id": key, "user_turn_id": "a",
                        "status": "ok", "tool_result": {"content": key}}

            engine.recent_tool_activity[:] = [row("first"), row("old")]
            stage = _ReceiptStage(engine, [row("next")])
            _stage_result(engine, row("next"), "next")
            engine.recent_tool_activity.append(row("retired"))
            engine.session_manager._make_json_safe(engine.recent_tool_activity)
            stage.rollback(engine)
            self.assertEqual(engine.recent_tool_activity, [row("first"), row("old")])
            self.assertIsNone(engine.recent_tool_activity.lookup("a", "next"))
            self.assertIs(engine.recent_tool_activity.lookup("a", "first"), engine.recent_tool_activity[0])
            self.assertIs(engine.tool_context["recent_tool_activity"], engine.recent_tool_activity)

    async def test_delayed_explicit_result_still_belongs_to_original_call(self):
        from xuloom.core.messages import create_tool_result_message
        async with self.engine() as engine:
            call = create_assistant_message([read_call("a")])
            result = {"type": "tool_result", "tool_use_id": "a", "content": "done"}
            engine.messages[:] = [create_user_message("batch"), call, create_assistant_message("interleaved"),
                create_tool_result_message([result], source_assistant_uuid=call["_uuid"])]
            owner, digest = tool_identity(engine, "file_read_tool", {"file_path": "a.txt"})
            row = {"tool_use_id": "a", "tool_result": result, "user_turn_id": owner, "input_digest": digest}
            restore_tool_activity(engine, {"tool_activity": {"recent": [row]}})
            self.assertEqual(len([m for m in engine.messages if m.get("_is_tool_result")]), 1)

    async def test_restore_preserves_split_results_and_shares_large_text_only(self):
        from xuloom.core.messages import create_tool_result_message
        async with self.engine() as engine:
            call = create_assistant_message([read_call("a"), read_call("b")])
            first = {"type": "tool_result", "tool_use_id": "a", "content": "first" * 2000}
            second = {"type": "tool_result", "tool_use_id": "b", "content": "second"}
            engine.messages[:] = [create_user_message("batch"), call,
                create_tool_result_message([first], source_assistant_uuid=call["_uuid"]),
                create_tool_result_message([second], source_assistant_uuid=call["_uuid"])]
            owner, digest = tool_identity(engine, "file_read_tool", {"file_path": "a.txt"})
            rows = [{"tool_use_id": result["tool_use_id"], "tool_result": json.loads(json.dumps(result)),
                     "user_turn_id": owner, "input_digest": digest} for result in (first, second)]
            restore_tool_activity(engine, {"tool_activity": {"recent": rows}})
            self.assertEqual([b["tool_use_id"] for m in engine.messages if m.get("_is_tool_result")
                              for b in m["content"]], ["a", "b"])
            stored = engine.recent_tool_activity[0]["tool_result"]
            self.assertIsNot(stored, first)
            self.assertIs(stored["content"], first["content"])
