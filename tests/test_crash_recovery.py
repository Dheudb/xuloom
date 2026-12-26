import asyncio
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from xuloom.core.engine import QueryEngine
from xuloom.memory.memory import MemoryCompactor


class CrashRecoveryTests(unittest.TestCase):
    def test_execution_checkpoints_survive_process_exit_without_replaying_effects(self):
        repository = Path(__file__).resolve().parents[1]
        for phase in ("before_execution", "after_effect", "after_result", "after_pairing", "after_final_answer"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                env = {**os.environ, "XULOOM_DATA_DIR": str(root / "data"), "HOME": str(root / "home"),
                       "USERPROFILE": str(root / "home"), "OPENAI_API_KEY": "fixture", "PYTHONPATH": str(repository)}
                process = subprocess.run([sys.executable, str(repository / "tests/fixtures/crash_tool.py"), str(root), phase],
                    cwd=repository, env=env, timeout=45, capture_output=True, text=True)
                self.assertEqual(process.returncode, 87, process.stderr)
                effects = root / "effects.txt"
                before = effects.read_text(encoding="utf-8") if effects.exists() else ""
                self.assertEqual(before.count("one-effect"), 0 if phase in {"before_execution", "after_final_answer"} else 1)
                async def recover():
                    with patch.dict(os.environ, env), patch.object(MemoryCompactor, "_resolve_token_encoder", return_value=None):
                        engine = QueryEngine(model="fixture", model_provider="openai", cwd=temp)
                        initial_clients = [engine.client, engine.compactor.client]
                        try:
                            self.assertTrue(engine.load_session((root / "session-id.txt").read_text(encoding="utf-8")))
                            if phase == "after_final_answer":
                                self.assertTrue(any(block.get("text") == "FINAL_CANDIDATE" for message in engine.messages
                                                    for block in message.get("content", []) if isinstance(block, dict)))
                                self.assertNotEqual((engine.last_run_result or {}).get("reason"), "completed")
                            else:
                                call = {"id": "crash-call", "name": "effect_tool", "input": {"value": "one-effect"}}
                                if phase in {"after_result", "after_pairing"}:
                                    # The receipt barrier retains the result even before its
                                    # model-facing projection or final completion checkpoint.
                                    from tests.fixtures.crash_tool import EffectTool
                                    archived = [b["content"] for m in engine.messages if m.get("_is_tool_result")
                                                for b in m["content"] if b.get("tool_use_id") == "crash-call"]
                                    self.assertEqual(archived, ["EFFECT_SAVED"])
                                    denied = await engine._execute_tool_wrapper(call, lambda _: None)
                                    self.assertTrue(denied["is_error"] and denied["_not_executed"])
                                    self.assertNotIn("EFFECT_SAVED", denied["content"])
                                    engine.available_tools["effect_tool"] = EffectTool(root, phase)
                                    denied = await engine._execute_tool_wrapper(call, lambda _: None)
                                    self.assertTrue(denied["is_error"] and denied["_not_executed"])
                                    self.assertNotIn("EFFECT_SAVED", denied["content"])
                                    engine.permission_manager.approval_policy.set_mode("full")
                                result = await engine._execute_tool_wrapper(call, lambda _: None)
                                self.assertEqual(result["is_error"], phase not in {"after_result", "after_pairing"})
                                if phase in {"after_result", "after_pairing"}:
                                    self.assertEqual(result["content"], "EFFECT_SAVED")
                                    self.assertTrue(result["_cached"])
                                else:
                                    self.assertIn("uncertain", result["content"])
                                self.assertTrue(any(isinstance(b, dict) and b.get("type") == "tool_result" for m in engine.messages for b in m.get("content", [])))
                        finally:
                            await engine.aclose()
                            for client in initial_clients + [engine.client, engine.compactor.client]:
                                if client:
                                    await client.close()
                asyncio.run(recover())
                after = effects.read_text(encoding="utf-8") if effects.exists() else ""
                self.assertEqual(after, before)
