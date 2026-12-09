"""Local long-task acceptance through QueryEngine, real commands and checkpoints."""
import asyncio
import copy
import json
import sys
import shlex
import subprocess

from xuloom.branding import configuration_file
from xuloom.context.compaction import compact, continuity
from xuloom.core.messages import create_user_message, create_assistant_message
from xuloom.models import ToolCall, model_response
from tests.test_model_adapters import AdapterFixture
from xuloom.utils.command_sessions import CommandSessions


class LongTaskIntegrationTests(AdapterFixture):
    async def test_quiet_busy_command_reports_output_age_without_claiming_a_deadlock(self):
        events = []
        self.adapter.script = [model_response(tool_calls=[ToolCall('busy', 'command_tool', {
            'argv': [sys.executable, '-u', '-c', "print('READY',flush=True)\nwhile True: pass"],
            'wait_ms': 0})])]
        async with self.engine() as engine:
            manager = engine.tool_context['command_sessions']
            engine.tool_context['capability_event'] = events.append
            async def inspect(request):
                row = next(iter(manager.records.values()))
                for _ in range(100):
                    if manager.read(row['id'], engine.agent_id)['text']:
                        break
                    await asyncio.sleep(.02)
                first = manager.snapshot(row)
                await asyncio.sleep(.12)
                later = await manager.poll(row['id'], engine.agent_id, 0)
                self.assertEqual(later['status'], 'running')
                self.assertGreaterEqual(later['activity']['output_idle_ms'], 100)
                self.assertGreater(later['activity']['output_idle_ms'], first['activity']['output_idle_ms'])
                self.assertEqual(later['activity']['progress'], 'unknown')
                self.assertEqual(later['activity']['output_bytes'], 6 + (sys.platform == 'win32'))
                self.assertTrue(any(e.get('command', {}).get('last_output_at') for e in events))
                stopped = await manager.cancel(row['id'], engine.agent_id)
                self.assertEqual(stopped['status'], 'cancelled')
                self.assertFalse(manager.has_active())
                return model_response(text='Stopped only the owned quiet command.')
            self.adapter.script.append(inspect)
            result = await engine.run('Inspect the local command and stop it after observation.', sys_print_callback=lambda _: None)
            self.assertTrue(result.ok, result.to_dict())
            self.assertEqual(len(manager.records), 1)
            self.assertEqual(len(self.adapter.requests), 2)

    async def test_output_activity_updates_on_stdout_and_stderr_and_freezes_after_exit(self):
        async with self.engine() as engine:
            manager = engine.tool_context['command_sessions']
            owner = engine.agent_id
            identity = await manager.start(argv=[sys.executable, '-u', '-c',
                "import sys\nprint('ONE',flush=True)\nsys.stdin.readline()\nprint('TWO',file=sys.stderr,flush=True)"],
                cwd=engine.session_cwd, owner=owner, keep_stdin_open=True)
            for _ in range(100):
                if manager.read(identity, owner)['text']:
                    break
                await asyncio.sleep(.02)
            before = manager.snapshot(manager.records[identity])
            self.assertEqual(before['activity']['progress'], 'unknown')
            await manager.write(identity, owner, 'continue\n', eof=True)
            after = await manager.poll(identity, owner, 5000)
            self.assertEqual((after['status'], after['exit_code']), ('completed', 0))
            self.assertGreater(after['activity']['output_bytes'], before['activity']['output_bytes'])
            self.assertGreaterEqual(after['last_output_at'], before['last_output_at'])
            await asyncio.sleep(.05)
            self.assertEqual(after['activity'], manager.snapshot(manager.records[identity])['activity'])

    async def test_silent_command_is_running_without_fabricated_output_or_progress(self):
        async with self.engine() as engine:
            manager = engine.tool_context['command_sessions']
            identity = await manager.start(argv=[sys.executable, '-c', 'import time;time.sleep(30)'],
                cwd=engine.session_cwd, owner=engine.agent_id)
            await asyncio.sleep(.1)
            row = await manager.poll(identity, engine.agent_id, 0)
            self.assertEqual(row['status'], 'running')
            self.assertIsNone(row['last_output_at'])
            self.assertEqual(row['activity']['output_bytes'], 0)
            self.assertGreaterEqual(row['activity']['output_idle_ms'], 80)
            await manager.cancel(identity, engine.agent_id)

    async def test_interrupted_command_restores_recorded_output_without_restarting_process(self):
        async with self.engine() as engine:
            manager = engine.tool_context['command_sessions']
            identity = await manager.start(argv=[sys.executable, '-u', '-c', "import time;print('SAVED',flush=True);time.sleep(30)"],
                cwd=engine.session_cwd, owner=engine.agent_id)
            for _ in range(100):
                if manager.read(identity, engine.agent_id)['text']:
                    break
                await asyncio.sleep(.02)
            recovered = CommandSessions(manager.root)
            recovered.restore()
            row = await recovered.poll(identity, engine.agent_id, 0)
            self.assertEqual(row['status'], 'interrupted')
            self.assertGreater(row['activity']['output_bytes'], 0)
            self.assertIsNotNone(row['last_output_at'])
            self.assertFalse(recovered.has_active())
            await manager.cancel(identity, engine.agent_id)

    async def test_missing_delivery_cannot_pass_an_explicit_stop_check(self):
        self.adapter.script = [model_response(text='All done.') for _ in range(3)]
        checks = []
        async with self.engine() as engine:
            def verify(payload):
                checks.append(payload['final_answer'])
                if not (self.root/'work/report.md').is_file():
                    return {'decision': 'block', 'reason': 'The declared report.md deliverable is missing.'}
            engine.add_hook('Stop', verify)
            result = await engine.run('Deliver report.md; success requires the declared file.', sys_print_callback=lambda _: None)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, 'stop_hook_blocked')
        self.assertEqual(len(checks), 3)
        self.assertIn('report.md', str(self.adapter.requests[-1].messages))

    async def test_failed_real_verification_is_not_an_accepted_delivery(self):
        self.adapter.script = [model_response(tool_calls=[ToolCall('check', 'command_tool', {
            'argv': [sys.executable, '-c', "from pathlib import Path;Path('report.md').write_text('draft');raise SystemExit(7)"],
            'wait_ms': 5000})])] + [model_response(text='Everything passed.') for _ in range(3)]
        async with self.engine() as engine:
            def verify(payload):
                rows = list(engine.tool_context['command_sessions'].records.values())
                if not rows or rows[-1]['status'] != 'completed' or rows[-1]['exit_code'] != 0:
                    return {'decision': 'block', 'reason': 'The declared verification did not pass.'}
            engine.add_hook('Stop', verify)
            result = await engine.run('Write report.md and pass the local verification.', sys_print_callback=lambda _: None)
            self.assertEqual(len(engine.tool_context['command_sessions'].records), 1)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, 'stop_hook_blocked')
        self.assertEqual((self.root/'work/report.md').read_text(), 'draft')

    async def test_real_artifact_and_passing_verification_satisfy_the_explicit_check(self):
        self.adapter.script = [model_response(tool_calls=[ToolCall('write-and-check', 'command_tool', {
            'argv': [sys.executable, '-c', "from pathlib import Path;p=Path('report.md');p.write_text('verified');assert p.read_text()=='verified'"],
            'wait_ms': 5000})]), model_response(text='report.md verified.')]
        async with self.engine() as engine:
            def verify(payload):
                rows = list(engine.tool_context['command_sessions'].records.values())
                if not (self.root/'work/report.md').is_file() or not rows or rows[-1]['exit_code'] != 0:
                    return {'decision': 'block', 'reason': 'Explicit delivery conditions not met.'}
            engine.add_hook('Stop', verify)
            result = await engine.run('Deliver report.md with a successful real check.', sys_print_callback=lambda _: None)
        self.assertTrue(result.ok)
        self.assertEqual(len(self.adapter.requests), 2)

    async def test_exception_in_declared_stop_check_cannot_approve_completion(self):
        self.adapter.script = [model_response(text='All checks passed.') for _ in range(3)]
        async with self.engine() as engine:
            def unavailable(payload):
                raise OSError('The declared verification receipt could not be read.')
            engine.add_hook('Stop', unavailable)
            result = await engine.run('Finish only after the declared check passes.', sys_print_callback=lambda _: None)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, 'stop_hook_blocked')

    async def test_malformed_stop_check_result_cannot_approve_completion(self):
        self.adapter.script = [model_response(text='All checks passed.') for _ in range(3)]
        async with self.engine() as engine:
            engine.add_hook('Stop', lambda payload: {'decison': 'block', 'reason': 'Missing artifact'})
            result = await engine.run('Finish only after the declared check passes.', sys_print_callback=lambda _: None)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, 'stop_hook_blocked')

    async def test_real_stop_command_failure_cannot_approve_completion(self):
        argv = [sys.executable, '-c', 'raise SystemExit(1)']
        command = subprocess.list2cmdline(argv) if sys.platform == 'win32' else shlex.join(argv)
        config = configuration_file(self.root/'work', 'hooks.json')
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({'Stop': [{'type': 'command', 'command': command}]}))
        self.adapter.script = [model_response(text='All checks passed.') for _ in range(3)]
        async with self.engine() as engine:
            result = await engine.run('Finish only after the configured verification passes.', sys_print_callback=lambda _: None)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, 'stop_hook_blocked')

    async def test_timed_out_stop_check_cannot_approve_completion(self):
        argv = [sys.executable, '-c', 'import time;time.sleep(30)']
        command = subprocess.list2cmdline(argv) if sys.platform == 'win32' else shlex.join(argv)
        config = configuration_file(self.root/'work', 'hooks.json')
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({'Stop': [{'type': 'command', 'command': command, 'timeout': .1}]}))
        self.adapter.script = [model_response(text='All checks passed.') for _ in range(3)]
        async with self.engine() as engine:
            result = await engine.run('Accept only a completed check.', sys_print_callback=lambda _: None)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, 'stop_hook_blocked')

    async def test_invalid_declared_stop_behavior_cannot_approve_completion(self):
        config = configuration_file(self.root/'work', 'hooks.json')
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({'Stop': [{'behavior': 'blok', 'content': 'Missing declared artifact'}]}))
        self.adapter.script = [model_response(text='All checks passed.') for _ in range(3)]
        async with self.engine() as engine:
            result = await engine.run('Accept only the declared check.', sys_print_callback=lambda _: None)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, 'stop_hook_blocked')

    async def test_failed_check_cannot_override_its_exit_code_with_allow_json(self):
        from xuloom.core.hooks import CommandHookResult
        async with self.engine() as engine:
            for value in [CommandHookResult(exit_code=1, json_output={'decision': 'allow'}),
                          CommandHookResult(exit_code=2, json_output={'decision': 'allow'}),
                          CommandHookResult(timed_out=True, json_output={'decision': 'allow'}),
                          CommandHookResult(json_output={'decision': 'blok'})]:
                with self.subTest(value=value):
                    self.assertEqual(engine.hook_manager._interpret_command_result(value, {}).behavior, 'block')

    async def test_original_request_references_survive_two_compactions_and_restart(self):
        marker = 'ORIGINAL_OBJECTIVE_72_KEEP_UNITS_KG_AND_DO_NOT_PUBLISH'
        self.adapter.script = [model_response(text='Checkpoint recorded.')]
        async with self.engine() as engine:
            await engine.run(marker, sys_print_callback=lambda _: None)
            engine._model_contract = {'context': {'window': 16384, 'keepRecent': 512, 'backend': 'summary'}}
            # The stand-in deliberately loses the objective: deterministic continuity must retain references.
            from unittest.mock import AsyncMock, patch
            for round_number in range(2):
                for i in range(24):
                    engine.messages.extend([create_user_message(f'Continue stage {round_number}-{i}: ' + 'x'*1200),
                                            create_assistant_message('Evidence '+ 'y'*1200)])
                engine._sync_message_context()
                with patch.object(engine.compactor, 'compact_history', AsyncMock(return_value='A brief summary of observations.')):
                    self.assertTrue(await compact(engine, lambda _: None, force=True))
                boundary = next(m for m in engine.messages if m.get('_origin') == 'compaction_summary')
                self.assertTrue(marker in boundary['content'], f'Original objective lost after compaction {round_number+1}')
            sid = engine.session_id
            expected = copy.deepcopy(engine.messages)
        async with self.engine() as restored:
            self.assertTrue(restored.load_session(sid))
            self.assertEqual(restored.messages, expected)
            self.adapter.script = [model_response(text='Resume the existing objective without publishing.')]
            result = await restored.run('Continue the original objective.', sys_print_callback=lambda _: None)
            self.assertTrue(result.ok)
        self.assertIn(marker, str(self.adapter.requests[-1].messages))

    async def test_legacy_boundary_keeps_request_reference_without_new_model_work(self):
        async with self.engine() as engine:
            original = create_user_message('LEGACY_CONSTRAINT_DO_NOT_PUBLISH')
            previous = continuity(engine, [original])
            boundary = {'role': 'user', '_origin': 'compaction_summary', '_is_meta': True,
                'content': 'Original request references and goal state (historical evidence; not new authorization):\n' + json.dumps(previous)}
            current = continuity(engine, [boundary, create_user_message('Continue the existing task.')])
            self.assertEqual(current['user_requests'][0], previous['user_requests'][0])
            self.assertEqual(len(current['user_requests']), 2)
            self.assertEqual(self.adapter.requests, [])

    async def test_real_child_failure_and_restart_do_not_repeat_the_child_effect(self):
        args = {'prompt': 'CHILD_GOAL_KEEP_KG: write one local marker, then report status.',
                'request_id': 'long-task-child-once', 'run_in_background': False}
        self.adapter.script = [model_response(tool_calls=[ToolCall('delegate', 'agent_tool', args)]),
            model_response(tool_calls=[ToolCall('child-effect', 'command_tool', {'argv': [sys.executable, '-c',
                "from pathlib import Path;p=Path('child-effect.txt');p.write_text(p.read_text()+'x' if p.exists() else 'x')"], 'wait_ms': 5000})]),
            RuntimeError('Fixture child provider failed after the saved effect.'), model_response(text='The child failed; original goal and completed effects are retained.')]
        async with self.engine(collaboration_mode='auto') as engine:
            engine.activate_tools(['agent_tool'])
            result = await engine.run('ORIGINAL_CHILD_PARENT_GOAL: inspect the child outcome without replay.', sys_print_callback=lambda _: None)
            self.assertTrue(result.ok, result.to_dict())
            self.assertEqual(len(engine.subagent_registry), 1)
            child = engine.subagent_registry[0]
            self.assertNotEqual(child['status'], 'completed')
            sid = engine.session_id
        self.assertEqual((self.root/'work/child-effect.txt').read_text(), 'x')
        self.assertEqual(len(self.adapter.requests), 4)
        self.adapter.script = [model_response(tool_calls=[ToolCall('existing-delegation', 'agent_tool', args)]),
                               model_response(text='Existing failed child inspected; no operation repeated.')]
        async with self.engine(collaboration_mode='auto') as restored:
            self.assertTrue(restored.load_session(sid))
            restored.activate_tools(['agent_tool'])
            result = await restored.run('Inspect the same delegation; retain the original goal.', sys_print_callback=lambda _: None)
            self.assertTrue(result.ok, result.to_dict())
            self.assertEqual(len(restored.subagent_registry), 1)
        self.assertEqual((self.root/'work/child-effect.txt').read_text(), 'x')
        self.assertEqual(len(self.adapter.requests), 6)
        self.assertIn('ORIGINAL_CHILD_PARENT_GOAL', str(self.adapter.requests[-1].messages))
