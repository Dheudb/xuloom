"""Supplemental input identity must survive context projection and restart."""
import asyncio
import json
import tempfile
import uuid
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from tests import test_compaction_policy as fixtures
from xuloom.context.compaction import compact
from xuloom.core.engine import QueryEngine
from xuloom.core.messages import create_user_message, create_assistant_message
from xuloom.core.steering import consume, input_digest, restore_receipts


class SteeringCompactionTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.CompactionPolicyTests.asyncSetUp
    asyncTearDown = fixtures.CompactionPolicyTests.asyncTearDown

    async def compact_applied_input(self):
        engine = self.engine
        identity = str(uuid.uuid4())
        engine.require_writer()
        engine.active_run_task = asyncio.current_task()
        try:
            engine.queue_input("Already delivered instruction", identity)
            await consume(engine)
        finally:
            engine.active_run_task = None
        engine._model_contract = {"context": {"window": 8192, "keepRecent": 512, "backend": "summary"}}
        for index in range(30):
            engine.messages += [create_user_message(f"Source {index}: " + "a" * 1200),
                                create_assistant_message("Evidence " + "b" * 1200)]
        engine._sync_message_context()
        with patch.object(engine.compactor, "compact_history", AsyncMock(return_value="Verified summary")):
            self.assertTrue(await compact(engine, lambda _: None, force=True))
        self.assertFalse(any(m.get("_steering_id") == identity for m in engine.messages))
        return identity

    async def test_compacted_applied_input_is_not_queued_twice(self):
        identity = await self.compact_applied_input()
        self.engine.active_run_task = asyncio.current_task()
        try:
            receipt = self.engine.queue_input("Already delivered instruction", identity)
            self.assertEqual(receipt["status"], "applied")
            self.assertEqual(self.engine.user_inbox, [])
        finally:
            self.engine.active_run_task = None

    async def test_compacted_identity_survives_restart_and_rejects_changed_text(self):
        identity = await self.compact_applied_input()
        sid, config = self.engine.session_id, self.engine.config
        await self.engine.aclose()
        self.engine = QueryEngine(config)
        self.assertTrue(self.engine.load_session(sid))
        self.assertEqual(self.engine.queue_input("Already delivered instruction", identity)["status"], "applied")
        with self.assertRaisesRegex(ValueError, "different text"):
            self.engine.queue_input("Different new instruction", identity)

    async def test_legacy_compacted_checkpoint_recovers_receipts_from_owned_archives(self):
        identity = await self.compact_applied_input()
        second = await self.compact_applied_input()
        manager = self.engine.session_manager
        sid = self.engine.session_id
        state = manager.load_session_state(sid)
        state['metadata'].pop('applied_user_inputs')
        config = self.engine.config
        await self.engine.aclose()
        self.assertTrue(manager.save_session_state(sid, state['messages'], state['metadata']))
        manager.release_writer(sid)
        self.engine = QueryEngine(config)
        self.assertTrue(self.engine.load_session(sid))
        self.assertEqual(self.engine.queue_input("Already delivered instruction", identity)['status'], 'applied')
        self.assertEqual(self.engine.queue_input("Already delivered instruction", second)['status'], 'applied')
        with self.assertRaisesRegex(ValueError, 'different text'):
            self.engine.queue_input('Replacement instruction', identity)
        # Read-only migration does not silently rewrite the checkpoint.
        self.assertNotIn('applied_user_inputs', self.engine.session_manager.load_session_state(sid)['metadata'])

    async def test_delivery_save_failure_does_not_mark_input_applied(self):
        from xuloom.core.run_result import PersistenceError
        identity = str(uuid.uuid4())
        self.engine.active_run_task = asyncio.current_task()
        try:
            self.engine.queue_input("Must remain pending", identity)
            with patch.object(self.engine, "persist_session_state", return_value=False):
                with self.assertRaises(PersistenceError):
                    await consume(self.engine)
            self.assertEqual(self.engine.queue_input("Must remain pending", identity)["status"], "queued")
            self.assertEqual(self.engine.applied_user_inputs, {})
            self.assertFalse(any(m.get("_steering_id") == identity for m in self.engine.messages))
            await consume(self.engine)
            self.assertEqual(self.engine.queue_input("Must remain pending", identity)["status"], "applied")
        finally:
            self.engine.active_run_task = None

    async def test_legacy_checkpoint_seeds_receipts_and_switch_does_not_leak_them(self):
        identity = str(uuid.uuid4())
        message = create_user_message("Legacy delivered instruction", msg_uuid=identity)
        message['_steering_id'] = identity
        manager = self.engine.session_manager
        self.assertTrue(manager.save_session_state("legacy", [message], {}))
        manager.release_writer("legacy")
        self.assertTrue(manager.save_session_state("empty", [], {}))
        manager.release_writer("empty")
        self.assertTrue(self.engine.load_session("legacy"))
        self.assertEqual(self.engine.queue_input("Legacy delivered instruction", identity)["status"], "applied")
        self.assertTrue(self.engine.load_session("empty"))
        self.assertEqual(self.engine.applied_user_inputs, {})
        with self.assertRaisesRegex(ValueError, "No running task"):
            self.engine.queue_input("Legacy delivered instruction", identity)

    async def test_corrupt_receipts_cannot_replace_current_session(self):
        identity = await self.compact_applied_input()
        sid, receipts = self.engine.session_id, dict(self.engine.applied_user_inputs)
        manager = self.engine.session_manager
        self.assertTrue(manager.save_session_state("corrupt", [], {"applied_user_inputs": {identity: "invalid"}}))
        manager.release_writer("corrupt")
        with self.assertRaisesRegex(ValueError, "digest"):
            self.engine.load_session("corrupt")
        self.assertEqual(self.engine.session_id, sid)
        self.assertEqual(self.engine.applied_user_inputs, receipts)


