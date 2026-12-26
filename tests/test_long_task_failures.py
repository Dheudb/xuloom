"""Fault injection for continuation, worker settlement and tool contracts."""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

from tests.test_model_adapters import AdapterFixture
from xuloom.agents.tasks import SubagentTasks
from xuloom.core.run_result import PersistenceError
from xuloom.models import ToolCall, model_response
from xuloom.protocols.dsml import ToolProtocolError


class ToolContractTests(AdapterFixture):
    async def test_compact_builtin_field_instructions_are_complete(self):
        from xuloom.core.tool_catalog import compact_definition
        async with self.engine(collaboration_mode='auto') as engine:
            fields = {}
            for name, tool in (engine.available_tools | engine.latent_tools).items():
                if name in engine.builtin_tool_names:
                    schema = compact_definition(tool.get_tool_definition())['input_schema']
                    for key, spec in schema.get('properties', {}).items():
                        fields[f'{name}.{key}'] = spec.get('description', '')
            self.assertEqual([k for k, text in fields.items() if text.endswith('...')], [])
            self.assertIn('reject', fields['agent_tool.request_id'])
            self.assertIn('insert', fields['notebook_edit_tool.cell_type'])

    def notebook(self, **cell):
        from xuloom.tools.notebook_edit_tool import NotebookEditTool
        path = self.root / 'work' / 'book.ipynb'
        path.write_text(json.dumps({'nbformat': 4, 'nbformat_minor': 5, 'metadata': {}, 'cells': [
            {'id': 'abc', 'source': 'data', 'metadata': {}, 'cell_type': 'markdown', **cell}]}))
        tool = NotebookEditTool()
        tool.context = {'read_file_state': {str(path): True}}
        return tool, path

    async def test_notebook_invalid_target_does_not_mutate_first_cell_or_append(self):
        for mode, target in [('delete', None), ('replace', None), ('replace', '1')]:
            with self.subTest(mode=mode, target=target):
                tool, path = self.notebook()
                before = path.read_bytes()
                result = await tool.execute(notebook_path=str(path), edit_mode=mode, cell_id=target,
                                            new_source='changed')
                self.assertEqual(path.read_bytes(), before)
                self.assertTrue(result['is_error'])

    async def test_explicit_notebook_insert_and_delete_keep_target_order(self):
        tool, path = self.notebook()
        for target, new_source in [(None, 'first'), ('abc', 'last')]:
            await tool.execute(notebook_path=str(path), edit_mode='insert', cell_id=target,
                               new_source=new_source, cell_type='code')
        await tool.execute(notebook_path=str(path), edit_mode='delete', cell_id='abc', new_source='')
        cells = json.loads(path.read_text())['cells']
        self.assertEqual([cell['source'] for cell in cells], ['first', 'last'])
        self.assertTrue(all(cell['outputs'] == [] for cell in cells))

    async def test_notebook_type_change_removes_code_fields_and_protects_attachments(self):
        tool, path = self.notebook(cell_type='code', outputs=[], execution_count=7)
        await tool.execute(notebook_path=str(path), cell_id='abc', cell_type='markdown', new_source='title')
        cell = json.loads(path.read_text())['cells'][0]
        self.assertEqual(cell['cell_type'], 'markdown')
        self.assertNotIn('outputs', cell)
        self.assertNotIn('execution_count', cell)
        tool, path = self.notebook(attachments={'pic.png': {'image/png': 'abcd'}})
        before = path.read_bytes()
        result = await tool.execute(notebook_path=str(path), cell_id='abc', cell_type='code', new_source='1')
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(result['is_error'])


