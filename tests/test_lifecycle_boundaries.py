"""Local regressions for cancellation, completion guards and session switching."""
import copy
import sys
from unittest.mock import patch

from tests.test_model_adapters import AdapterFixture
from xuloom.core.session_lock import SessionBusyError
from xuloom.models import ToolCall, model_response


class LifecycleBoundaryTests(AdapterFixture):
    async def saved_session(self, side_chat=None):
        async with self.engine() as engine:
            if side_chat:
                engine.tool_context['side_chat'] = side_chat
            self.adapter.script = [model_response(text='saved conversation')]
            await engine.run('Save fixture', sys_print_callback=lambda _: None)
            return engine.session_id

    async def start_command(self, engine):
        self.adapter.script = [model_response(tool_calls=[ToolCall('start', 'command_tool', {
            'argv': [sys.executable, '-c', 'import time;time.sleep(60)'], 'wait_ms': 0, 'timeout_ms': 65000})]),
            model_response(text='Background command started')]
        result = await engine.run('Start the owned fixture', sys_print_callback=lambda _: None)
        self.assertTrue(result.ok)
        manager = engine.tool_context['command_sessions']
        return manager, next(iter(manager.records.values()))

    async def test_idle_abort_stops_owned_command_and_preserves_receipt(self):
        async with self.engine() as engine:
            manager, row = await self.start_command(engine)
            self.assertTrue(await engine.request_abort())
            self.assertIsNotNone(row['process'].returncode)
            self.assertTrue(row['monitor'].done())
            self.assertEqual(manager.snapshot(row)['status'], 'cancelled')
            self.assertFalse(await engine.request_abort())

    async def test_load_refuses_live_commands_without_losing_owner_then_allows_cancelled(self):
        sid = await self.saved_session()
        async with self.engine() as engine:
            manager, row = await self.start_command(engine)
            previous_sid = engine.session_id
            try:
                with self.assertRaises(SessionBusyError):
                    engine.load_session(sid)
                self.assertEqual(engine.session_id, previous_sid)
                self.assertIs(engine.tool_context['command_sessions'], manager)
                self.assertTrue(engine.session_manager.owns_writer(previous_sid))
                await engine.request_abort()
                self.assertTrue(engine.load_session(sid))
                self.assertIsNotNone(row['process'].returncode)
            finally:
                await manager.close()

    async def test_stop_hook_is_bounded_and_failure_is_saved(self):
        self.adapter.script = [model_response(text='unchanged') for _ in range(7)]
        async with self.engine() as engine:
            engine._max_turns_override = 6
            engine.add_hook('Stop', lambda _: {'decision': 'block', 'reason': 'lint still fails'})
            result = await engine.run('Fix fixture', sys_print_callback=lambda _: None)
            self.assertEqual(result.reason, 'stop_hook_blocked')
            self.assertFalse(result.ok)
            self.assertTrue(result.persisted)
            self.assertEqual(len(self.adapter.requests), 3)
            self.assertEqual(engine.session_manager.load_session_state(engine.session_id)['metadata']['last_run_result']['reason'], result.reason)

    async def test_stop_hook_can_recover_and_new_task_has_a_fresh_retry_budget(self):
        async with self.engine() as engine:
            calls = []
            def hook(_):
                calls.append(None)
                return {'decision': 'retry', 'reason': 'try again'} if len(calls) % 3 else None
            engine.add_hook('Stop', hook)
            for _ in range(2):
                self.adapter.script = [model_response(text='answer') for _ in range(3)]
                self.assertTrue((await engine.run('Fixture', sys_print_callback=lambda _: None)).ok)
            self.assertEqual(len(calls), 6)

    async def test_plan_without_a_plan_is_not_reported_completed(self):
        self.adapter.script = [model_response(text='No plan produced') for _ in range(5)]
        async with self.engine() as engine:
            engine.set_mode('plan')
            result = await engine.run('Plan the implementation', sys_print_callback=lambda _: None)
            self.assertEqual(result.reason, 'plan_incomplete')
            self.assertFalse(result.ok)
            self.assertTrue(result.persisted)
            self.assertEqual(len(self.adapter.requests), 3)
            self.assertEqual(engine.get_mode(), 'plan')

    async def test_approved_plan_still_completes_normally(self):
        self.adapter.script = [model_response(tool_calls=[ToolCall('exit', 'exit_plan_mode', {})]), model_response(text='Approved plan')]
        async with self.engine() as engine:
            engine.set_mode('plan')
            engine.plan_manager.write_plan('Inspect, implement, verify.')
            engine.tool_context['plan_approval_callback'] = lambda _: 'allow'
            result = await engine.run('Submit this plan', sys_print_callback=lambda _: None)
            self.assertTrue(result.ok, result)
            self.assertEqual(engine.get_mode(), 'normal')

    async def test_configured_stop_hook_also_has_a_retry_limit(self):
        import json
        from pathlib import Path
        self.adapter.script = [model_response(text='unchanged') for _ in range(6)]
        async with self.engine() as engine:
            path = Path(engine.hook_manager.config_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({'StopHook': [{'behavior': 'block', 'content': 'fixture check failed'}]}))
            result = await engine.run('Fixture', sys_print_callback=lambda _: None)
            self.assertEqual(result.reason, 'stop_hook_blocked')
            self.assertEqual(len(self.adapter.requests), 3)

    async def test_model_save_failure_rolls_back_client_history_and_runtime(self):
        async with self.engine() as engine:
            self.adapter.script = [model_response(text='initial')]
            await engine.run('Save original', sys_print_callback=lambda _: None)
            engine.messages[-1]['content'] = [{'type': 'thinking', 'thinking': 'opaque', 'signature': 'sig'}, {'type': 'text', 'text': 'initial'}]
            before = copy.deepcopy(engine.messages)
            client, compactor, config = engine.client, engine.compactor, engine.config
            for failure in (False, OSError('fixture disk failure')):
                with self.subTest(failure=type(failure).__name__):
                    options = {'side_effect': failure} if isinstance(failure, Exception) else {'return_value': False}
                    with patch.object(engine, 'persist_session_state', **options), self.assertRaises(OSError):
                        engine.switch_model_runtime(model='replacement')
                    self.assertEqual(engine.primary_model, 'm')
                    self.assertIs(engine.client, client)
                    self.assertIs(engine.compactor, compactor)
                    self.assertEqual(engine.config, config)
                    self.assertEqual(engine.messages, before)
                    self.assertIs(engine.tool_context['messages'], engine.messages)
                    self.assertIs(engine.session_memory_manager.compactor, compactor)
                    self.assertNotIn(client, engine._retired_model_clients)
            engine.switch_model_runtime(model='replacement')
            self.assertEqual(engine.primary_model, 'replacement')
            self.assertEqual(engine.session_manager.load_session_state(engine.session_id)['metadata']['model_runtime']['primary_model'], 'replacement')
            self.assertFalse(any(b.get('type') == 'thinking' for b in engine.messages[-1]['content']))

    async def test_loading_ordinary_session_clears_side_chat_and_does_not_persist_old_parent(self):
        parent = {'parentSessionId': 'fixture-parent'}
        side = await self.saved_session(parent)
        ordinary = await self.saved_session()
        async with self.engine() as engine:
            self.assertTrue(engine.load_session(side))
            self.assertEqual(engine.tool_context['side_chat'], parent)
            self.assertTrue(engine.load_session(ordinary))
            self.assertNotIn('side_chat', engine.tool_context)
            self.adapter.script = [model_response(text='continued')]
            await engine.run('Continue ordinary conversation', sys_print_callback=lambda _: None)
            self.assertNotIn('side_chat', engine.session_manager.load_session_state(ordinary)['metadata'])
