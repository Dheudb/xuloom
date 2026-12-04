"""Deleting an owned checkpoint must not be undone by its old engine."""
from pathlib import Path
from unittest.mock import patch

from tests.test_model_adapters import AdapterFixture
from xuloom.core.messages import create_user_message


class DeletedSessionLifecycleTests(AdapterFixture):
    async def test_clear_all_then_close_does_not_resurrect_current_history(self):
        engine = self.engine()
        try:
            engine.require_writer()
            engine.messages = [create_user_message('History explicitly selected for removal')]
            self.assertTrue(engine.persist_session_state())
            path = Path(engine.session_manager.session_dir) / (engine.session_id + '.json')
            self.assertEqual(engine.session_manager.clear_all_sessions(), 1)
            self.assertFalse(path.exists())
        finally:
            await engine.aclose()
        self.assertFalse(path.exists(), 'Closing the old engine recreated deleted history')

    async def test_deleted_owner_cannot_resume_or_save_stale_messages(self):
        engine = self.engine()
        try:
            engine.require_writer()
            engine.messages = [create_user_message('Deleted instruction')]
            self.assertTrue(engine.persist_session_state())
            manager = engine.session_manager
            self.assertTrue(manager.delete_session(engine.session_id))
            self.assertFalse(engine.persist_session_state(), 'Stale engine saved after explicit deletion')
            self.assertFalse(manager.owns_writer(engine.session_id))
            with self.assertRaisesRegex(OSError, '[Dd]elet'):
                engine.require_writer()
            self.assertFalse(manager.delete_session(engine.session_id))
        finally:
            await engine.aclose()

    async def test_cleanup_failure_after_deletion_still_retires_the_old_owner(self):
        engine = self.engine()
        try:
            engine.require_writer()
            self.assertTrue(engine.persist_session_state())
            manager = engine.session_manager
            path = Path(manager.session_dir) / (engine.session_id + '.json')
            with patch.object(manager, '_cleanup_plan_files_for_session', side_effect=OSError('cleanup failed')):
                with self.assertRaisesRegex(OSError, 'cleanup failed'):
                    manager.delete_session(engine.session_id)
            self.assertFalse(path.exists())
            self.assertFalse(manager.owns_writer(engine.session_id))
        finally:
            await engine.aclose()
        self.assertFalse(path.exists())