class ContinuationStorageTests(AdapterFixture):
    async def test_unconfirmed_checkpoint_stops_before_another_model_call(self):
        cases = {
            'empty_response_recovery': model_response(),
            'system_continuation': model_response(text='partial', stop_reason='max_tokens'),
            'tool_protocol': ToolProtocolError('invalid arguments'),
            'tool_result': model_response(tool_calls=[ToolCall('write', 'file_write_tool',
                {'file_path': 'once.txt', 'content': 'saved'})]),
        }
        for origin, response in cases.items():
            with self.subTest(origin=origin):
                self.adapter.requests.clear()
                self.adapter.script = [response, model_response(text='unexpected request')]
                async with self.engine() as engine:
                    save = engine.session_manager.save_session_state
                    def persist(sid, messages, **kwargs):
                        last = messages[-1]
                        receipt_pending = origin == 'tool_result' and any(
                            row.get('tool_result', {}).get('tool_use_id') == 'write'
                            for row in engine.recent_tool_activity)
                        if last.get('_origin') == origin or receipt_pending:
                            return False
                        return save(sid, messages, **kwargs)
                    with patch.object(engine.session_manager, 'save_session_state', persist), patch.object(
                            engine, '_wait_empty_response_retry', AsyncMock()):
                        result = await engine.run('Keep existing results.', sys_print_callback=lambda _: None)
                    self.assertEqual(len(self.adapter.requests), 1)
                    self.assertEqual(result.reason, 'persistence_error')
                    self.assertFalse(result.ok)
                    if origin == 'tool_result':
                        self.assertEqual((self.root / 'work/once.txt').read_text(), 'saved')

    async def test_settlement_nudge_not_acknowledged_until_answer_saved(self):
        async with self.engine() as engine:
            inbox = []
            engine.tool_context['delegated_mailbox'] = lambda: inbox
            ack = engine.tool_context['ack_delegated_mailbox'] = unittest.mock.Mock()
            async def reply(request):
                inbox.append({'id': 'settle-1', 'kind': 'settle', 'text': 'send results'})
                return model_response(text='answer')
            self.adapter.script = [reply]
            save = engine.session_manager.save_session_state
            def persist(sid, messages, **kwargs):
                return False if inbox else save(sid, messages, **kwargs)
            with patch.object(engine.session_manager, 'save_session_state', persist):
                result = await engine.run('Finish the task.', sys_print_callback=lambda _: None)
            self.assertEqual(result.reason, 'persistence_error')
            ack.assert_not_called()

    async def test_unsaved_background_report_cannot_trigger_sampling(self):
        async with self.engine(collaboration_mode='auto') as engine:
            workers = engine.tool_context['subagent_tasks']
            workers.results['one'] = {'agent_id': 'one', 'status': 'completed', 'result': 'DELIVERY_PAYLOAD'}
            self.adapter.script = [model_response(text='premature')]
            save = engine.session_manager.save_session_state
            def persist(sid, messages, **kwargs):
                if 'DELIVERY_PAYLOAD' in str(messages):
                    return False
                return save(sid, messages, **kwargs)
            with patch.object(engine.session_manager, 'save_session_state', persist):
                result = await engine.run('Use the returned result', sys_print_callback=lambda _: None)
            self.assertEqual(result.reason, 'persistence_error')
            self.assertEqual(len(self.adapter.requests), 0)
            self.assertEqual(str(engine.messages).count('DELIVERY_PAYLOAD'), 1)

    async def test_mailbox_ack_failure_returns_storage_receipt(self):
        async with self.engine() as engine:
            engine.tool_context['delegated_mailbox'] = lambda: [{'id': 'one', 'text': 'updated task'}]
            def fail_ack(ids):
                raise PersistenceError('failed to save acknowledgement')
            engine.tool_context['ack_delegated_mailbox'] = fail_ack
            result = await engine.run('Process input', sys_print_callback=lambda _: None)
            self.assertEqual(result.reason, 'persistence_error')
            self.assertEqual(self.adapter.requests, [])

    async def test_mailbox_write_failure_does_not_spin_until_turn_limit(self):
        async with self.engine() as engine:
            engine._max_turns_override = 3
            engine.tool_context['delegated_mailbox'] = lambda: [{'id': 'one', 'text': 'changed scope'}]
            ack = engine.tool_context['ack_delegated_mailbox'] = unittest.mock.Mock()
            with patch.object(engine.session_manager, '_save', side_effect=OSError('disk unavailable')):
                result = await engine.run('Process input', sys_print_callback=lambda _: None)
            self.assertEqual(result.execution_reason, 'persistence_error')
            ack.assert_not_called()
            self.assertEqual(self.adapter.requests, [])


