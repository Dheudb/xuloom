"""Plan paths must not alias distinct sessions or silently lose legacy edits."""
import hashlib
from pathlib import Path

from tests.test_model_adapters import AdapterFixture
from xuloom.core.session_lock import SessionConflictError
from xuloom.features.plans import PlanManager, get_plans_directory, is_session_plan_file


class PlanIdentityTests(AdapterFixture):
    def legacy(self, sid):
        return Path(get_plans_directory()) / ("plan-" + hashlib.sha256(sid.encode()).hexdigest()[:8] + ".md")

    async def test_distinct_sessions_with_short_hash_collision_keep_separate_plans(self):
        first = PlanManager("audit-session-83874")
        second = PlanManager("audit-session-116975")
        self.assertEqual(self.legacy(first._session_id), self.legacy(second._session_id))
        first.write_plan("first private plan")
        second.write_plan("second private plan")
        self.assertNotEqual(first.plan_file_path, second.plan_file_path)
        self.assertEqual(first.get_plan(), "first private plan")
        self.assertFalse(is_session_plan_file(second.plan_file_path, first._session_id))
        first.clear_plan()
        self.assertEqual(second.get_plan(), "second private plan")

    async def test_legacy_plan_is_copied_only_after_writer_ownership(self):
        async with self.engine() as engine:
            sid = "legacy-plan"
            legacy = self.legacy(sid)
            legacy.parent.mkdir(parents=True, exist_ok=True)
            legacy.write_text("saved plan", encoding="utf-8")
            self.assertTrue(engine.session_manager.save_session_state(sid, [], {"plan": {"content": "saved plan"}}))
            engine.session_manager.release_writer(sid)
            self.assertTrue(engine.load_session(sid))
            target = Path(engine.plan_manager.plan_file_path)
            self.assertNotEqual(target, legacy)
            self.assertFalse(target.exists())
            engine.require_writer()
            self.assertEqual(target.read_text(), "saved plan")
            self.assertEqual(legacy.read_text(), "saved plan")

    async def test_legacy_conflicting_edit_is_preserved_and_requires_resolution(self):
        async with self.engine() as engine:
            sid = "legacy-conflict"
            legacy = self.legacy(sid)
            legacy.parent.mkdir(parents=True, exist_ok=True)
            legacy.write_text("uncheckpointed edit", encoding="utf-8")
            self.assertTrue(engine.session_manager.save_session_state(sid, [], {"plan": {"content": "saved plan"}}))
            engine.session_manager.release_writer(sid)
            self.assertTrue(engine.load_session(sid))
            with self.assertRaisesRegex(SessionConflictError, "Legacy plan"):
                engine.require_writer()
            self.assertFalse(engine.session_manager.owns_writer(sid))
            self.assertEqual(legacy.read_text(), "uncheckpointed edit")
            target = Path(engine.plan_manager.plan_file_path)
            self.assertFalse(target.exists())
            target.write_text("user resolved plan", encoding="utf-8")
            engine.require_writer()
            self.assertEqual(engine.plan_manager.get_plan(), "user resolved plan")

    async def test_read_only_restore_does_not_move_old_home_plan(self):
        import os
        async with self.engine() as engine:
            sid = "old-home-plan"
            name = "plan-" + hashlib.sha256(sid.encode()).hexdigest()[:8] + ".md"
            legacy = Path(os.path.expanduser("~")) / ".xuloom" / "plans" / name
            legacy.parent.mkdir(parents=True, exist_ok=True)
            legacy.write_text("saved home plan", encoding="utf-8")
            self.assertTrue(engine.session_manager.save_session_state(sid, [], {"plan": {"content": "saved home plan"}}))
            engine.session_manager.release_writer(sid)
            self.assertTrue(engine.load_session(sid))
            target = Path(engine.plan_manager.plan_file_path)
            self.assertTrue(legacy.exists(), "Read-only restore removed an old plan")
            self.assertFalse(target.exists())
            engine.require_writer()
            self.assertEqual(target.read_text(), "saved home plan")
            self.assertEqual(legacy.read_text(), "saved home plan")
