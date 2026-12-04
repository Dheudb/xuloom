"""Regression tests for read-only plans, goal ownership and per-endpoint reasoning."""
import asyncio
import json
import unittest
from pathlib import Path
from tests.test_model_adapters import AdapterFixture
from tests import test_runtime_connections as runtime
from xuloom.models import ToolCall, model_response
from xuloom.features import goals
from xuloom.core.session_lock import SessionBusyError

class SessionOwnershipTests(AdapterFixture):
    async def test_reply_branch_retains_route_for_reasoning_preferences(self):
        from xuloom.core.session_branch import branch_snapshot
        async with self.engine(thinking_config={'type': 'disabled'}) as source:
            self.adapter.script = [model_response(text='saved reply')]
            await source.run('question', sys_print_callback=lambda _: None)
            raw = source.session_manager.load_session_state(source.session_id)
            messages, metadata = branch_snapshot(raw, {'turn': 1, 'text': 'saved reply'}, source.session_id)
        async with self.engine(thinking_config={'type': 'adaptive'}) as reader:
            self.assertTrue(reader.session_manager.save_session_state('branch', messages, metadata))
            self.assertTrue(reader.load_session('branch'))
            self.assertEqual(reader.get_thinking_config(), {'type': 'disabled'})

    async def test_read_only_load_preserves_live_owners_plan(self):
        async with self.engine() as owner:
            owner.plan_manager.write_plan('checkpoint plan')
            self.adapter.script=[model_response(text='saved')]
            await owner.run('save',sys_print_callback=lambda _:None)
            sid=owner.session_id
            owner.plan_manager.write_plan('LIVE UNCHECKPOINTED EDIT')
            path=Path(owner.plan_manager.plan_file_path)
            before=Path(owner.session_manager._session_path(sid)).read_bytes()
            self.assertTrue(owner.session_manager.owns_writer(sid))
            async with self.engine() as reader:
                self.assertTrue(reader.load_session(sid))
                self.assertFalse(reader.session_manager.owns_writer(sid))
                with self.assertRaises(SessionBusyError): reader.require_writer()
                self.assertEqual(path.read_text(),'LIVE UNCHECKPOINTED EDIT')
                self.assertEqual(Path(owner.session_manager._session_path(sid)).read_bytes(),before)

    async def test_waiting_goal_rejects_session_switch_and_keeps_result_in_source(self):
        async with self.engine() as target:
            self.adapter.script=[model_response(text='target saved')]
            await target.run('target task',sys_print_callback=lambda _:None)
            target_sid=target.session_id
        entered,release=asyncio.Event(),asyncio.Event()
        async def validate(_): entered.set();await release.wait();return False
        async def emit(_): pass
        async with self.engine() as owner:
            source=owner.session_id
            observed=[]
            async def next_round(request):
                observed.append(owner.session_id)
                return model_response(text='SOURCE_GOAL_RESULT')
            self.adapter.script=[model_response(tool_calls=[ToolCall('report','goal_report_tool',{
                'status':'complete','summary':'Fixture complete','evidence':['fixture']})]),model_response(text='first round done'),next_round]
            goals.create(owner,'SOURCE GOAL',['host validation'],rounds=2)
            task=asyncio.create_task(goals.run(owner,emit,validator=validate))
            try:
                await asyncio.wait_for(entered.wait(),8)
                self.assertFalse(owner.has_active_turn())
                self.assertFalse(task.done())
                with self.assertRaises(SessionBusyError):
                    owner.load_session(target_sid)
                self.assertEqual(owner.session_id,source)
                release.set()
                await asyncio.wait_for(task,8)
                saved=owner.session_manager.load_session_state(target_sid)
                self.assertEqual(observed,[source])
                self.assertNotIn('SOURCE_GOAL_RESULT',json.dumps(saved))
                self.assertNotEqual(source,target_sid)
            finally:
                release.set()
                if not task.done():task.cancel()
                await asyncio.gather(task,return_exceptions=True)

class RestoredReasoningTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=runtime.RuntimeConnectionTests.asyncSetUp
    asyncTearDown=runtime.RuntimeConnectionTests.asyncTearDown
    engine=runtime.RuntimeConnectionTests.engine
    async def test_restore_preserves_current_endpoint_reasoning(self):
        first=self.engine('old-endpoint')
        first.set_collaboration_mode('solo',persist=False)
        first.set_reasoning_options(effort='high')
        self.assertTrue((await first.run('save',sys_print_callback=lambda _:None)).ok)
        sid=first.session_id
        await first.aclose()
        second=self.engine('current-endpoint')
        second.set_collaboration_mode('solo',persist=False)
        second.set_reasoning_options(effort='low')
        self.assertTrue(second.load_session(sid))
        self.assertTrue((await second.run('continue',sys_print_callback=lambda _:None)).ok)
        self.assertEqual(self.records[-1]['path'],'/current-endpoint/v1/chat/completions')
        self.assertEqual(self.records[-1]['body']['reasoning_effort'],'low')
        self.assertEqual(second._api_key,'key-current-endpoint')

if __name__=='__main__':unittest.main(verbosity=2)