class StopFailureTests(AdapterFixture):
    async def test_final_answer_cannot_bypass_failed_cancel_receipt(self):
        async with self.engine() as engine:
            workers = engine.tool_context['subagent_tasks']
            save = AsyncMock(side_effect=[False, True])
            workers.launch('child', AsyncMock()(), save)
            with self.assertRaises(OSError):
                await workers.cancel('child')
            with self.assertRaises(PersistenceError):
                await engine._collect_subagents_before_final(turn=1)
            self.assertEqual(save.await_count, 1)
            await workers.cancel('child')
            self.assertTrue(await engine._collect_subagents_before_final(turn=1))
            self.assertEqual(save.await_count, 2)

    async def test_worker_cleanup_failure_still_drains_shell_and_live_turn(self):
        async with self.engine() as engine:
            workers = engine.tool_context['subagent_tasks']
            started = asyncio.Event()
            async def waiting(*args, **kwargs):
                started.set()
                await asyncio.Event().wait()
            with patch.object(engine, '_run_loop', waiting):
                task = asyncio.create_task(engine.run('Wait'))
                try:
                    await asyncio.wait_for(started.wait(), 3)
                    with patch.object(workers, 'close', side_effect=OSError('worker disk failure')), patch.object(
                            engine.shell_task_manager, 'close', wraps=engine.shell_task_manager.close) as shell:
                        with self.assertRaisesRegex(OSError, 'worker disk failure'):
                            await engine.request_abort()
                        shell.assert_awaited_once()
                        self.assertTrue(task.cancelled())
                        self.assertTrue(engine.has_active_turn())
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    await engine.request_abort()
                self.assertFalse(engine.has_active_turn())

    async def test_real_registry_false_is_reported_and_retried_without_starting_worker(self):
        async with self.engine() as engine:
            workers = engine.tool_context['subagent_tasks']
            engine.require_writer()
            self.assertTrue(engine.register_subagent_record({'agent_id': 'child', 'status': 'queued'}))
            work = AsyncMock()
            workers.launch('child', work(), engine.register_subagent_record)
            try:
                with patch.object(engine.session_manager, 'save_session_state', return_value=False):
                    with self.assertRaises(OSError):
                        await workers.cancel('child')
                self.assertEqual(workers.completed(), [])
                await workers.close()
                self.assertEqual(engine.subagent_registry[0]['status'], 'cancelled')
                work.assert_not_awaited()
            finally:
                await workers.close()


class QueuedCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_premature_report_or_id_reuse_before_done_callback(self):
        for queued in (True, False):
            with self.subTest(queued=queued):
                workers = SubagentTasks(limit=1)
                gate = asyncio.Event()
                if queued:
                    workers.launch('running', gate.wait())
                workers.launch('child', AsyncMock()(), AsyncMock())
                if queued:
                    await asyncio.sleep(0)
                try:
                    workers.tasks['child'].cancel()
                    await asyncio.sleep(0)
                    self.assertTrue(workers.tasks['child'].cancelled())
                    self.assertEqual(workers.completed(), [])
                    with self.assertRaises(ValueError):
                        workers.launch('child', AsyncMock()())
                finally:
                    await workers.close()

    async def test_async_queued_save_failure_retries_only_receipt(self):
        workers = SubagentTasks(limit=1)
        gate = asyncio.Event()
        workers.launch('running', gate.wait())
        work = AsyncMock()
        save = AsyncMock(side_effect=[False, True])
        workers.launch('queued', work(), save)
        await asyncio.sleep(0)
        try:
            with self.assertRaises(OSError):
                await workers.cancel('queued')
            self.assertNotIn('queued', [item['agent_id'] for item in workers.completed()])
            await workers.cancel('queued')
            self.assertEqual(save.await_count, 2)
            self.assertEqual(workers.completed()[0]['status'], 'cancelled')
            work.assert_not_awaited()
        finally:
            await workers.close()


