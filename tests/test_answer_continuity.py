"""Answer boundaries across multiple provider messages in one task."""
import json
from unittest.mock import patch

from tests.test_model_adapters import AdapterFixture
from xuloom.desktop.turns import TurnRecorder, conversation_history
from xuloom.models import ToolCall, model_response


class AnswerContinuityTests(AdapterFixture):
    async def test_empty_packet_between_segments_does_not_split_the_visible_answer(self):
        self.adapter.script = [model_response(text="saved ", stop_reason="max_tokens"), model_response(),
                               model_response(text="end")]
        async with self.engine() as engine:
            recorder = TurnRecorder()
            with patch.object(engine, "_wait_empty_response_retry"):
                async for event in engine.submit_message("write", sys_print_callback=lambda _: None):
                    recorder.accept(event)
            self.assertEqual(engine.last_run_result["text"], "saved end")
            self.assertEqual(recorder.record["answer"], "saved end")
            self.assertEqual([s for s in recorder.record["steps"] if s.get("kind") == "text"], [])
            self.assertEqual([m["text"] for m in conversation_history(engine.messages)], ["write", "saved end"])

    async def test_restart_after_saved_partial_resumes_entire_answer_once(self):
        from xuloom.core.messages import create_assistant_message, create_user_message
        async with self.engine() as engine:
            engine.messages.extend([
                create_user_message("write"),
                create_assistant_message([dict(type="text", text="chapter ")], stop_reason="max_tokens"),
                create_user_message("continue", is_meta=True, origin="system_continuation"),
                create_assistant_message("one ", stop_reason="stream_interrupted"),
            ])
            self.assertTrue(engine.persist_session_state())
            sid = engine.session_id
        async with self.engine() as restored:
            self.assertTrue(restored.load_session(sid))
            self.adapter.script = [model_response(text="ends")]
            recorder = TurnRecorder()
            recorder.record["answer"] = "chapter one "
            resumed = TurnRecorder(recorder.record)
            async for event in restored.submit_message("", resume=True, sys_print_callback=lambda _: None):
                resumed.accept(event)
            self.assertEqual(restored.last_run_result["text"], "chapter one ends")
            self.assertEqual(resumed.record["answer"], "chapter one ends")
            self.assertEqual(conversation_history(restored.messages)[-1]["text"], "chapter one ends")
            self.assertEqual(len(self.adapter.requests), 1)

    def test_compaction_between_answer_segments_keeps_the_partial_visible(self):
        recorder = TurnRecorder()
        recorder.accept({"type":"text_delta","text":"one "})
        recorder.accept({"type":"message_stop","stop_reason":"max_tokens"})
        recorder.accept({"type":"context_compaction","id":"compact","status":"completed"})
        recorder.accept({"type":"message_start"})
        recorder.accept({"type":"text_delta","text":"two"})
        self.assertEqual(recorder.record["pendingText"], "one two")
        self.assertEqual([s["kind"] for s in recorder.record["steps"]], ["compaction"])

    def test_redirect_after_a_partial_answer_starts_a_new_candidate(self):
        recorder = TurnRecorder()
        recorder.accept({"type":"text_delta","text":"obsolete"})
        recorder.accept({"type":"message_stop","stop_reason":"max_tokens"})
        # The bridge publishes the new trace together with this event. An
        # extra turn_trace would replace the old response before UI insertion.
        self.assertFalse(recorder.accept({"type":"user_input_applied","inputs":[{"text":"switch"}]}))
        recorder.accept({"type":"message_start"})
        recorder.accept({"type":"text_delta","text":"changed"})
        self.assertEqual(recorder.record["pendingText"], "changed")
        self.assertEqual(recorder.record["steps"][0]["text"], "obsolete")

    async def test_optional_memory_failure_keeps_acknowledged_answer(self):
        for target in ("session_memory_manager", "memory_extractor"):
            with self.subTest(target=target):
                self.adapter.requests.clear()
                self.adapter.script = [model_response(text="finished")]
                async with self.engine() as engine:
                    with patch.object(getattr(engine, target), "maybe_extract",
                                      side_effect=OSError("fixture memory write failed")):
                        result = await engine.run("answer", sys_print_callback=lambda *_: None)
                    self.assertEqual(result.reason, "completed")
                    self.assertEqual(result.text, "finished")
                    self.assertEqual(len(self.adapter.requests), 1)
                    self.assertTrue(engine.load_session(engine.session_id))
                    self.assertEqual(engine.last_run_result["text"], "finished")

    async def test_final_result_contains_every_segment_and_only_once(self):
        self.adapter.script = [
            model_response(text='段一：a', stop_reason='max_tokens'),
            model_response(text='bc\n', stop_reason='max_tokens'),
            model_response(text='末段'),
        ]
        async with self.engine() as engine:
            events = [e async for e in engine.submit_message('write', sys_print_callback=lambda *_: None)]
            result = events[-1]['result']
            expected = '段一：abc\n末段'
            self.assertTrue(result['ok'], result)
            self.assertEqual(result['text'], expected)
            self.assertEqual(engine.last_run_result['text'], expected)
            self.assertEqual(events[-1]['text'], expected)
            self.assertEqual(len(self.adapter.requests), 3)
            self.assertEqual(json.dumps(self.adapter.requests[-1].messages, ensure_ascii=False).count('段一：a'), 1)
            self.assertTrue(engine.load_session(engine.session_id))
            self.assertEqual(engine.last_run_result['text'], expected)
            history = conversation_history(engine.messages)
            self.assertEqual([(m['role'], m['text']) for m in history], [('user', 'write'), ('assistant', expected)])
            self.assertFalse([s for s in history[-1].get('trace', {}).get('steps', []) if s['kind'] == 'text'])

    async def test_budget_marker_is_not_a_second_human_prompt(self):
        self.adapter.script = [model_response(text='left', stop_reason='max_tokens'), model_response(text='right')]
        async with self.engine() as engine:
            await engine.run("one", sys_print_callback=lambda *_: None)
            history = conversation_history(engine.messages)
            self.assertEqual([m['text'] for m in history], ['one', 'leftright'])
            # Older snapshots stored the synthetic continuation as non-meta.
            for m in engine.messages:
                if m.get('_origin') == 'system_continuation':
                    m['_is_meta'] = False
            self.assertEqual([m['text'] for m in conversation_history(engine.messages)], ['one', 'leftright'])

    async def test_tool_use_ends_the_partial_candidate(self):
        self.adapter.script = [model_response(text='thinking aloud', stop_reason='max_tokens'),
                               model_response(tool_calls=[ToolCall('c', 'Write', {'file_path': 'proof.txt', 'content': 'ok'})]),
                               model_response(text='answer')]
        async with self.engine() as engine:
            result = await engine.run('write it', sys_print_callback=lambda *_: None)
            self.assertEqual(result.text, 'answer')
            self.assertEqual((self.root/'work'/'proof.txt').read_text(), 'ok')
            self.assertEqual([m['text'] for m in conversation_history(engine.messages)], ['write it', 'answer'])

    def test_streaming_continuation_is_one_pending_answer_until_final(self):
        recorder = TurnRecorder()
        for t, (part, reason) in enumerate([('one ', 'max_tokens'), ('two', 'end_turn')], 1):
            recorder.accept({'type': 'turn_started', 'turn': t})
            recorder.accept({'type': 'message_start', 'turn': t})
            recorder.accept({'type': 'text_delta', 'turn': t, 'text': part})
            recorder.accept({'type': 'message_stop', 'turn': t, 'stop_reason': reason})
        self.assertEqual(recorder.record['pendingText'], 'one two')
        recorder.accept({'type': 'final', 'text': 'one two'})
        self.assertEqual(recorder.record['answer'], 'one two')
        self.assertEqual(recorder.record['steps'], [])
