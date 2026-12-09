"""Replay observed RC task input mistakes through the production execution path."""
import sys
from unittest.mock import AsyncMock, patch

from pydantic import ValidationError

from test_model_adapters import AdapterFixture
from xuloom.agents.agent_tool import AgentToolInput, SpawnAgentTool
from xuloom.core.tool_catalog import compact_definition
from xuloom.models import ToolCall, model_response
from xuloom.tools.command_tool import CommandInput, CommandTool


def results(request, tool_id=None):
    return [b for m in request.messages for b in m.get('content', [])
            if isinstance(b, dict) and b.get('type') == 'tool_result' and (tool_id is None or b.get('tool_use_id') == tool_id)]


class ObservedToolInputsTests(AdapterFixture):
    async def test_model_visible_command_contract_matches_foreground_default(self):
        definition = compact_definition(CommandTool().get_tool_definition())
        self.assertNotIn('10s', definition['description'])
        self.assertIn('foreground', definition['description'])
        fields = definition['input_schema']['properties']
        self.assertIn('command_id', fields['action']['description'])
        self.assertIn('stdin', fields['action']['description'])
        self.assertIn('start', fields['command_id']['description'])
        self.assertIn('null', fields['wait_ms']['description'])
        self.assertIn('deadline', fields['timeout_ms']['description'])

    async def test_large_wait_hint_executes_command_once_without_protocol_repair(self):
        self.adapter.script = [model_response(tool_calls=[ToolCall('once', 'command_tool', {
            'command': f'"{sys.executable}" -c "from pathlib import Path;p=Path(\'once.txt\');p.write_text(p.read_text()+\'x\' if p.exists() else \'x\')"',
            'wait_ms': 180000})]), model_response(text='Done.')]
        async with self.engine() as engine:
            events = []
            async for event in engine.submit_message('Run the saved local command once.', sys_print_callback=lambda _: None):
                events.append(event)
        self.assertEqual((self.root/'work/once.txt').read_text(), 'x')
        self.assertEqual(len(self.adapter.requests), 2)
        self.assertFalse(results(self.adapter.requests[1])[0].get('is_error'))
        self.assertNotIn('tool_protocol_error', [e['type'] for e in events])
        self.assertEqual(CommandInput(wait_ms=180000).wait_ms, 120000)
        self.assertIsNone(CommandInput(wait_ms=None).wait_ms)
        self.assertEqual(CommandInput(wait_ms=0).wait_ms, 0)

    async def test_large_agent_wait_hint_does_not_reject_result_lookup(self):
        self.adapter.script = [model_response(tool_calls=[ToolCall('lookup', 'agent_tool', {
            'action':'result', 'agent_id':'subagent-existing', 'timeout_ms':120000})]), model_response(text='Read result.')]
        async with self.engine() as engine:
            engine.activate_tools(['agent_tool'])
            tool = engine.available_tools['agent_tool']
            with patch.object(tool, '_manage_worker', AsyncMock(return_value='{"status":"completed","result":"saved"}')) as manage:
                result = await engine.run('Inspect the existing result.', sys_print_callback=lambda _:None)
            self.assertTrue(result.ok)
            self.assertEqual(manage.call_count, 1)
            self.assertEqual(manage.call_args.args[3], 60000)
        self.assertFalse(results(self.adapter.requests[1])[0].get('is_error'))
        self.assertEqual(AgentToolInput(timeout_ms=120000).timeout_ms, 60000)

    async def test_invalid_waits_still_rejected(self):
        for schema, field in ((CommandInput,'wait_ms'),(AgentToolInput,'timeout_ms')):
            for value in (-1, 1.5, 'not-a-wait'):
                with self.assertRaises(ValidationError): schema(**{field:value})

    async def test_identical_edit_reports_unchanged_without_writing(self):
        path = self.root/'work/kept.py'
        path.write_text('kept = 1\n',encoding='utf-8')
        before = path.stat().st_mtime_ns
        self.adapter.script = [model_response(tool_calls=[ToolCall('read','file_read_tool',{'file_path':'kept.py'})]),
            model_response(tool_calls=[ToolCall('same','file_edit_tool',{'file_path':'kept.py',
                'old_string':'kept = 1','new_string':'kept = 1'})]), model_response(text='Unchanged.')]
        async with self.engine() as engine:
            events=[]
            async for event in engine.submit_message('Inspect the requested replacement.',sys_print_callback=lambda _:None): events.append(event)
        receipt=results(self.adapter.requests[2], 'same')[0]
        self.assertFalse(receipt.get('is_error'), receipt)
        self.assertIn('write_applied: False',receipt['content'])
        self.assertIn('changed: False',receipt['content'])
        self.assertNotIn('tool_protocol_error',[e['type'] for e in events])
        self.assertNotIn('file_changed',[e['type'] for e in events])
        self.assertEqual(path.stat().st_mtime_ns,before)
        self.assertEqual(path.read_text(),'kept = 1\n')

    async def test_noop_does_not_claim_success_for_absent_text(self):
        (self.root/'work/kept.py').write_text('actual\n',encoding='utf-8')
        self.adapter.script=[model_response(tool_calls=[ToolCall('read','file_read_tool',{'file_path':'kept.py'})]),
            model_response(tool_calls=[ToolCall('same','file_edit_tool',{'file_path':'kept.py','old_string':'absent','new_string':'absent'})]),
            model_response(text='The requested text is absent.')]
        async with self.engine() as engine: await engine.run('Inspect text.',sys_print_callback=lambda _:None)
        receipt=results(self.adapter.requests[2], 'same')[0]
        self.assertTrue(receipt['is_error'])
        self.assertIn('not found',receipt['content'])

    async def test_noop_cannot_bypass_read_or_stale_file_guards(self):
        path=self.root/'work/kept.py';path.write_text('kept\n',encoding='utf-8')
        async with self.engine() as engine:
            edit=engine.available_tools['file_edit_tool']
            result=await edit(file_path=str(path),old_string='kept',new_string='kept')
            self.assertTrue(result['is_error'])
            await engine.available_tools['file_read_tool'](file_path=str(path))
            path.write_text('kept\nexternal change\n',encoding='utf-8')
            result=await edit(file_path=str(path),old_string='kept',new_string='kept')
            self.assertTrue(result['is_error'])
            self.assertIn('changed since',result['content'])
            self.assertEqual(path.read_text(),'kept\nexternal change\n')

    async def test_unknown_local_search_suggests_grep_without_dispatching(self):
        self.adapter.script=[model_response(tool_calls=[ToolCall('wrong','search_tool',{
            'query':'class KANLayer','path':'train.py','output_mode':'content'})]),model_response(text='Use a declared local search.')]
        async with self.engine() as engine:
            result=await engine.run('Inspect local code.',sys_print_callback=lambda _:None)
        receipt=results(self.adapter.requests[1])[0]
        self.assertTrue(result.ok)
        self.assertTrue(receipt['is_error'])
        self.assertIn('grep_tool',receipt['content'])
        self.assertIn('executed: False',receipt['content'])

    async def test_invalid_role_and_untargeted_cancel_are_not_guessed(self):
        tool=SpawnAgentTool()
        tool.context={'session_cwd':str(self.root/'work')}
        schema=compact_definition(tool.get_tool_definition())['input_schema']
        roles=next(v['enum'] for v in schema['properties']['subagent_type']['anyOf'] if v.get('type')=='string')
        self.assertIn('general-purpose',roles)
        self.assertNotIn('scientific',roles)
        self.assertIn('Unknown',tool.validate_input(subagent_type='scientific'))
        with self.assertRaises(ValidationError) as error: CommandInput(action='cancel')
        self.assertIn('action=list',str(error.exception))

    async def test_suggestions_do_not_disclose_disabled_tools(self):
        self.adapter.script=[model_response(tool_calls=[ToolCall('wrong','search_tool',{
            'query':'class KANLayer','path':'train.py','output_mode':'content'})]),model_response(text='Use an eligible tool.')]
        async with self.engine(disabled_tools={'grep_tool'}) as engine:
            await engine.run('Inspect local code.',sys_print_callback=lambda _:None)
        self.assertNotIn('grep_tool',results(self.adapter.requests[1])[0]['content'])

    async def test_large_wait_hint_does_not_change_process_deadline(self):
        async with self.engine() as engine:
            manager=engine.tool_context['command_sessions']
            with patch.object(manager,'start',AsyncMock(return_value='cmd-existing')) as start, patch.object(
                    manager,'poll',AsyncMock(return_value={'status':'completed','exit_code':0})), patch.object(
                    manager,'feedback',side_effect=lambda *args: args[2]):
                await engine.available_tools['command_tool'](argv=[sys.executable,'-c','print(1)'],wait_ms=180000,timeout_ms=999999)
            self.assertEqual(start.call_count,1)
            self.assertEqual(start.call_args.kwargs['timeout_ms'],999999)