class SessionIsolationTests(AdapterFixture):
    async def test_queue_selection_never_expands_one_worker_to_all(self):
        async with self.engine(collaboration_mode='auto') as engine:
            tool = engine.available_tools['agent_tool']
            workers = engine.tool_context['subagent_tasks']
            launched = []
            async def worker(row, **kwargs):
                launched.append(row['agent_id'])
                return {'agent_id': row['agent_id'], 'status': 'completed'}
            engine.require_writer()
            for identity in ('first', 'second'):
                engine.register_subagent_record({'agent_id': identity, 'status': 'queued',
                    'provider': engine.model_provider, 'api_base_url': engine.api_base_url,
                    'dispatch': {'task': 'fixture'}})
            with patch.object(tool, '_run_registered_subagent', worker):
                result = json.loads(await tool.execute(action='resume_queue', agent_id='first'))
                await asyncio.gather(*workers.tasks.values())
            self.assertEqual(result['resumed'], 1)
            self.assertEqual(launched, ['first'])

    async def test_empty_or_ambiguous_worker_selection_is_rejected_before_dispatch(self):
        async with self.engine(collaboration_mode='auto') as engine:
            tool = engine.available_tools['agent_tool']
            for action in ('wait', 'resume_queue'):
                for options in ({'agent_ids': []}, {'agent_id': ''}, {'agent_id': 'one', 'agent_ids': ['two']}):
                    with self.subTest(action=action, options=options):
                        with self.assertRaisesRegex(ValueError, 'agent_id'):
                            await tool.execute(action=action, **options)
            self.assertFalse(engine.tool_context['subagent_tasks'].tasks)

    async def test_cancel_retry_closes_receipt_before_worker_can_be_closed(self):
        async with self.engine(collaboration_mode='auto') as engine:
            tool = engine.available_tools['agent_tool']
            workers = engine.tool_context['subagent_tasks']
            engine.require_writer()
            engine.register_subagent_record({'agent_id': 'child', 'status': 'queued'})
            workers.launch('child', asyncio.sleep(0), engine.register_subagent_record)
            with patch.object(engine, 'persist_session_state', return_value=False):
                with self.assertRaises(OSError):
                    await tool.execute(action='cancel', agent_id='child')
            await tool.execute(action='cancel', agent_id='child')
            await tool.execute(action='close', agent_id='child')
            await workers.close()
            self.assertEqual(engine.subagent_registry[0]['status'], 'closed')

    async def test_switch_cannot_include_another_sessions_undelivered_worker_result(self):
        async with self.engine() as engine:
            self.assertTrue(engine.session_manager.save_session_state('target', [], {}))
            workers = engine.tool_context['subagent_tasks']
            async def finish():
                return {'agent_id': 'old', 'status': 'completed', 'result': 'ONLY_FOR_OLD_SESSION'}
            workers.launch('old', finish())
            await workers.tasks['old']
            self.assertTrue(engine.load_session('target'))
            self.adapter.script = [model_response(text='done')]
            result = await engine.run('New task', sys_print_callback=lambda _: None)
            self.assertTrue(result.ok)
            self.assertNotIn('ONLY_FOR_OLD_SESSION', str(self.adapter.requests[0].messages))
            self.assertNotIn('old', engine.tool_context['subagent_tasks'].tasks)

    async def test_no_session_switch_with_pending_cancellation_or_unclosed_transport(self):
        from types import SimpleNamespace
        from xuloom.core.session_lock import SessionBusyError
        async with self.engine() as engine:
            self.assertTrue(engine.session_manager.save_session_state('target', [], {}))
            workers = engine.tool_context['subagent_tasks']
            entered, release = asyncio.Event(), asyncio.Event()
            async def save(record):
                entered.set()
                await release.wait()
            workers.launch('child', asyncio.sleep(0), save)
            workers.tasks['child'].cancel()
            try:
                await asyncio.wait_for(entered.wait(), 3)
                with self.assertRaises(SessionBusyError):
                    engine.load_session('target')
            finally:
                release.set()
                await workers.cancel('child')
            workers.backends['remote'] = SimpleNamespace(close=AsyncMock(), proven_closed=False)
            with self.assertRaises(SessionBusyError):
                engine.load_session('target')
            await workers.close()
            self.assertTrue(engine.load_session('target'))