class LegacyReceiptBoundaryTests(unittest.TestCase):
    def test_only_owned_registered_conversation_archives_can_seed_receipts(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            owned, foreign = root / 'session', root / 'other-session'
            owned.mkdir()
            foreign.mkdir()
            identity = str(uuid.uuid4())
            payload = {'messages': [{'_steering_id': identity, 'content': 'Other task'}]}
            outside = foreign / ('context-' + uuid.uuid4().hex + '.json')
            outside.write_text(json.dumps(payload), encoding='utf-8')
            registry = {str(outside): {'path': str(outside), 'tool_name': 'context_compaction',
                                      'metadata': {'format': 'conversation_json'}}}
            with patch('xuloom.core.storage.artifact_directory', return_value=root), \
                    patch.object(Path, 'open', side_effect=AssertionError('Must not open a foreign archive')), \
                    self.assertLogs('xuloom.core.steering', level='WARNING'):
                receipts = restore_receipts({'content_replacements': {'registry': registry}}, [], [],
                                            cwd=folder, session_id='session')
            self.assertEqual(receipts, {})

    def test_missing_archive_warns_without_claiming_delivery_or_replaying_text(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            missing = root / 'session' / ('context-' + uuid.uuid4().hex + '.json')
            entry = {'path': str(missing), 'tool_name': 'context_compaction',
                     'metadata': {'format': 'conversation_json'}}
            messages, inbox = [], []
            with patch('xuloom.core.storage.artifact_directory', return_value=root), \
                    self.assertLogs('xuloom.core.steering', level='WARNING'):
                result = restore_receipts({'content_replacements': {'registry': {'missing': entry}}},
                                          messages, inbox, cwd=folder, session_id='session')
            self.assertEqual((result, messages, inbox), ({}, [], []))

    def test_empty_legacy_archive_metadata_is_compatible(self):
        for state in (None, {}, {'registry': None}):
            self.assertEqual(restore_receipts({'content_replacements': state}, [], [],
                                             cwd='unused', session_id='unused'), {})

    def test_migrated_checkpoint_never_scans_archives_again(self):
        identity = str(uuid.uuid4())
        receipts = {identity: input_digest('Already delivered')}
        with patch.object(Path, 'open', side_effect=AssertionError('No archive IO after migration')):
            self.assertEqual(restore_receipts({'applied_user_inputs': receipts}, [], [],
                                              cwd='unused', session_id='unused'), receipts)
