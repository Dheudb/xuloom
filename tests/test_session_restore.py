"""Local regression coverage for atomic session restoration."""
import asyncio
import copy
import json
from pathlib import Path
from unittest.mock import patch

from tests.test_model_adapters import AdapterFixture
from xuloom.models import model_response


class SessionRestoreTests(AdapterFixture):
    async def saved(self, **options):
        async with self.engine(**options) as engine:
            self.adapter.script = [model_response(text='target answer')]
            await engine.run('target question', sys_print_callback=lambda _: None)
            return engine.session_id, Path(engine.session_manager._session_path(engine.session_id))

    async def test_failed_load_restores_early_and_late_state_and_writer(self):
        for field, value in [('execution_mode', 'invalid'), ('permissions', {'consecutive_denials': {'x': 'invalid'}}),
                             ('thinking', {'mode_overrides': 7}), ('session_memory', ['invalid'])]:
            with self.subTest(field=field):
                sid, path = await self.saved()
                payload = json.loads(path.read_text())
                payload['metadata'][field] = value
                path.write_text(json.dumps(payload), encoding='utf-8')
                before_target = path.read_bytes()
                async with self.engine() as engine:
                    self.adapter.script = [model_response(text='source answer')]
                    await engine.run('source question', sys_print_callback=lambda _: None)
                    engine.tool_context['side_chat'] = {'parentSessionId': 'source-parent'}
                    source_id = engine.session_id
                    original_messages, context = engine.messages, engine.tool_context
                    before = copy.deepcopy(engine._build_session_metadata())
                    client = engine.client
                    with self.assertRaises((ValueError, TypeError, AttributeError)):
                        engine.load_session(sid)
                    self.assertEqual(engine.session_id, source_id)
                    self.assertIs(engine.messages, original_messages)
                    self.assertIs(engine.tool_context, context)
                    self.assertIs(engine.client, client)
                    self.assertEqual(engine._build_session_metadata(), before)
                    self.assertTrue(engine.session_manager.owns_writer(source_id))
                    self.assertEqual(path.read_bytes(), before_target)
                    self.assertTrue(engine.persist_session_state())
                    self.assertEqual(path.read_bytes(), before_target)

    async def test_missing_history_keeps_owned_state_and_pending_memory(self):
        async with self.engine() as engine:
            self.adapter.script = [model_response(text='source')]
            await engine.run('source', sys_print_callback=lambda _: None)
            pending = asyncio.create_task(asyncio.sleep(60))
            engine.session_memory_manager._task = pending
            try:
                self.assertFalse(engine.load_session('missing-session'))
                await asyncio.sleep(0)  # Let cancellation settle; works on Python 3.10 too.
                self.assertFalse(pending.done())
                self.assertTrue(engine.session_manager.owns_writer(engine.session_id))
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

    async def test_model_runtime_and_config_change_together(self):
        sid, _ = await self.saved(model='model-B')
        async with self.engine(model='model-A') as engine:
            self.assertTrue(engine.load_session(sid))
            self.assertEqual(engine.primary_model, 'model-B')
            self.assertEqual(engine.config.model, 'model-B')
            self.assertEqual(engine.config.fallback_model, engine.fallback_model)
            self.adapter.script = [model_response(text='continued')]
            await engine.run('continue', sys_print_callback=lambda _: None)
            self.assertEqual(self.adapter.requests[-1].model, 'model-B')

    async def test_explicit_contract_requires_exact_connection_for_another_model(self):
        sid, _ = await self.saved(model='model-B')
        contract = {'context': {'window': 131072}, 'inputs': ['text', 'image']}
        async with self.engine(model='model-A', model_contract=contract) as engine:
            source = engine.session_id
            with self.assertRaisesRegex(ValueError, 'model|connection'):
                engine.load_session(sid)
            self.assertEqual(engine.session_id, source)
            self.assertEqual(engine.primary_model, 'model-A')
            self.assertEqual(engine._model_contract, contract)

    async def test_empty_saved_mode_overrides_clear_previous_settings(self):
        sid, path = await self.saved(thinking_config={'type': 'disabled'}, mode_thinking_overrides={'plan': {}})
        async with self.engine() as engine:
            engine.set_mode_thinking_config('normal', {'type': 'enabled', 'budget_tokens': 4096})
            self.assertTrue(engine.load_session(sid))
            self.assertEqual(engine.get_thinking_config(), {'type': 'disabled'})
            self.assertEqual(engine.mode_thinking_overrides, {})
            self.assertEqual(engine.tool_context['mode_thinking_overrides'], {})
            self.assertEqual(engine.config.mode_thinking_overrides, {})
            self.assertTrue(engine.persist_session_state())
            self.assertEqual(json.loads(path.read_text())['metadata']['thinking']['mode_overrides'], {})

    async def test_late_failure_keeps_plan_file_and_pending_memory(self):
        sid, path = await self.saved()
        payload = json.loads(path.read_text())
        payload['metadata']['plan']['content'] = 'target saved plan'
        path.write_text(json.dumps(payload), encoding='utf-8')
        from xuloom.features.plans import get_plan_file_path
        plan = Path(get_plan_file_path(sid)); plan.parent.mkdir(parents=True, exist_ok=True)
        plan.write_text('existing target plan', encoding='utf-8')
        async with self.engine() as engine:
            pending = asyncio.create_task(asyncio.sleep(60))
            engine.session_memory_manager._task = pending
            try:
                with patch('xuloom.core.continuation.restore', side_effect=ValueError('late failure')):
                    with self.assertRaisesRegex(ValueError, 'late failure'):
                        engine.load_session(sid)
                await asyncio.sleep(0)  # Let cancellation settle; works on Python 3.10 too.
                self.assertFalse(pending.done())
                self.assertEqual(plan.read_text(), 'existing target plan')
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

    async def test_changed_model_uses_only_matching_account_contract(self):
        sid, _ = await self.saved(model='model-B')
        cfg = {'model_connections': [{'id': 'account', 'provider': self.adapter.name, 'api_key': 'k',
            'base_url': '', 'model': 'model-A', 'models': ['model-A', 'model-B'],
            'model_inputs': {'model-B': ['text']}, 'model_context': {'model-B': {'window': 8192}}}]}
        contract = {'context': {'window': 131072}, 'inputs': ['text', 'image']}
        from xuloom.context.compaction import configured
        for key in ('wrong-account-key', 'k'):
            with self.subTest(key_matches=key == 'k'):
                cfg['model_connections'][0]['api_key'] = key
                async with self.engine(model='model-A', model_connection_id='account', model_contract=contract) as engine:
                    with patch('xuloom.agents.connections.load_config', return_value=cfg):
                        if key != 'k':
                            with self.assertRaisesRegex(ValueError, 'credentials'):
                                engine.load_session(sid)
                            self.assertEqual(engine.primary_model, 'model-A')
                        else:
                            self.assertTrue(engine.load_session(sid))
                            self.assertEqual(engine.config.model, 'model-B')
                            self.assertEqual(engine._input_contract('model-B'), ['text'])
                            self.assertEqual(configured(engine)['window'], 8192)
                            self.assertEqual(engine.config.model_contract, engine._model_contract)
                        self.assertEqual(engine._api_key, 'k')

    async def test_success_cancels_old_memory_only_after_restoring_target(self):
        sid, path = await self.saved()
        payload = json.loads(path.read_text())
        payload['metadata']['plan']['content'] = 'restored target plan'
        path.write_text(json.dumps(payload), encoding='utf-8')
        async with self.engine() as engine:
            engine.require_writer()
            old_sid = engine.session_id
            pending = asyncio.create_task(asyncio.sleep(60))
            engine.session_memory_manager._task = pending
            self.assertTrue(engine.load_session(sid))
            await asyncio.gather(pending, return_exceptions=True)
            self.assertTrue(pending.cancelled())
            self.assertFalse(engine.session_manager.owns_writer(old_sid))
            self.assertEqual(engine.plan_manager.get_plan(), 'restored target plan')
            self.assertEqual(engine.session_memory_manager.session_id, sid)
            self.assertTrue(engine.persist_session_state())

    async def test_plan_materialization_requires_writer_and_can_retry_after_disk_failure(self):
        sid, path = await self.saved()
        payload = json.loads(path.read_text())
        payload['metadata']['plan']['content'] = 'restored target plan'
        path.write_text(json.dumps(payload), encoding='utf-8')
        before = path.read_bytes()
        async with self.engine() as engine:
            self.assertTrue(engine.load_session(sid))
            plan = Path(engine.plan_manager.plan_file_path)
            self.assertFalse(plan.exists())
            self.assertEqual(engine.plan_manager.get_plan(), 'restored target plan')
            with patch('xuloom.core.storage.atomic_text', side_effect=OSError('fixture disk failure')):
                with self.assertRaisesRegex(OSError, 'fixture disk failure'):
                    engine.require_writer()
            self.assertFalse(engine.session_manager.owns_writer(sid))
            self.assertEqual(path.read_bytes(), before)
            self.assertFalse(plan.exists())
            self.assertEqual(engine.plan_manager.get_plan(), 'restored target plan')
            engine.require_writer()
            self.assertEqual(plan.read_text(), 'restored target plan')
            self.assertTrue(engine.session_manager.owns_writer(sid))
            engine.plan_manager.clear_plan()
            engine.require_writer()
            self.assertFalse(plan.exists())
            self.assertEqual(engine.plan_manager.get_plan(), '')
