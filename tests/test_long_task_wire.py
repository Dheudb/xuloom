"""Native SDK/HTTP, compaction and restart acceptance against a loopback server."""
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import sys
import threading

from xuloom.context.compaction import compact
from xuloom.core.messages import create_assistant_message, create_user_message
from tests.test_model_adapters import AdapterFixture


class LongTaskWireTests(AdapterFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.responses, self.requests, self.errors = [], [], []
        fixture = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_POST(self):
                try:
                    assert self.path == '/v1/chat/completions'
                    assert self.headers.get('Authorization') == 'Bearer fixture'
                    body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                    assert all(not key.startswith('_') for message in body['messages'] for key in message)
                    fixture.requests.append(body)
                    if not body.get('stream'):
                        self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers()
                        self.wfile.write(json.dumps({'choices': [{'message': {'role': 'assistant',
                            'content': 'Only recent observations; earlier constraints omitted deliberately.'}}]}).encode())
                        return
                    assert fixture.responses, 'Unexpected extra native model request'
                    response = fixture.responses.pop(0)
                    self.send_response(200); self.send_header('Content-Type', 'text/event-stream'); self.end_headers()
                    if isinstance(response, dict):
                        delta, finish = {'tool_calls': [response]}, 'tool_calls'
                    else:
                        text = response[1] if isinstance(response, tuple) else response
                        delta, finish = {'content': text}, 'stop'
                    self.wfile.write(('data: '+json.dumps({'choices': [{'index': 0, 'delta': delta, 'finish_reason': None}]})+'\n\n').encode())
                    self.wfile.flush()
                    if isinstance(response, tuple):
                        self.close_connection = True
                        return  # EOF without a terminal marker after a real partial response.
                    self.wfile.write(('data: '+json.dumps({'choices': [{'index': 0, 'delta': {}, 'finish_reason': finish}]})+'\n\ndata: [DONE]\n\n').encode())
                except Exception as error:
                    fixture.errors.append(str(error))
                    self.send_error(500, 'Local fixture assertion failed')
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()

    async def asyncTearDown(self):
        try:
            await asyncio.to_thread(self.server.shutdown)
            self.server.server_close()
            self.server_thread.join(timeout=5)
            self.assertEqual(self.errors, [])
        finally:
            await super().asyncTearDown()

    def engine(self, **changes):
        return super().engine(model_provider='openai', api_key='fixture',
            api_base_url=f'http://127.0.0.1:{self.server.server_port}/v1', **changes)

    async def test_native_partial_stream_preserves_effect_and_goal_across_restart(self):
        marker = 'ORIGINAL_WIRE_GOAL_73_KEEP_KG_AND_DO_NOT_PUBLISH'
        self.responses = [{'index': 0, 'id': 'wire-once', 'type': 'function', 'function': {
            'name': 'command_tool', 'arguments': json.dumps({'argv': [sys.executable, '-c',
                "from pathlib import Path;p=Path('effect.txt');p.write_text(p.read_text()+'x' if p.exists() else 'x')"], 'wait_ms': 5000})}},
            ('cut', 'PARTIAL_RETAINED_73')]
        async with self.engine() as engine:
            result = await engine.run(marker, sys_print_callback=lambda _: None)
            self.assertFalse(result.ok)
            sid = engine.session_id
            self.assertIn('PARTIAL_RETAINED_73', str(engine.messages))
        self.assertEqual((self.root/'work/effect.txt').read_text(), 'x')
        self.assertEqual(len(self.requests), 2)
        self.responses = ['RESUMED_FROM_EXISTING_EFFECT']
        async with self.engine() as restored:
            self.assertTrue(restored.load_session(sid))
            result = await restored.run('Continue after inspecting existing results.', sys_print_callback=lambda _: None)
            self.assertTrue(result.ok, result.to_dict())
            self.assertFalse(restored.tool_context['command_sessions'].has_active())
        self.assertEqual((self.root/'work/effect.txt').read_text(), 'x')
        self.assertEqual(len(self.requests), 3)
        self.assertIn(marker, json.dumps(self.requests[-1]['messages']))
        self.assertIn('wire-once', json.dumps(self.requests[-1]['messages']))

    async def test_native_summary_requests_keep_original_constraints_after_two_compactions(self):
        marker = 'ORIGINAL_HTTP_COMPACTION_GOAL_74_UNITS_KG_NO_PUBLICATION'
        self.responses = ['INITIAL_CHECKPOINT']
        async with self.engine() as engine:
            await engine.run(marker, sys_print_callback=lambda _: None)
            engine._model_contract = {'context': {'window': 16384, 'keepRecent': 512, 'backend': 'summary'}}
            for round_number in range(2):
                for index in range(20):
                    engine.messages.extend([create_user_message(f'Continue stage {round_number}-{index}: '+'x'*1200),
                                            create_assistant_message('Local evidence '+'y'*1200)])
                engine._sync_message_context()
                self.assertTrue(await compact(engine, lambda _: None, force=True))
                boundary = next(m for m in engine.messages if m.get('_origin') == 'compaction_summary')
                self.assertTrue(marker in boundary['content'])
            sid = engine.session_id
        self.responses = ['CONTINUITY_CONFIRMED']
        async with self.engine() as restored:
            self.assertTrue(restored.load_session(sid))
            result = await restored.run('Continue the original objective.', sys_print_callback=lambda _: None)
            self.assertTrue(result.ok, result.to_dict())
        self.assertGreaterEqual(sum(not r.get('stream') for r in self.requests), 2)
        self.assertIn(marker, json.dumps(self.requests[-1]['messages']))

    async def test_history_projection_keeps_native_wire_tool_pairs_valid(self):
        from xuloom.core.messages import create_tool_result_message
        self.responses = ['Historical evidence remains available.']
        async with self.engine() as engine:
            for i in range(8):
                engine.messages.extend([create_assistant_message([{'type': 'tool_use', 'id': f'history-{i}',
                    'name': 'file_read_tool', 'input': {'file_path': 'fixture.txt', 'note': 'a'*3500}}]),
                    create_tool_result_message([{'type': 'tool_result', 'tool_use_id': f'history-{i}', 'content': 'b'*4000}])])
            engine._tool_result_budget_chars = 20000
            result = await engine.run('Review existing evidence only.', sys_print_callback=lambda _: None)
            self.assertTrue(result.ok, result.to_dict())
        self.assertEqual(len(self.requests), 1)
        messages = self.requests[0]['messages']
        calls = {call['id'] for m in messages for call in m.get('tool_calls', [])}
        results = {m['tool_call_id'] for m in messages if m['role'] == 'tool'}
        self.assertEqual(calls, results)
        self.assertEqual(calls, {'history-6', 'history-7'})
        self.assertIn('Historical tool exchange history-0', json.dumps(messages))
