"""History projections must not teach the model to fabricate executed tools."""
import copy
import json
import os
import shutil
import unittest
from unittest.mock import patch
import httpx
from openai import AsyncOpenAI

from tests.test_model_adapters import AdapterFixture
from xuloom.models import ToolCall, model_response
from xuloom.models.adapter import to_openai_messages
from xuloom.context.tool_history import validate_completion
from xuloom.core.storage import IOPath
from xuloom.features.content_replacement import ContentReplacementManager
from xuloom.protocols.dsml import ToolProtocolError


def forged_exchange(identity='call_never_executed', heading='Historical tool exchange', digest='a'*64):
    return (f'Now I will save the next result.[{heading} {identity}: file_write_tool; '
            'result_error=False; original arguments/result: C:/history/tool-history-' + digest +
            '.json. This is a saved receipt, not verification of the current filesystem state.]')


class ArchivedProtocolTests(AdapterFixture):
    async def test_malformed_archive_hash_is_still_not_an_executed_tool_call(self):
        for length in [1, 63, 64, 65]:
            with self.subTest(length=length), self.assertRaises(ToolProtocolError):
                validate_completion(forged_exchange(digest='a'*length), [])

    @unittest.skipUnless(os.name == 'nt', 'Windows long-path archive readback')
    async def test_long_path_archives_are_reused_by_read_only_projection(self):
        directory = self.root/'long-archives'
        manager = ContentReplacementManager(str(directory/('a'*85)/('b'*85)), 'session')
        messages = []
        for i in range(4):
            messages.extend([{'role': 'assistant', 'content': [{'type': 'tool_use', 'id': f'long-{i}',
                'name': 't', 'input': {'x': i}}]}, {'role': 'user', '_is_tool_result': True,
                'content': [{'type': 'tool_result', 'tool_use_id': f'long-{i}', 'content': 'evidence'*1000}]}])
        try:
            first = manager.project_history(messages, budget=1)
            self.assertNotEqual(first, messages)
            self.assertTrue(all(len(name) > 260 for name in manager.registry))
            with patch('xuloom.core.storage.atomic_text', side_effect=AssertionError('must not write during readback')):
                self.assertEqual(manager.project_history(messages, budget=1, persist=False), first)
        finally:
            self.assertTrue(directory.resolve().is_relative_to(self.root.resolve()))
            if IOPath(directory).exists(): shutil.rmtree(IOPath(directory))

    async def test_projected_history_preserves_calls_and_result_envelopes(self):
        async with self.engine() as engine:
            messages = [{'role': 'user', 'content': 'Preserve this objective.'}]
            for i in range(5):
                messages.extend([
                    {'role': 'assistant', 'content': [{'type': 'text', 'text': 'Working.'},
                        {'type': 'tool_use', 'id': f'old-{i}', 'name': 'file_write_tool',
                         'input': {'file_path': f'{i}.txt', 'content': 'payload'*1000}}]},
                    {'role': 'user', '_is_tool_result': True, 'content': [{'type': 'tool_result',
                        'tool_use_id': f'old-{i}', 'content': 'observation'*1000, 'is_error': i == 0}]}])
            original = copy.deepcopy(messages)
            projected = engine.content_replacement_manager.project_history(messages, budget=1000)
            self.assertEqual(messages, original)
            for i in range(5):
                self.assertEqual(projected[1+2*i], original[1+2*i])
                result = projected[2+2*i]['content'][0]
                self.assertEqual(result['type'], 'tool_result')
                self.assertEqual(result['tool_use_id'], f'old-{i}')
                self.assertEqual(result['is_error'], i == 0)
            self.assertLess(len(json.dumps(projected)), len(json.dumps(messages)))
            wire = to_openai_messages(projected)
            self.assertEqual([m['tool_call_id'] for m in wire if m['role'] == 'tool'], [f'old-{i}' for i in range(5)])
            self.assertEqual([m['tool_calls'][0]['id'] for m in wire if m.get('tool_calls')], [f'old-{i}' for i in range(5)])

    async def test_forged_receipt_is_repaired_without_replaying_completed_operations(self):
        self.adapter.script = [model_response(tool_calls=[ToolCall('once', 'file_write_tool', {
            'file_path': 'kept.txt', 'content': 'original'})]),
            model_response(text=forged_exchange()),
            model_response(tool_calls=[ToolCall('actual', 'file_write_tool', {
                'file_path': 'deliverable.md', 'content': 'actual delivery'})]), model_response(text='Done.')]
        async with self.engine() as engine:
            events = [e async for e in engine.submit_message('Complete the work.', sys_print_callback=lambda _: None)]
            self.assertTrue(events[-1]['result']['ok'])
            self.assertEqual(events[-1]['text'], 'Done.')
            self.assertEqual((self.root/'work/deliverable.md').read_text(), 'actual delivery')
            self.assertEqual((self.root/'work/kept.txt').read_text(), 'original')
            self.assertEqual(len(self.adapter.requests), 4)
            errors = [e for e in events if e['type'] == 'tool_protocol_error']
            self.assertEqual(len(errors), 1)
            self.assertIn('not executed', errors[0]['detail'])
            tools = [b for m in engine.messages for b in m.get('content', [])
                     if isinstance(b, dict) and b.get('type') == 'tool_use']
            self.assertEqual([b['id'] for b in tools], ['once', 'actual'])

    async def test_ordinary_answers_and_quoted_examples_do_not_trigger_repair(self):
        for text in ['Answer with no tools.', 'An example, not an action:\n```text\n'+forged_exchange()+'\n```']:
            self.adapter.requests.clear(); self.adapter.script = [model_response(text=text)]
            async with self.engine() as engine:
                result = await engine.run('Explain this example.', sys_print_callback=lambda _: None)
                self.assertTrue(result.ok)
                self.assertEqual(result.text, text)
            self.assertEqual(len(self.adapter.requests), 1)

    async def test_a_genuine_history_reference_and_user_supplied_literal_remain_answers(self):
        self.adapter.script = [model_response(tool_calls=[ToolCall('real-call', 'file_write_tool', {
            'file_path': 'kept.txt', 'content': 'saved'})]), model_response(text=forged_exchange('real-call'))]
        async with self.engine() as engine:
            result = await engine.run('Explain the existing receipts.', sys_print_callback=lambda _: None)
            self.assertTrue(result.ok)
            self.assertEqual(len(self.adapter.requests), 2)
        self.adapter.requests.clear(); literal = forged_exchange()
        self.adapter.script = [model_response(text=literal)]
        async with self.engine() as engine:
            result = await engine.run('Repeat this literal: '+literal, sys_print_callback=lambda _: None)
            self.assertTrue(result.ok)
            self.assertEqual(len(self.adapter.requests), 1)

    async def test_correction_respects_stop_and_never_claims_a_forged_write(self):
        self.adapter.script = [model_response(text=forged_exchange())]
        async with self.engine() as engine:
            async def stop(event):
                if event['type'] == 'tool_protocol_error': engine.abort_event.set()
            result = await engine._run_loop('Finish the work.', event_callback=stop, sys_print_callback=lambda _: None)
            self.assertEqual(result.reason, 'cancelled')
            self.assertEqual(len(self.adapter.requests), 1)
            self.assertFalse((self.root/'work/deliverable.md').exists())

    async def test_native_openai_stream_repairs_forged_receipt_then_executes_real_call(self):
        requests = []
        def serve(request):
            requests.append(json.loads(request.content))
            if len(requests) == 1:
                delta, reason = {'content': forged_exchange()}, 'stop'
            elif len(requests) == 2:
                delta, reason = {'tool_calls': [{'index': 0, 'id': 'real-write', 'type': 'function',
                    'function': {'name': 'file_write_tool', 'arguments': json.dumps({
                        'file_path': 'delivered.md', 'content': 'real output'})}}]}, 'tool_calls'
            else:
                delta, reason = {'content': 'Delivered.'}, 'stop'
            chunks = [{'choices': [{'index': 0, 'delta': delta, 'finish_reason': None}]},
                      {'choices': [{'index': 0, 'delta': {}, 'finish_reason': reason}]},
                      {'choices': [], 'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15}}]
            data = ''.join('data: '+json.dumps(c)+'\n\n' for c in chunks)+'data: [DONE]\n\n'
            return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=data.encode())
        async with self.engine(model_provider='openai', api_base_url='https://fixture.invalid/v1') as engine:
            await engine.client.close()
            engine.client = AsyncOpenAI(api_key='fixture', base_url=engine.api_base_url,
                http_client=httpx.AsyncClient(transport=httpx.MockTransport(serve)), max_retries=0)
            result = await engine.run('Deliver the requested work.', sys_print_callback=lambda _: None)
            self.assertTrue(result.ok, result.to_dict())
            self.assertEqual(result.text, 'Delivered.')
            self.assertEqual((self.root/'work/delivered.md').read_text(), 'real output')
            self.assertEqual(len(requests), 3)
            self.assertIn('not executed', json.dumps(requests[1]))
            self.assertEqual(engine.session_token_usage['output_tokens'], 15)

    async def test_broken_archive_does_not_remove_calls_or_plain_reasoning(self):
        async with self.engine() as engine:
            messages = []
            for i in range(4):
                messages.extend([{'role': 'assistant', '_openai_reasoning': {'content': 'private plain reasoning'*1000},
                    'content': [{'type': 'tool_use', 'id': f'pair-{i}', 'name': 't', 'input': {'value': i}}]},
                    {'role': 'user', '_is_tool_result': True, 'content': [{'type': 'tool_result',
                        'tool_use_id': f'pair-{i}', 'content': 'evidence'*1000}]}])
            with patch('xuloom.core.storage.atomic_text', side_effect=OSError('fixture archive unavailable')):
                self.assertEqual(engine.content_replacement_manager.project_history(messages, budget=1), messages)
