"""Offline checks for tool ownership, parallel execution and recovery."""
import asyncio
from unittest.mock import patch

from tests.test_model_adapters import AdapterFixture
from xuloom.core.messages import create_assistant_message, create_tool_result_message, create_user_message
from xuloom.core.run_result import PersistenceError
from xuloom.core.tool_execution import restore_tool_activity, tool_identity


def read_call(identity, path):
    return {'type': 'tool_use', 'id': identity, 'name': 'file_read_tool', 'input': {'file_path': path}}


class ToolBoundaryTests(AdapterFixture):
    async def test_failure_before_execution_leaves_no_uncertain_effect(self):
        async with self.engine() as engine:
            engine.messages.append(create_user_message('save once'))
            block = {'type': 'tool_use', 'id': 'not-run', 'name': 'file_write_tool',
                     'input': {'file_path': 'not-run.txt', 'content': 'no'}}
            with patch.object(engine, 'persist_session_state', return_value=False):
                with self.assertRaises(PersistenceError):
                    await engine._execute_tool_wrapper(block, lambda _: None)
            self.assertFalse((self.root / 'work/not-run.txt').exists())
            self.assertNotIn('not-run', engine.in_progress_tools)

    async def test_parallel_batch_settles_siblings_before_returning_error(self):
        async with self.engine() as engine:
            gate, release, settled = asyncio.Event(), asyncio.Event(), asyncio.Event()
            async def execute(block, *args, **kwargs):
                if block['id'] == 'slow':
                    try:
                        gate.set()
                        await release.wait()
                    finally:
                        settled.set()
                else:
                    await gate.wait()
                    raise PersistenceError('injected write failure')
            calls = [read_call('slow', 'a'), read_call('error', 'b')]
            with patch.object(engine, '_execute_tool_wrapper', execute):
                try:
                    with self.assertRaises(PersistenceError):
                        await asyncio.wait_for(engine._execute_tool_batches(calls, lambda _: None), 3)
                    self.assertTrue(settled.is_set())
                finally:
                    release.set()
                    await asyncio.sleep(0)

    async def test_live_duplicate_id_never_invokes_another_handler(self):
        async with self.engine() as engine:
            engine.messages.append(create_user_message('read'))
            entered, release = asyncio.Event(), asyncio.Event()
            calls = []
            async def read(**kwargs):
                calls.append(kwargs)
                entered.set()
                if len(calls) == 1:
                    await release.wait()
                return 'read once'
            with patch.object(engine.available_tools['file_read_tool'], 'execute', read):
                first = asyncio.create_task(engine._execute_tool_wrapper(read_call('shared', 'a'), lambda _: None))
                try:
                    await asyncio.wait_for(entered.wait(), 3)
                    other = await engine._execute_tool_wrapper(read_call('shared', 'b'), lambda _: None)
                    self.assertTrue(other['is_error'])
                    self.assertEqual(len(calls), 1)
                    self.assertIn('shared', engine.in_progress_tools)
                finally:
                    release.set()
                    await first
                self.assertEqual(len(engine.recent_tool_activity), 1)

    async def test_reused_id_recovers_current_result_only_once(self):
        async with self.engine() as engine:
            a = create_assistant_message([read_call('same', 'a')])
            old = {'type': 'tool_result', 'tool_use_id': 'same', 'content': 'old'}
            b = create_assistant_message([read_call('same', 'b')])
            engine.messages[:] = [create_user_message('first'), a,
                create_tool_result_message([old], source_assistant_uuid=a['_uuid']), create_user_message('second'), b]
            owner, digest = tool_identity(engine, 'file_read_tool', {'file_path': 'b'})
            row = {'tool_use_id': 'same', 'user_turn_id': owner, 'input_digest': digest,
                   'tool_result': {**old, 'content': 'new'}}
            for _ in range(2):
                restore_tool_activity(engine, {'tool_activity': {'recent': [row]}})
            self.assertEqual([m['content'][0]['content'] for m in engine.messages if m.get('_is_tool_result')], ['old', 'new'])
            self.assertEqual(engine.messages[-1]['_source_assistant_uuid'], b['_uuid'])

    async def test_stale_owner_or_arguments_never_fulfil_new_call(self):
        async with self.engine() as engine:
            human = create_user_message('now')
            current = create_assistant_message([read_call('same', 'b')])
            engine.messages[:] = [human, current]
            owner, digest = tool_identity(engine, 'file_read_tool', {'file_path': 'b'})
            for bad_owner, bad_digest in [('other', digest), (owner, 'other')]:
                engine.messages[:] = [human, current]
                row = {'tool_use_id': 'same', 'user_turn_id': bad_owner, 'input_digest': bad_digest,
                       'tool_result': {'type': 'tool_result', 'tool_use_id': 'same', 'content': 'wrong'}}
                restore_tool_activity(engine, {'tool_activity': {'recent': [row]}})
                self.assertFalse(any(m.get('_is_tool_result') for m in engine.messages))

    async def test_same_recovery_checkpoint_is_not_appended_again(self):
        async with self.engine() as engine:
            row = {'tool_use_id': 'unknown', 'phase': 'executing'}
            for _ in range(3):
                restore_tool_activity(engine, {'tool_activity': {'in_progress': {'unknown': row}}})
            self.assertEqual(sum(m.get('_origin') == 'tool_recovery' for m in engine.messages), 1)
            row['tool_name'] = 'file_write_tool'
            restore_tool_activity(engine, {'tool_activity': {'in_progress': {'unknown': row}}})
            self.assertIn('file_write_tool', engine.messages[-1]['content'])

    async def test_receipt_write_failure_preserves_previous_owner(self):
        async with self.engine() as engine:
            engine.messages.append(create_user_message('new'))
            prior = {'tool_use_id': 'same', 'user_turn_id': 'previous', 'tool_result': {'content': 'saved'}}
            engine.recent_tool_activity[:] = [prior]
            with patch.object(engine, 'persist_session_state', side_effect=[True, False]):
                with self.assertRaises(PersistenceError):
                    await engine._execute_tool_wrapper(read_call('same', 'missing.txt'), lambda _: None)
            self.assertEqual(engine.recent_tool_activity, [prior])
            self.assertIs(engine.tool_context['recent_tool_activity'], engine.recent_tool_activity)

    async def test_recover_partially_saved_parallel_results_in_one_message(self):
        async with self.engine() as engine:
            group = create_assistant_message([read_call('one', 'a'), read_call('two', 'b')])
            first = {'type': 'tool_result', 'tool_use_id': 'one', 'content': 'ok'}
            saved = create_tool_result_message([first], source_assistant_uuid=group['_uuid'])
            engine.messages[:] = [create_user_message('read'), group, saved]
            row = {'tool_use_id': 'two', 'tool_result': {**first, 'tool_use_id': 'two'}}
            restore_tool_activity(engine, {'tool_activity': {'recent': [row]}})
            self.assertEqual(len(engine.messages), 3)
            self.assertEqual([r['tool_use_id'] for r in saved['content']], ['one', 'two'])

    async def test_interrupted_preparation_is_not_an_executed_tool(self):
        async with self.engine() as engine:
            engine.messages[:] = [create_user_message('read'), create_assistant_message([read_call('wait', 'b')])]
            row = {'tool_use_id': 'wait', 'phase': 'preparing'}
            restore_tool_activity(engine, {'tool_activity': {'in_progress': {'wait': row}}})
            self.assertNotIn('wait', engine.in_progress_tools)
            self.assertIn('not executed', engine.messages[-1]['content'][0]['content'])

    async def test_wire_does_not_complete_later_call_with_earlier_result(self):
        async with self.engine() as engine:
            first = create_assistant_message([read_call('shared', 'first')])
            answer = {'type': 'tool_result', 'tool_use_id': 'shared', 'content': 'old'}
            messages = [create_user_message('start'), first,
                create_tool_result_message([answer], source_assistant_uuid=first['_uuid']),
                create_user_message('another task'), create_assistant_message([read_call('shared', 'second')]),
                create_user_message('continue')]
            wire = engine._clean_roles_for_openai_api(messages, '')
            self.assertEqual(sum(len(m.get('tool_calls', [])) for m in wire), 1)
            self.assertEqual([m['content'] for m in wire if m['role'] == 'tool'], ['old'])

    async def test_wire_preserves_only_paired_siblings_after_partial_checkpoint(self):
        async with self.engine() as engine:
            calls = create_assistant_message([read_call('done', 'a'), read_call('missing', 'b')])
            answer = {'type': 'tool_result', 'tool_use_id': 'done', 'content': 'confirmed'}
            messages = [create_user_message('start'), calls,
                create_tool_result_message([answer], source_assistant_uuid=calls['_uuid'])]
            wire = engine._clean_roles_for_openai_api(messages, '')
            self.assertEqual([c['id'] for m in wire for c in m.get('tool_calls', [])], ['done'])
            self.assertEqual([m['tool_call_id'] for m in wire if m['role'] == 'tool'], ['done'])
            self.assertEqual(len(calls['content']), 2)

    async def test_split_receipts_keep_order_and_never_cross_a_human_message(self):
        async with self.engine() as engine:
            calls = create_assistant_message([read_call(key, key) for key in ("one", "two", "later")])

            def result(key):
                block = {"type": "tool_result", "tool_use_id": key, "content": key}
                return create_tool_result_message([block], source_assistant_uuid=calls["_uuid"])

            messages = [create_user_message("start"), calls, result("one"), result("one"),
                        result("two"), create_user_message("next"), result("later")]
            native = engine._clean_roles_for_api(messages)
            self.assertEqual([b["id"] for m in native for b in m["content"] if b["type"] == "tool_use"], ["one", "two"])
            self.assertEqual([b["tool_use_id"] for m in native for b in m["content"] if b["type"] == "tool_result"], ["one", "two"])
            wire = engine._clean_roles_for_openai_api(messages, "")
            self.assertEqual([m["role"] for m in wire], ["user", "assistant", "tool", "tool", "user"])
            self.assertEqual(wire[-1]["content"], "next")

    async def test_duplicate_call_id_in_one_batch_has_one_wire_pair(self):
        async with self.engine() as engine:
            engine.messages.append(create_user_message("read once"))
            blocks = [read_call("same", "a.txt"), read_call("same", "b.txt"), read_call("other", "c.txt")]
            calls = create_assistant_message(blocks)
            engine.messages.append(calls)
            (self.root / "work/a.txt").write_text("first file", encoding="utf8")
            results = [await engine._execute_tool_wrapper(b, lambda _: None) for b in blocks]
            self.assertFalse(results[0]["is_error"])
            self.assertTrue(results[1]["is_error"])
            engine.messages.append(create_tool_result_message(results, source_assistant_uuid=calls["_uuid"]))
            wire = engine._clean_roles_for_openai_api(engine.messages, "")
            self.assertEqual([c["id"] for m in wire for c in m.get("tool_calls", [])], ["same", "other"])
            self.assertEqual([m["tool_call_id"] for m in wire if m["role"] == "tool"], ["same", "other"])
            self.assertIn("first file", next(m["content"] for m in wire if m["role"] == "tool"))
            native = engine._clean_roles_for_api(engine.messages)
            self.assertEqual([b["input"]["file_path"] for m in native for b in m["content"]
                              if b["type"] == "tool_use"], ["a.txt", "c.txt"])
            self.assertEqual(len(calls["content"]), 3)

    async def test_native_reconciliation_ignores_other_owner(self):
        from xuloom.core.continuation import reconcile_messages
        async with self.engine() as engine:
            engine.messages[:] = [create_user_message('now'), create_assistant_message([read_call('root', 'b')])]
            engine.recent_tool_activity[:] = [{'tool_use_id': 'root', 'user_turn_id': 'other',
                'tool_result': {'type': 'tool_result', 'tool_use_id': 'root', 'content': 'wrong'}}]
            reconcile_messages(engine, {'id': 'root', 'plan': {'nodes': []}})
            self.assertEqual(len(engine.messages), 2)