class WorkerResumeTests(AdapterFixture):
    async def test_native_worker_followup_preserves_checkpoint_and_refuses_invalid_anchor(self):
        from xuloom import QueryEngine
        from xuloom.context import responses
        from xuloom.core.messages import create_user_message, get_msg_uuid
        from xuloom.core.run_result import RunResult

        sent = []
        opaque = {'type': 'compaction', 'encrypted_content': 'offline-opaque'}
        async def run(child, user_input, sys_print_callback):
            child.messages.append(create_user_message(user_input))
            if user_input == 'first':
                anchor = create_user_message('[CompactionBoundary:native_responses]', is_meta=True, origin='compaction')
                child.messages.append(anchor)
                child.native_context = dict(version=1, route=responses.route(child), anchor=get_msg_uuid(anchor),
                                            tokens=50, items=[opaque])
                child.last_compaction = {'backend': 'openai-responses', 'status': 'completed'}
                child._update_compact_boundary()
            else:
                sent.append(responses.inputs(child, child._get_messages_after_compact_boundary()))
            return RunResult('done', 'completed', True)

        async with self.engine(collaboration_mode='auto', model_provider='openai', api_base_url='http://127.0.0.1:9/v1',
                               model_contract={'context': {'backend': 'openai-responses'}}) as engine:
            engine.require_writer()
            tool = engine.available_tools['agent_tool']
            with patch.object(QueryEngine, 'run', run):
                first = json.loads(await tool.execute(prompt='first', response_format='json'))['agents'][0]
                identity = first['agent_id']
                await tool.execute(action='followup', agent_id=identity, prompt='next')
                self.assertEqual(sent[0][0], opaque)
                self.assertEqual(sent[0][-1]['content'], 'next')
                manager = engine.session_manager
                saved = manager.load_subagent_transcript(identity)
                self.assertEqual(saved['metadata']['last_compaction']['status'], 'completed')
                saved['metadata']['native_context']['anchor'] = 'missing'
                self.assertTrue(manager.save_subagent_transcript(identity, saved))
                rejected = json.loads(await tool.execute(action='followup', agent_id=identity, prompt='blocked'))
                self.assertEqual(rejected['status'], 'crashed')
                self.assertIn('anchor', rejected['result'])
                self.assertEqual(len(sent), 1)
                self.assertEqual(manager.load_subagent_transcript(identity)['messages'], saved['messages'])


    async def test_saved_queued_worker_requires_resume_and_keeps_original_dispatch(self):
        async with self.engine(collaboration_mode='auto') as engine:
            engine.require_writer()
            engine.register_subagent_record({'agent_id': 'queued', 'status': 'queued',
                'provider': engine.model_provider, 'api_base_url': engine.api_base_url,
                'dispatch': {'task': 'ORIGINAL', 'parent_depth': 0, 'parent_agent_id': engine.agent_id,
                             'builtin_agent_def': {}, 'allowed_tools': None, 'inherit_context': False}})
            self.assertTrue(engine.load_session(engine.session_id))
            tool = engine.available_tools['agent_tool']
            sent = json.loads(await tool.execute(action='send', agent_id='queued', prompt='EXTRA'))
            self.assertFalse(sent['requires_followup'])
            self.assertTrue(sent['awaiting_resume'])
            with self.assertRaisesRegex(ValueError, 'resume_queue'):
                await tool.execute(action='followup', agent_id='queued', prompt='replacement')
            self.adapter.script = [model_response(text='done')]
            await tool.execute(action='resume_queue', agent_id='queued')
            await engine.tool_context['subagent_tasks'].tasks['queued']
            self.assertEqual(len(self.adapter.requests), 1)
            sent = str(self.adapter.requests[0].messages)
            self.assertLess(sent.index('ORIGINAL'), sent.index('EXTRA'))
            self.assertEqual(sent.count('EXTRA'), 1)
            self.assertEqual(tool._mailbox('queued'), [])

    async def test_remote_result_and_cancel_leave_unsubmitted_or_closed_host_alone(self):
        async with self.engine(collaboration_mode='auto') as engine:
            engine.require_writer()
            tool = engine.available_tools['agent_tool']
            for status in ('queued', 'closed'):
                engine.register_subagent_record({'agent_id': status, 'status': status, 'executor': 'remote'})
                for action in ('result', 'cancel'):
                    with self.subTest(status=status, action=action), patch.object(tool, '_remote_handle',
                            side_effect=AssertionError('unexpected connection')):
                        value = json.loads(await tool.execute(action=action, agent_id=status))
                        expected = 'cancelled' if status == 'queued' and action == 'cancel' else status
                        self.assertEqual(value['status'], expected)

    async def test_cancelled_followup_does_not_claim_previous_success(self):
        async with self.engine(collaboration_mode='auto') as engine:
            engine.require_writer()
            tool = engine.available_tools['agent_tool']
            self.adapter.script = [model_response(text='old answer')]
            first = json.loads(await tool.execute(prompt='first', response_format='json'))['agents'][0]
            self.assertTrue(first['receipt']['ok'], first)
            identity = first['agent_id']
            queued = json.loads(await tool.execute(action='followup', agent_id=identity, prompt='second',
                                                    run_in_background=True))
            await tool.execute(action='cancel', agent_id=identity)
            cancelled = json.loads(await tool.execute(action='result', agent_id=identity))
            for row in (queued, cancelled):
                with self.subTest(status=row['status']):
                    self.assertFalse((row.get('receipt') or {}).get('ok'))
                    self.assertNotEqual(row.get('result'), 'old answer')
                    self.assertEqual(row['task'], 'second')
            self.assertEqual(cancelled['status'], 'cancelled')
            self.assertEqual(len(self.adapter.requests), 1)
            old = engine.session_manager.load_subagent_transcript(identity)
            self.assertEqual(old['result'], 'old answer')


