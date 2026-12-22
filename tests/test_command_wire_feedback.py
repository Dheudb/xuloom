"""Real request definitions and owned command output; no remote model calls."""
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from openai import AsyncOpenAI

from tests.test_model_adapters import AdapterFixture
from xuloom.core.command_contract import shell_name
from xuloom.core.tool_catalog import compact_definition
from xuloom.models import ToolCall, model_response
from xuloom.tools.command_tool import CommandTool
from xuloom.utils.command_sessions import CommandSessions


def receipt_blocks(request):
    return [b for m in request.messages for b in m.get('content', [])
            if isinstance(b, dict) and b.get('type') == 'tool_result']


def merged_command(marker):
    program = ("import sys;from pathlib import Path;Path('executions.txt').write_text('once');"
               "sys.stdout.write('P'*6000);sys.stdout.flush();sys.stderr.write(bytes("+
               str(list(marker.encode()))+").decode());sys.exit(3)")
    return '"'+sys.executable+'" -c "'+program+'" 2>&1'


class CommandWireFeedbackTests(AdapterFixture):
    async def test_default_full_and_core_requests_keep_the_actual_shell_contract(self):
        for edition in ['full', 'core']:
            self.adapter.requests.clear(); self.adapter.script = [model_response(text='LOCAL_ONLY')]
            async with self.engine(edition=edition) as engine:
                await engine.run('Inspect this local fixture.', sys_print_callback=lambda _: None)
                request = self.adapter.requests[-1]
                definition = next(d for d in request.tools if d['name'] == shell_name(engine))
                fields = definition['input_schema']['properties']
                self.assertIn('cmd.exe' if os.name == 'nt' else '/bin/sh', definition['description'])
                self.assertIn('multiline', str(fields).lower())
                self.assertIn('stdin', fields['command']['description'])
                self.assertIn('foreground', definition['description'])
                self.assertIn('command_id', definition['description'])
                self.assertIn('run_in_background', fields)
                self.assertIn('milliseconds', fields['timeout']['description'])
                self.assertNotIn('action', fields)
                self.assertIn('Platform:', request.system_prompt)
                self.assertEqual(len(self.adapter.requests), 1)

    async def test_posix_contract_does_not_inherit_windows_multiline_restrictions(self):
        with patch('xuloom.utils.shell.os', SimpleNamespace(name='posix')):
            definition = compact_definition(CommandTool().get_tool_definition())
        self.assertIn('/bin/sh', definition['description'])
        self.assertNotIn('cmd.exe', definition['description'])
        self.assertNotIn('one line', definition['input_schema']['properties']['command']['description'])

    async def test_merged_failure_reaches_model_once_and_archive_preserves_cursors(self):
        marker = 'REAL_EXCEPTION_AT_THE_END'
        self.adapter.script = [model_response(tool_calls=[ToolCall('merged', 'command_tool', {
            'command': merged_command(marker)})]), model_response(text='INSPECTED')]
        async with self.engine() as engine:
            await engine.run('Run only the synthetic local failure.', sys_print_callback=lambda _: None)
            blocks = receipt_blocks(self.adapter.requests[-1])
            self.assertTrue(blocks[-1]['is_error'])
            self.assertIn(marker, blocks[-1]['content'])
            self.assertEqual(len(self.adapter.requests), 2)
            self.assertEqual((self.root/'work/executions.txt').read_text(), 'once')
            manager = engine.tool_context['command_sessions']
            self.assertEqual(len(manager.records), 1)
            row = next(iter(manager.records.values()))
            original = manager.read(row['id'], engine.agent_id, 'stdout', 0, 4000)
            self.assertEqual(original['text'], 'P'*4000)
            self.assertEqual(original['next_offset'], 4000)
            self.assertTrue(original['has_more'])
            archives = list((self.root/'data').rglob('tool-result-*.txt'))
            self.assertEqual(len(archives), 1)
            saved = json.loads(archives[0].read_text(encoding='utf8'))
            self.assertEqual(saved['output'], original)
            self.assertIn(marker, saved['stdout_tail']['text'])
            self.assertEqual(saved['stderr_bytes'], 0)

    async def test_separate_stderr_and_stdout_final_diagnostics_both_survive_spilling(self):
        stdout_marker, stderr_marker = 'STDOUT_FINAL_FAILURE', 'STDERR_FINAL_FAILURE'
        program = ("import sys;sys.stdout.write('P'*6000+bytes("+str(list(stdout_marker.encode()))+
                   ").decode());sys.stderr.write('W'*6000+bytes("+str(list(stderr_marker.encode()))+").decode());sys.exit(2)")
        self.adapter.script = [model_response(tool_calls=[ToolCall('separate', 'command_tool', {
            'argv': [sys.executable, '-c', program]})]), model_response(text='INSPECTED')]
        async with self.engine() as engine:
            await engine.run('Local stream diagnosis.', sys_print_callback=lambda _: None)
        text = receipt_blocks(self.adapter.requests[-1])[-1]['content']
        self.assertIn(stdout_marker, text)
        self.assertIn(stderr_marker, text)
        self.assertLess(len(text), 4000)

    async def test_restore_reads_real_utf8_and_utf16_tails_without_replay(self):
        for encoding in ['utf-8', 'utf-16']:
            async with self.engine() as engine:
                manager = engine.tool_context['command_sessions']
                text = '😀汉字'*1000+'最终异常_END'
                identity = await manager.start(argv=[sys.executable, '-c',
                    'import sys;sys.stdout.buffer.write('+repr(text)+'.encode('+repr(encoding)+'));sys.exit(2)'],
                    cwd=str(self.root/'work'), owner=engine.agent_id)
                await manager.poll(identity, engine.agent_id, None)
                restored = CommandSessions(manager.root); restored.restore()
                feedback = restored.feedback(identity, engine.agent_id, restored.snapshot(restored.records[identity]), max_bytes=127)
                self.assertIn('最终异常_END', feedback['stdout_tail']['text'])
                self.assertTrue(text.endswith(feedback['stdout_tail']['text']))
                self.assertNotIn('\ufffd', feedback['stdout_tail']['text'])
                self.assertTrue(feedback['stdout_tail']['eof'])
                with self.assertRaises(ValueError): restored.feedback(identity, 'another-owner', feedback)
                self.assertNotIn('stdout_tail', json.loads((manager.root/(identity+'.json')).read_text(encoding='utf8')))

    async def test_successful_large_output_does_not_gain_a_failure_tail(self):
        async with self.engine() as engine:
            manager = engine.tool_context['command_sessions']
            identity = await manager.start(argv=[sys.executable,'-c',"print('P'*6000)"],
                cwd=str(self.root/'work'), owner=engine.agent_id)
            await manager.poll(identity, engine.agent_id, None)
            feedback = manager.feedback(identity, engine.agent_id, manager.snapshot(manager.records[identity]))
            self.assertNotIn('stdout_tail', feedback)
            self.assertEqual(feedback['output']['next_offset'],4000)

    async def test_tiny_failure_tails_do_not_violate_page_minimum(self):
        async with self.engine() as engine:
            manager = engine.tool_context['command_sessions']
            identity = await manager.start(argv=[sys.executable, '-c',
                "import sys;sys.stdout.write('X');sys.stderr.write('E');sys.exit(2)"],
                cwd=str(self.root/'work'), owner=engine.agent_id)
            await manager.poll(identity, engine.agent_id, None)
            row = manager.records[identity]
            feedback = manager.feedback(identity, engine.agent_id, manager.snapshot(row))
            self.assertEqual(feedback['stderr']['text'], 'E')
            feedback = manager.feedback(identity, engine.agent_id, manager.snapshot(row), stream='stderr')
            self.assertEqual(feedback['stdout_tail']['text'], 'X')

    async def test_native_sdk_wire_delivers_merged_failure_without_a_diagnostic_model_turn(self):
        marker = 'NATIVE_MERGED_FAILURE_END'; requests = []
        def serve(request):
            body=json.loads(request.content);requests.append(body)
            if len(requests)==1:
                delta={'tool_calls':[{'index':0,'id':'actual-command','type':'function','function':{
                    'name':'command_tool','arguments':json.dumps({'command':merged_command(marker)})}}]};reason='tool_calls'
            else:
                results=[m['content'] for m in body['messages'] if m['role']=='tool']
                self.assertIn(marker,str(results))
                delta={'content':'FAILURE_DIAGNOSED'};reason='stop'
            chunks=[{'choices':[{'index':0,'delta':delta,'finish_reason':None}]},
                    {'choices':[{'index':0,'delta':{},'finish_reason':reason}]}]
            data=''.join('data: '+json.dumps(c)+'\n\n' for c in chunks)+'data: [DONE]\n\n'
            return httpx.Response(200,headers={'content-type':'text/event-stream'},content=data.encode())
        async with self.engine(model_provider='openai',api_base_url='https://fixture.invalid/v1') as engine:
            await engine.client.close()
            engine.client=AsyncOpenAI(api_key='fixture',base_url=engine.api_base_url,
                http_client=httpx.AsyncClient(transport=httpx.MockTransport(serve)),max_retries=0)
            result=await engine.run('Run the local diagnostic.',sys_print_callback=lambda _:None)
            self.assertTrue(result.ok,result.to_dict())
            self.assertEqual(result.text,'FAILURE_DIAGNOSED')
            self.assertEqual(len(requests),2)
