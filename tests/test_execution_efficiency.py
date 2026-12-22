"""Production-loop regressions for protocol friction, foreground waits and wire history."""
import asyncio
import copy
import json
import sys
from pathlib import Path
from unittest.mock import patch

from pydantic import BaseModel
from tests.test_model_adapters import AdapterFixture
from xuloom.features.content_replacement import ContentReplacementManager
from xuloom.models import ToolCall, model_response
from xuloom.tools.base import BaseAgenticTool
from xuloom.tools.command_tool import CommandInput
from xuloom.utils.command_sessions import CommandSessions


class EvidenceInput(BaseModel):
    payload: str


class EvidenceTool(BaseAgenticTool):
    name = 'evidence_tool'
    description = 'Return a deterministic local observation.'
    input_schema = EvidenceInput
    is_read_only = True

    def __init__(self):
        super().__init__()
        self.calls = 0

    async def execute(self, payload):
        self.calls += 1
        return payload[:4000]


class EfficiencyTests(AdapterFixture):
    async def test_cosmetic_names_and_actions_execute_once_without_a_repair_turn(self):
        self.adapter.script = [model_response(tool_calls=[ToolCall('one', 'commandTool', {
            'action': 'start>', 'argv': [sys.executable, '-c',
                "from pathlib import Path;p=Path('once.txt');p.write_text(p.read_text()+'x' if p.exists() else 'x')"]})]),
            model_response(text='Saved.')]
        async with self.engine() as engine:
            result = await engine.run('Save the local fixture once.', sys_print_callback=lambda _: None)
            self.assertTrue(result.ok)
            self.assertEqual((self.root/'work/once.txt').read_text(), 'x')
            self.assertEqual(len(engine.tool_context['command_sessions'].records), 1)
        self.assertEqual(len(self.adapter.requests), 2)

    async def test_command_schema_exposes_exact_actions_and_normalizes_only_cosmetics(self):
        self.assertIn('poll', CommandInput.model_json_schema()['properties']['action']['enum'])
        for text in ['poll>', '**poll**', '`poll`']:
            self.assertEqual(CommandInput(action=text, command_id='cmd-'+'a'*32).action, 'poll')
        for text in ['poll or cancel', 'restart', 'poll;start']:
            with self.assertRaises(ValueError):
                CommandInput(action=text, command_id='cmd-'+'a'*32)

    async def test_alias_still_runs_the_existing_hook_before_any_side_effect(self):
        observed = []
        self.adapter.script = [model_response(tool_calls=[ToolCall('blocked', 'commandTool', {
            'command': 'echo NEVER'})]), model_response(text='Blocked.')]
        async with self.engine() as engine:
            def reject(payload):
                observed.append(payload['tool_name'])
                return {'decision': 'reject', 'reason': 'Fixture policy denies this tool.'}
            engine.add_hook('BeforeToolUse', reject)
            await engine.run('Inspect the policy.', sys_print_callback=lambda _: None)
            self.assertEqual(engine.tool_context['command_sessions'].records, {})
        self.assertEqual(observed, ['command_tool'])

    async def test_similar_or_ambiguous_names_never_dispatch(self):
        class OtherEvidence(EvidenceTool):
            name = 'evidencetool'
        first, second = EvidenceTool(), OtherEvidence()
        self.adapter.script = [model_response(tool_calls=[ToolCall('ambiguous', 'EvidenceTool', {'payload': 'x'}),
            ToolCall('fuzzy', 'file_read_world', {'file_path': 'private.txt'})]), model_response(text='No dispatch.')]
        async with self.engine(extra_tools=[first, second]) as engine:
            await engine.run('Inspect unavailable names.', sys_print_callback=lambda _: None)
        self.assertEqual((first.calls, second.calls), (0, 0))

    async def test_foreground_wait_removes_the_extra_model_poll_request(self):
        # Simulate expiration of the old 10s yield budget; the child is real.
        original = CommandSessions.poll
        started = asyncio.Event()
        async def simulated_wait(manager, identity, owner, wait_ms=0):
            started.set()
            if wait_ms == 10000:
                wait_ms = 0
            return await original(manager, identity, owner, wait_ms)
        async with self.engine() as engine:
            gate = self.root/'work/release'
            program = "from pathlib import Path\nimport time\nwhile not Path('release').exists():time.sleep(.01)\nPath('finished').write_text('done')"
            async def finish_or_poll(request):
                blocks = [b for m in request.messages for b in m.get('content', [])
                          if isinstance(b, dict) and b.get('type') == 'tool_result']
                receipt = json.loads(blocks[-1]['content'])
                if receipt['status'] == 'running':
                    return model_response(tool_calls=[ToolCall('poll', 'command_tool', {
                        'action': 'poll', 'command_id': receipt['id'], 'wait_ms': 120000})])
                return model_response(text='Finished.')
            self.adapter.script = [model_response(tool_calls=[ToolCall('start', 'command_tool', {
                'argv': [sys.executable, '-c', program]})]), finish_or_poll, model_response(text='Finished.')]
            async def release():
                await started.wait()
                await asyncio.sleep(.1)
                gate.write_text('go')
            releaser = asyncio.create_task(release())
            try:
                with patch.object(CommandSessions, 'poll', simulated_wait):
                    result = await asyncio.wait_for(engine.run('Finish the local command.', sys_print_callback=lambda _: None), 10)
                self.assertTrue(result.ok)
                self.assertEqual((self.root/'work/finished').read_text(), 'done')
                self.assertEqual(len(self.adapter.requests), 2)
                self.assertEqual(len(engine.tool_context['command_sessions'].records), 1)
            finally:
                releaser.cancel()
                await asyncio.gather(releaser, return_exceptions=True)

    async def test_foreground_wait_yields_to_new_input_without_killing_or_restarting_command(self):
        async with self.engine() as engine:
            manager = engine.tool_context['command_sessions']
            tool = engine.available_tools['command_tool']
            wake = asyncio.Event()
            tool.context['user_input_event'] = wake
            pending = asyncio.create_task(tool(argv=[sys.executable, '-c', 'import time;time.sleep(30)']))
            for _ in range(100):
                if manager.records:
                    break
                await asyncio.sleep(.01)
            wake.set()
            result = json.loads(await asyncio.wait_for(pending, 2))
            self.assertEqual(result['status'], 'running')
            self.assertEqual(result['wait_interrupted'], 'user_input')
            self.assertEqual(len(manager.records), 1)
            self.assertTrue(manager.has_active())
            await manager.cancel(result['id'], engine.agent_id)

    async def test_explicit_background_and_interactive_commands_still_yield(self):
        async with self.engine() as engine:
            tool = engine.available_tools['command_tool']
            for options in [{'wait_ms': 0}, {'keep_stdin_open': True}]:
                receipt = json.loads(await asyncio.wait_for(tool(argv=[sys.executable, '-c',
                    'import time;time.sleep(30)'], **options), 2))
                self.assertEqual(receipt['status'], 'running')
                await engine.tool_context['command_sessions'].cancel(receipt['id'], engine.agent_id)

    async def test_unconfirmed_reply_does_not_start_auxiliary_model_work(self):
        self.adapter.script = [model_response(text="candidate")]
        async with self.engine() as engine:
            save = engine._persist_checkpoint

            async def fail_final():
                if (getattr(engine, "last_run_result", None) or {}).get("reason") == "completed":
                    return False
                return await save()

            with patch.object(engine, "_persist_checkpoint", fail_final), \
                    patch.object(engine.session_memory_manager, "maybe_extract") as summary, \
                    patch.object(engine.memory_extractor, "maybe_extract") as memory:
                result = await engine.run("write a reply", sys_print_callback=lambda _: None)
                self.assertEqual(result.reason, "persistence_error")
                summary.assert_not_called()
                memory.assert_not_called()

    async def test_wire_history_budget_saves_input_and_keeps_raw_history_and_restart(self):
        evidence = EvidenceTool()
        payload = 'MEASURED_DATA_' + '0123456789'*600
        self.adapter.script = [model_response(tool_calls=[ToolCall(f'obs-{i}', 'evidence_tool', {
            'payload': payload+str(i)})]) for i in range(8)] + [model_response(text='Evidence gathered.')]
        async with self.engine(extra_tools=[evidence]) as engine:
            engine._tool_result_budget_chars = 20000
            result = await engine.run('Keep units kg; do not publish. Gather the local observations.', sys_print_callback=lambda _: None)
            self.assertTrue(result.ok)
            wire = json.dumps(self.adapter.requests[-1].messages, ensure_ascii=False)
            raw = json.dumps(engine.messages, ensure_ascii=False)
            # Calls retain exact arguments: only old results/plain reasoning may
            # shrink. Correct protocol boundaries take precedence over the ratio.
            self.assertLess(len(wire), len(raw)*.8)
            self.assertEqual([b for m in self.adapter.requests[-1].messages for b in m.get('content', [])
                if isinstance(b, dict) and b.get('type') == 'tool_use'],
                [b for m in engine.messages for b in m.get('content', [])
                if isinstance(b, dict) and b.get('type') == 'tool_use'])
            self.assertIn('Keep units kg; do not publish.', wire)
            self.assertIn(payload+'7', wire)  # current evidence remains complete
            self.assertEqual(evidence.calls, 8)
            self.assertEqual(sum(b.get('type') == 'tool_use' for m in engine.messages
                for b in m.get('content', []) if isinstance(b, dict)), 8)
            archives = [p for p in engine.content_replacement_manager.registry if Path(p).name.startswith('tool-history-')]
            self.assertTrue(archives)
            for path in archives:
                saved = json.loads(Path(path).read_text(encoding='utf8'))
                self.assertIn('tool_use', saved)
                self.assertIn('tool_result', saved)
            sid = engine.session_id
            before_files = set(archives)
        self.adapter.script = [model_response(text='The saved evidence is still available.')]
        async with self.engine(extra_tools=[EvidenceTool()]) as restored:
            restored._tool_result_budget_chars = 20000
            self.assertTrue(restored.load_session(sid))
            with patch.object(restored, '_execute_tool_wrapper', wraps=restored._execute_tool_wrapper) as execute:
                await restored.run('Review existing evidence only.', sys_print_callback=lambda _: None)
                execute.assert_not_called()
            after_files = {p for p in restored.content_replacement_manager.registry if Path(p).name.startswith('tool-history-')}
            self.assertEqual(before_files, after_files)
            self.assertIn('Keep units kg; do not publish.', str(self.adapter.requests[-1].messages))

    async def test_projection_never_rewrites_human_input_pending_calls_or_signed_content(self):
        manager = ContentReplacementManager(base_dir=str(self.root/'archives'), session_id='safe')
        messages = [{'role': 'user', 'content': 'ORIGINAL_GOAL_'+('x'*3000)},
            {'role': 'assistant', 'content': [{'type': 'thinking', 'thinking': 'signed', 'signature': 'SIG'},
                {'type': 'tool_use', 'id': 'signed', 'name': 'evidence_tool', 'input': {'payload': 'a'*3000}}]},
            {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'signed', 'content': 'b'*3000}]},
            {'role': 'assistant', 'content': [{'type': 'tool_use', 'id': 'pending', 'name': 'evidence_tool', 'input': {'payload': 'c'*3000}}]}]
        messages.append({'role': 'assistant', '_openai_reasoning': {'encrypted_content': 'OPAQUE'},
            'content': [{'type': 'text', 'text': '[Historical tool exchange literal model text]'}]})
        original = copy.deepcopy(messages)
        projected = manager.project_history(messages, budget=1000)
        self.assertEqual(messages, original)
        self.assertEqual(projected, original)

    async def test_plain_provider_reasoning_is_archived_once_with_old_exchanges(self):
        manager = ContentReplacementManager(base_dir=str(self.root/'archives'), session_id='reasoning')
        messages = [{'role': 'user', 'content': 'Keep the original goal.'}]
        for index in range(6):
            messages.extend([{'role': 'assistant', '_openai_reasoning': {
                'connection': ['openai', 'fixture'], 'model': 'm', 'content': 'observed reasoning '*300},
                'content': [{'type': 'tool_use', 'id': f'r-{index}', 'name': 'evidence_tool', 'input': {'payload': 'a'*4000}}]},
                {'role': 'user', '_is_tool_result': True, 'content': [{'type': 'tool_result', 'tool_use_id': f'r-{index}', 'content': 'b'*4000}]}])
        original = copy.deepcopy(messages)
        projected = manager.project_history(messages, budget=20000)
        self.assertLess(len(json.dumps(projected)), len(json.dumps(original))*.65)
        self.assertEqual(messages, original)
        self.assertNotIn('_openai_reasoning', projected[1])
        self.assertIn('_openai_reasoning', projected[-2])
        self.assertTrue(any('reasoning_content' in json.loads(Path(path).read_text(encoding='utf8'))
            for path in manager.registry))

    async def test_failed_or_tampered_archive_keeps_original_evidence_inline(self):
        manager = ContentReplacementManager(base_dir=str(self.root/'archives'), session_id='failure')
        messages = [{'role': 'user', 'content': 'Keep the original goal.'}]
        for i in range(5):
            messages.extend([{'role': 'assistant', 'content': [{'type': 'tool_use', 'id': f'failure-{i}',
                'name': 'evidence_tool', 'input': {'payload': 'a'*4000}}]},
                {'role': 'user', '_is_tool_result': True, 'content': [{'type': 'tool_result',
                    'tool_use_id': f'failure-{i}', 'content': 'b'*4000, 'is_error': True}]}])
        with patch('xuloom.core.storage.atomic_text', side_effect=OSError('fixture disk unavailable')):
            self.assertEqual(manager.project_history(messages, budget=1000), messages)
        self.assertEqual(manager.registry, {})
        manager.project_history(messages, budget=1000)
        for name in manager.registry:
            Path(name).write_text('CORRUPTED', encoding='utf8')
        self.assertEqual(manager.project_history(messages, budget=1000), messages)
        self.assertEqual(manager.project_history(messages, budget=1000, persist=False), messages)

    async def test_small_exchanges_do_not_create_useless_archives(self):
        manager = ContentReplacementManager(base_dir=str(self.root/'archives'), session_id='small')
        messages = []
        for i in range(10):
            messages.extend([{'role': 'assistant', 'content': [{'type': 'tool_use', 'id': str(i), 'name': 't', 'input': {}}]},
                {'role': 'user', '_is_tool_result': True, 'content': [{'type': 'tool_result', 'tool_use_id': str(i), 'content': 'ok'}]}])
        self.assertEqual(manager.project_history(messages, budget=1), messages)
        self.assertEqual(manager.registry, {})
        self.assertFalse(Path(manager.get_session_dir()).exists())

    async def test_literal_sequence_action_is_never_cosmetically_rewritten(self):
        async with self.engine() as engine:
            for name, action in [('commandTool', 'start'), ('command_tool', 'start>')]:
                receipt = await engine._execute_tool_wrapper({'id': name, 'name': name,
                    '_literal_input': True, 'input': {'action': action, 'command': 'echo NEVER'}}, sys_print_callback=lambda _: None)
                self.assertTrue(receipt['is_error'])
            self.assertEqual(engine.tool_context['command_sessions'].records, {})

    async def test_real_queued_input_wakes_foreground_wait_without_restarting_it(self):
        self.adapter.script = [model_response(tool_calls=[ToolCall('foreground', 'command_tool', {
            'argv': [sys.executable, '-c', 'import time;time.sleep(30)']})]), model_response(text='New direction received.')]
        async with self.engine() as engine:
            running = asyncio.create_task(engine.run('Start the local command.', sys_print_callback=lambda _: None))
            manager = engine.tool_context['command_sessions']
            for _ in range(200):
                if manager.has_active():
                    break
                await asyncio.sleep(.01)
            self.assertTrue(manager.has_active())
            engine.queue_input('Do not restart; retain the existing command.')
            result = await asyncio.wait_for(running, 5)
            self.assertTrue(result.ok)
            self.assertEqual(len(manager.records), 1)
            self.assertIn('Do not restart; retain the existing command.', str(self.adapter.requests[-1].messages))
            self.assertEqual(len(self.adapter.requests), 2)