class RestartBoundaryTests(AdapterFixture):
    async def test_response_recording_failure_does_not_resample_or_lose_usage(self):
        async with self.engine(fallback_model='backup', record_responses=str(self.root / 'fixture.jsonl')) as engine:
            self.adapter.script = [model_response(text='received', input_tokens=23, output_tokens=11),
                                   model_response(text='unexpected retry')]
            with patch.object(engine.response_recorder, '_write', side_effect=OSError('service unavailable')):
                result = await engine.run('Record the answer', sys_print_callback=lambda _: None)
            self.assertEqual(len(self.adapter.requests), 1)
            self.assertEqual(engine.session_token_usage['output_tokens'], 11)
            self.assertEqual(result.reason, 'persistence_error')


    async def test_two_compactions_and_restart_keep_task_and_latest_receipt_identity(self):
        from xuloom.context.compaction import compact
        from xuloom.core.messages import create_user_message, create_assistant_message, original_user_message
        from xuloom.core.tool_execution import tool_identity
        from xuloom.features.session_summary import human_turn
        task = create_user_message('CURRENT_OBJECTIVE')
        extra = create_user_message('EXTRA_CONSTRAINT')
        extra['_steering_id'] = extra['_uuid']
        async with self.engine() as engine:
            engine.messages = [create_user_message('UNRELATED_TASK'), create_assistant_message('previous'),
                               task, create_assistant_message('working'), extra]
            engine._model_contract = {'context': {'window': 16384, 'keepRecent': 512}}
            for n in range(2):
                for i in range(16):
                    engine.messages.extend([create_user_message('evidence' * 150, origin='subagent'),
                                            create_assistant_message('observed' * 150)])
                engine._sync_message_context()
                with patch.object(engine.compactor, 'compact_history', AsyncMock(return_value='Work so far.')):
                    self.assertTrue(await compact(engine, lambda _: None, force=True))
            sid = engine.session_id
        async with self.engine() as restored:
            self.assertTrue(restored.load_session(sid))
            self.assertEqual((original_user_message(restored.messages) or {}).get('_uuid'), task['_uuid'])
            self.assertEqual(human_turn(restored.messages), extra['_uuid'])
            self.assertEqual(tool_identity(restored, 'tool', {})[0], extra['_uuid'])
            for identity in [task['_uuid'], extra['_uuid']]:
                self.assertEqual(sum(m.get('_uuid') == identity for m in restored.messages), 1)
                self.assertFalse(any(m.get('_uuid') == identity for m in restored._get_messages_after_compact_boundary()))
            self.adapter.script = [model_response(text='resumed')]
            events = [event async for event in restored.submit_message('', resume=True)]
            self.assertTrue(events[-1]['result']['ok'])
            self.assertEqual(len(self.adapter.requests), 1)
            self.assertIn('CURRENT_OBJECTIVE', str(self.adapter.requests[0].messages))
            self.assertIn('EXTRA_CONSTRAINT', str(self.adapter.requests[0].messages))

    async def test_unpaired_tool_rollback_does_not_remove_later_instructions(self):
        from xuloom.core.messages import create_user_message
        from xuloom.core.model_stream import AbortRequestedError
        async with self.engine() as engine:
            self.adapter.script = [model_response(tool_calls=[ToolCall('unfinished', 'file_write_tool',
                {'file_path': 'unwritten.txt', 'content': 'obsolete'})])]
            async def interrupted(*args, **kwargs):
                engine.messages.append(create_user_message('KEEP_FOLLOWUP', origin='subagent'))
                raise AbortRequestedError('stopped')
            with patch.object(engine, '_execute_tool_batches', interrupted):
                result = await engine.run('Stop before running the tool.', sys_print_callback=lambda _: None)
            self.assertEqual(result.reason, 'cancelled')
            saved = engine.session_manager.load_session_state(engine.session_id)['messages']
            self.assertIn('KEEP_FOLLOWUP', str(saved))
            self.assertNotIn('unfinished', str(saved))
            self.assertFalse((self.root / 'work/unwritten.txt').exists())

    async def test_late_stop_keeps_generated_answer_in_saved_history(self):
        async with self.engine() as engine:
            self.adapter.script = [model_response(text='RETAIN_DRAFT')]
            async def stop(*args):
                engine.abort_event.set()
            with patch.object(engine.memory_extractor, 'maybe_extract', stop):
                result = await engine.run('retain evidence', sys_print_callback=lambda _: None)
            self.assertEqual(result.reason, 'cancelled')
            messages = engine.session_manager.load_session_state(engine.session_id)['messages']
            self.assertIn('RETAIN_DRAFT', str(messages))

    async def test_post_tool_failure_neither_retries_model_nor_discards_written_receipt(self):
        for i, message in enumerate(('service unavailable', 'local observer failed')):
            filename = f'kept-{i}.txt'
            with self.subTest(message=message):
                self.adapter.requests.clear()
                async with self.engine(fallback_model='backup') as engine:
                    self.adapter.script = [model_response(tool_calls=[ToolCall('saved-id', 'file_write_tool',
                        {'file_path': filename, 'content': message})]), model_response(text='unsafe retry')]
                    with patch('xuloom.agents.progress.observe', side_effect=RuntimeError(message)):
                        result = await engine.run('Save once.', sys_print_callback=lambda _: None)
                    self.assertEqual(len(self.adapter.requests), 1)
                    self.assertEqual((self.root / 'work' / filename).read_text(), message)
                    self.assertTrue(any(m.get('_is_tool_result') for m in engine.messages))
                    self.assertEqual(result.reason, 'execution_error')


