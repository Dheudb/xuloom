"""Empty-end recovery exercises the ordinary engine; no real provider requests."""
from unittest.mock import AsyncMock, patch
from xuloom.core.run_result import PersistenceError
from xuloom.models import ToolCall, model_response
from tests.test_model_adapters import AdapterFixture


class EmptyRecoveryTests(AdapterFixture):
    async def test_blank_first_response_recovers_but_normal_answer_uses_one_request(self):
        self.adapter.script = [model_response(text=' \n\t'), model_response(text='ANSWER')]
        async with self.engine() as engine:
            with patch.object(engine, '_wait_empty_response_retry', AsyncMock(), create=True):
                result = await engine.run('Original request.', sys_print_callback=lambda _: None)
            self.assertTrue(result.ok)
            self.assertEqual(result.text, 'ANSWER')
            self.assertEqual(len(self.adapter.requests), 2)
            self.assertIn('Original request.', str(self.adapter.requests[-1].messages))
        self.adapter.requests.clear(); self.adapter.script = [model_response(text='NORMAL')]
        async with self.engine() as engine:
            result = await engine.run('Normal task.', sys_print_callback=lambda _: None)
            self.assertTrue(result.ok)
        self.assertEqual(len(self.adapter.requests), 1)

    async def test_completed_operation_is_not_replayed_during_empty_recovery(self):
        self.adapter.script = [model_response(tool_calls=[ToolCall('once', 'command_tool', {
            'command': 'echo once>kept.txt'})]), model_response(), model_response(text='FINISHED')]
        async with self.engine() as engine:
            with patch.object(engine, '_wait_empty_response_retry', AsyncMock(), create=True):
                result = await engine.run('Complete original work; do not publish.', sys_print_callback=lambda _: None)
            self.assertTrue(result.ok)
            self.assertEqual(len(engine.tool_context['command_sessions'].records), 1)
            self.assertEqual((self.root/'work/kept.txt').read_text().strip(), 'once')
            self.assertIn('Complete original work; do not publish.', str(self.adapter.requests[-1].messages))
            self.assertIn('once', str(self.adapter.requests[-1].messages))

    async def test_twenty_five_empty_responses_do_not_hit_an_extra_retry_cap(self):
        self.adapter.script = [model_response() for _ in range(25)] + [model_response(text='RECOVERED')]
        async with self.engine() as engine:
            delays = []
            async def immediate(delay): delays.append(delay)
            with patch.object(engine, '_wait_empty_response_retry', immediate, create=True):
                result = await engine.run('Keep the original objective.', sys_print_callback=lambda _: None)
            self.assertTrue(result.ok)
            self.assertEqual(len(self.adapter.requests), 26)
            self.assertEqual(delays[:6], [1, 2, 4, 8, 16, 30])
            self.assertEqual(delays[-1], 30)

    async def test_stop_interrupts_retry_wait_and_resume_retains_the_original_task(self):
        self.adapter.script = [model_response(), model_response(text='RESUMED')]
        async with self.engine() as engine:
            events = []
            async for event in engine.submit_message('ORIGINAL_GOAL_KEEP_UNITS', sys_print_callback=lambda _: None):
                events.append(event)
                if event.get('type') == 'model_retry':
                    await engine.request_abort()
            self.assertEqual(events[-1]['result']['reason'], 'cancelled')
            self.assertEqual(len(self.adapter.requests), 1)
            sid = engine.session_id
        async with self.engine() as restored:
            self.assertTrue(restored.load_session(sid))
            result = [e async for e in restored.submit_message('', resume=True, sys_print_callback=lambda _: None)][-1]['result']
            self.assertTrue(result['ok'])
            self.assertIn('ORIGINAL_GOAL_KEEP_UNITS', str(self.adapter.requests[-1].messages))

    async def test_new_input_wakes_the_retry_wait_and_reaches_the_next_request(self):
        self.adapter.script = [model_response(), model_response(text='DIRECTION_UPDATED')]
        async with self.engine() as engine:
            events = []
            async for event in engine.submit_message('Original objective.', sys_print_callback=lambda _: None):
                events.append(event)
                if event.get('type') == 'model_retry': engine.queue_input('NEW_CONSTRAINT_NO_NETWORK')
            self.assertTrue(events[-1]['result']['ok'])
            self.assertEqual(len(self.adapter.requests), 2)
            self.assertIn('NEW_CONSTRAINT_NO_NETWORK', str(self.adapter.requests[-1].messages))

    async def test_existing_turn_and_output_budgets_stop_before_another_request(self):
        for budget in ['turn', 'output']:
            self.adapter.requests.clear(); self.adapter.script = [model_response(output_tokens=5)]
            async with self.engine() as engine:
                if budget == 'turn': engine._max_turns_override = 1
                else: engine._output_budget_override = 5
                with patch.object(engine, '_wait_empty_response_retry', AsyncMock(), create=True):
                    result = await engine.run('Bounded fixture.', sys_print_callback=lambda _: None)
                self.assertEqual(result.reason, 'turn_limit' if budget == 'turn' else 'budget_exhausted')
                self.assertFalse(result.ok)
                self.assertEqual(len(self.adapter.requests), 1)

    async def test_recovery_checkpoint_failure_never_sends_the_next_request(self):
        self.adapter.script = [model_response(), model_response(text='MUST_NOT_REQUEST')]
        async with self.engine() as engine:
            original = engine.persist_session_state
            def persist():
                if any(m.get('_origin') == 'empty_response_recovery' for m in engine.messages):
                    raise PersistenceError('fixture disk unavailable')
                return original()
            with patch.object(engine, 'persist_session_state', persist):
                result = await engine.run('Retain existing results.', sys_print_callback=lambda _: None)
            self.assertEqual(result.reason, 'persistence_error')
            self.assertEqual(len(self.adapter.requests), 1)

    async def test_explicit_nonretryable_empty_end_is_not_retried(self):
        refused = model_response(); refused._empty_response_retryable = False
        self.adapter.script = [refused, model_response(text='MUST_NOT_REQUEST')]
        async with self.engine() as engine:
            result = await engine.run('Fixture blocked by provider.', sys_print_callback=lambda _: None)
            self.assertFalse(result.ok)
            self.assertEqual(len(self.adapter.requests), 1)

    async def test_real_child_recovers_an_empty_end_without_repeating_its_effect(self):
        self.adapter.script = [model_response(tool_calls=[ToolCall('delegate', 'agent_tool', {
            'prompt':'Write the child fixture once, then report.', 'run_in_background':False})]),
            model_response(tool_calls=[ToolCall('child-once', 'command_tool', {'command':'echo child>child-once.txt'})]),
            model_response(), model_response(text='CHILD_RECOVERED'), model_response(text='PARENT_DONE')]
        async with self.engine(collaboration_mode='auto') as engine:
            engine.activate_tools(['agent_tool'])
            with patch('xuloom.core.engine.QueryEngine._wait_empty_response_retry', AsyncMock()):
                result = await engine.run('Delegate and retain the result.',sys_print_callback=lambda _:None)
            self.assertTrue(result.ok, result.to_dict())
            self.assertEqual(len(engine.subagent_registry),1)
            self.assertEqual(engine.subagent_registry[0]['status'],'completed')
            self.assertEqual((self.root/'work/child-once.txt').read_text().strip(),'child')
            self.assertEqual(len(self.adapter.requests),5)

    async def test_successful_tool_resets_consecutive_empty_backoff(self):
        self.adapter.script = [model_response(), model_response(tool_calls=[ToolCall('progress', 'file_write_tool', {
            'file_path':'progress.txt','content':'saved'})]), model_response(), model_response(text='DONE')]
        async with self.engine() as engine:
            delays = []
            async def immediate(delay): delays.append(delay)
            with patch.object(engine,'_wait_empty_response_retry',immediate):
                result = await engine.run('Keep progressing.',sys_print_callback=lambda _:None)
            self.assertTrue(result.ok)
            self.assertEqual(delays,[1,1])

    async def test_empty_output_usage_is_charged_and_cost_cap_blocks_next_request(self):
        self.adapter.script = [model_response(input_tokens=2000),model_response(text='MUST_NOT_REQUEST')]
        async with self.engine(max_cost_usd=1.0,model_prices={'m':{'input':1000,'output':1000}}) as engine:
            with patch.object(engine,'_wait_empty_response_retry',AsyncMock()):
                result = await engine.run('Respect the configured budget.',sys_print_callback=lambda _:None)
            self.assertEqual(result.reason,'cost_limit')
            self.assertEqual(len(self.adapter.requests),1)
            self.assertAlmostEqual(engine.cost_meter.task_usd,2.0)

    async def test_recovery_does_not_bypass_declared_stop_acceptance(self):
        self.adapter.script = [model_response(),model_response(text='PREMATURE'),model_response(tool_calls=[ToolCall('evidence','file_write_tool',{
            'file_path':'evidence.txt','content':'verified'})]),model_response(text='VERIFIED')]
        checks=[]
        async with self.engine() as engine:
            def accept(payload):
                checks.append(payload['final_answer'])
                if not (self.root/'work/evidence.txt').is_file():
                    return {'decision':'block','reason':'Declared evidence is missing.'}
            engine.add_hook('Stop',accept)
            with patch.object(engine,'_wait_empty_response_retry',AsyncMock()):
                result = await engine.run('Finish only when the declared evidence exists.',sys_print_callback=lambda _:None)
            self.assertTrue(result.ok)
            self.assertEqual(checks,['PREMATURE','VERIFIED'])
            self.assertEqual(len(self.adapter.requests),4)
