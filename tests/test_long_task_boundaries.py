"""Production long-task boundaries with local commands and scripted responses."""
import asyncio
import json
import os
import sys
from unittest.mock import patch

from tests.test_model_adapters import AdapterFixture
from xuloom import QueryEngine
from xuloom.core.run_result import RunResult
from xuloom.models import model_response


class LongTaskBoundaryTests(AdapterFixture):
    async def test_truncation_recovery_obeys_declared_model_output_limit(self):
        self.adapter.script = [model_response(text='partial', stop_reason='max_tokens') for _ in range(2)]
        self.adapter.script.append(model_response(text='finished'))
        with patch.dict(os.environ, {'XULOOM_MODEL_MAX_OUTPUT_TOKENS': '4096'}):
            async with self.engine() as engine:
                result = await engine.run('Continue a long task.', sys_print_callback=lambda _: None)
        self.assertTrue(result.ok)
        self.assertEqual([r.max_tokens for r in self.adapter.requests], [4096, 4096, 4096])

    async def test_explicit_request_size_cannot_exceed_declared_model_limit(self):
        self.adapter.script = [model_response(text='finished')]
        with patch.dict(os.environ, {'XULOOM_MODEL_MAX_OUTPUT_TOKENS': '4096',
                                    'XULOOM_MAX_OUTPUT_TOKENS': '32000'}):
            async with self.engine() as engine:
                result = await engine.run('A bounded response.', sys_print_callback=lambda _: None)
        self.assertTrue(result.ok)
        self.assertEqual(self.adapter.requests[0].max_tokens, 4096)

    async def test_truncation_does_not_reduce_a_valid_larger_request(self):
        self.adapter.script = [model_response(text='partial', stop_reason='max_tokens') for _ in range(2)]
        self.adapter.script.append(model_response(text='finished'))
        with patch.dict(os.environ, {'XULOOM_MODEL_MAX_OUTPUT_TOKENS': '128000',
                                    'XULOOM_MAX_OUTPUT_TOKENS': '96000', 'XULOOM_CONTEXT_WINDOW': '524288'}):
            async with self.engine() as engine:
                result = await engine.run('Continue the original task.', sys_print_callback=lambda _: None)
        self.assertTrue(result.ok)
        self.assertEqual([r.max_tokens for r in self.adapter.requests], [96000, 96000, 96000])

    async def test_delegated_input_yields_worker_join_without_cancelling_children(self):
        async with self.engine() as engine:
            engine.require_writer()
            mailbox, waiting = [], asyncio.Event()
            engine.tool_context['delegated_mailbox'] = lambda: list(mailbox)
            gate = asyncio.Event()
            worker = asyncio.create_task(gate.wait())
            engine.tool_context['subagent_tasks'].tasks['owned-child'] = worker
            async def event(payload):
                if payload.get('type') == 'subagents_waiting':
                    waiting.set()
            joined = asyncio.create_task(engine._collect_subagents_before_final(turn=1, event_callback=event))
            try:
                await asyncio.wait_for(waiting.wait(), 3)
                mailbox.append({'id': 'new-parent-instruction', 'text': 'Adjust the research direction.'})
                engine.user_input_event.set()
                self.assertTrue(await asyncio.wait_for(joined, 3))
                self.assertFalse(worker.done())
            finally:
                joined.cancel()
                gate.set()
                await asyncio.gather(joined, worker, return_exceptions=True)

    async def test_stop_during_final_memory_work_cannot_be_reported_as_completed(self):
        for target in ('session_memory_manager', 'memory_extractor'):
            with self.subTest(target=target):
                self.adapter.script = [model_response(text='draft')]
                async with self.engine() as engine:
                    async def stop(*args, **kwargs):
                        engine.abort_event.set()
                    with patch.object(getattr(engine, target), 'maybe_extract', side_effect=stop):
                        result = await engine.run('Keep saved work.', sys_print_callback=lambda _: None)
                    self.assertEqual(result.reason, 'cancelled')
                    self.assertFalse(result.ok)
                    self.assertEqual(engine.last_run_result['reason'], 'cancelled')

    async def test_parent_send_wakes_owned_command_without_relaunch_or_cancel(self):
        ready, received = asyncio.Event(), asyncio.Event()
        observations = {}

        async def child_run(child, user_input, sys_print_callback):
            tool = child.available_tools['command_tool']
            manager = child.tool_context['command_sessions']
            identity = await manager.start(argv=[sys.executable, '-c', 'import time; time.sleep(30)'],
                                           cwd=child.session_cwd, owner=child.agent_id)
            ready.set()
            try:
                receipt = json.loads(await tool.execute(action='poll', command_id=identity))
                observations.update(receipt=receipt, count=len(manager.records))
                await child._drain_inbound_messages()
                observations['messages'] = str(child.messages)
                observations['signal_cleared'] = not child.user_input_event.is_set()
                received.set()
                return RunResult('Message handled.', 'completed', True)
            finally:
                await manager.cancel(identity, child.agent_id)

        async with self.engine(collaboration_mode='auto') as engine:
            tool = engine.available_tools['agent_tool']
            with patch.object(QueryEngine, 'run', child_run):
                receipt = json.loads(await tool.execute(prompt='Inspect progress.', run_in_background=True, response_format='json'))
                identity = receipt['agents'][0]['agent_id']
                try:
                    await asyncio.wait_for(ready.wait(), 5)
                    sent = json.loads(await tool.execute(action='send', agent_id=identity, prompt='NEW_DIRECTION'))
                    self.assertTrue(sent['queued'])
                    await asyncio.wait_for(received.wait(), 3)
                    await engine.tool_context['subagent_tasks'].tasks[identity]
                    self.assertEqual(observations['receipt']['status'], 'running')
                    self.assertEqual(observations['receipt']['wait_interrupted'], 'user_input')
                    self.assertEqual(observations['count'], 1)
                    self.assertIn('NEW_DIRECTION', observations['messages'])
                    self.assertTrue(observations['signal_cleared'])
                    self.assertEqual(tool._mailbox(identity), [])
                    self.assertNotIn(identity, engine.tool_context['subagent_tasks'].input_events)
                finally:
                    await engine.tool_context['subagent_tasks'].cancel(identity)

    async def test_parent_correction_defers_unstarted_effects_even_after_approval(self):
        for during_approval in (False, True):
            with self.subTest(during_approval=during_approval):
                async with self.engine() as engine:
                    filename = f'old-file-{during_approval}.txt'
                    mailbox = []
                    engine.tool_context['delegated_mailbox'] = lambda: list(mailbox)
                    instruction = {'id': 'parent-correction', 'text': 'Do not write the old file.'}
                    authorize = engine.permission_manager.authorize
                    async def approved(*args, **kwargs):
                        decision = await authorize(*args, **kwargs)
                        mailbox.append(instruction)
                        return decision
                    if not during_approval:
                        mailbox.append(instruction)
                    with patch.object(engine.permission_manager, 'authorize', side_effect=approved):
                        receipt = await engine._execute_tool_wrapper({'type': 'tool_use', 'id': 'old-call',
                            'name': 'file_write_tool', 'input': {'file_path': filename, 'content': 'obsolete'}}, lambda _: None)
                    self.assertTrue(receipt['is_error'])
                    self.assertIn('Not executed', receipt['content'])
                    self.assertFalse((self.root / 'work' / filename).exists())

    async def test_settlement_nudge_does_not_interrupt_current_operation(self):
        async with self.engine() as engine:
            engine.tool_context['delegated_mailbox'] = lambda: [
                {'id': 'settlement', 'kind': 'settle', 'text': 'Finish the current operation safely.'}]
            receipt = await engine._execute_tool_wrapper({'type': 'tool_use', 'id': 'finish-current',
                'name': 'file_write_tool', 'input': {'file_path': 'kept.txt', 'content': 'complete'}}, lambda _: None)
            self.assertFalse(receipt.get('is_error'))
            self.assertEqual((self.root / 'work/kept.txt').read_text(), 'complete')

    async def test_send_reports_followup_when_worker_finishes_during_message_save(self):
        async with self.engine(collaboration_mode='auto') as engine:
            tool = engine.available_tools['agent_tool']
            workers = engine.tool_context['subagent_tasks']
            gate = asyncio.Event()
            async def finish():
                await gate.wait()
                return {'agent_id': 'finishing', 'status': 'completed', 'result': 'saved'}
            engine.subagent_registry.append({'agent_id': 'finishing', 'status': 'running'})
            workers.launch('finishing', finish())
            original = tool._write_subagent_registry_record
            async def persist(record):
                gate.set()
                await workers.tasks['finishing']
                await original(record)
            with patch.object(tool, '_write_subagent_registry_record', side_effect=persist):
                receipt = json.loads(await tool.execute(action='send', agent_id='finishing', prompt='Additional constraint'))
            self.assertTrue(receipt['queued'])
            self.assertTrue(receipt['requires_followup'])
            self.assertEqual(len(tool._mailbox('finishing')), 1)
            self.assertEqual(set(workers.tasks), {'finishing'})