class ModelFailureTests(AdapterFixture):
    async def test_smaller_fallback_window_compacts_before_retrying(self):
        from xuloom.context import compaction
        from xuloom.core.messages import create_assistant_message, create_user_message
        async with self.engine(fallback_model='smaller') as engine:
            for i in range(30):
                engine.messages.extend([create_user_message('Read source ' + str(i)),
                                        create_assistant_message('result ' + 'x' * 2400)])
            engine._sync_message_context()
            def configured(engine, model=None):
                window = 12288 if model == 'smaller' else 131072
                return compaction.normalize({'window': window, 'keepRecent': 512})
            self.adapter.script = [RuntimeError('service unavailable'), model_response(text='done')]
            with patch.object(compaction, 'configured', configured), patch.object(
                    engine.compactor, 'compact_history', AsyncMock(return_value='retained evidence')):
                result = await engine.run('Continue the original task', sys_print_callback=lambda _: None)
            self.assertTrue(result.ok, result)
            self.assertEqual([r.model for r in self.adapter.requests], ['m', 'smaller'])
            self.assertIn('retained evidence', str(self.adapter.requests[-1].messages))
            self.assertEqual(engine.primary_model, 'm')

    async def test_cyclic_provider_exception_does_not_block_event_loop(self):
        class CyclicError(Exception):
            reads = 0
            @property
            def __cause__(self):
                self.reads += 1
                # Break a buggy traversal before it can hang the entire suite.
                return self if self.reads < 30 else None
        error = CyclicError('adapter failed')
        self.adapter.script = [error]
        async with self.engine() as engine:
            result = await engine.run('Handle provider failure', sys_print_callback=lambda _: None)
        self.assertLess(error.reads, 30)
        self.assertEqual(result.reason, 'api_error')
        self.assertEqual(len(self.adapter.requests), 1)
