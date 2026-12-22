"""Offline regressions for the December code audit."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.test_model_adapters import AdapterFixture
from xuloom.models import ModelAdapter, ToolCall, model_response, to_openai_messages
from xuloom.tools.glob_tool import GlobTool


class GlobBoundsTests(unittest.IsolatedAsyncioTestCase):
    async def test_star_combinations_cannot_block_the_event_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "a" * 60 + "c").write_text("fixture")
            code = """import asyncio, sys
from xuloom.tools.glob_tool import GlobTool
async def main():
    result = await asyncio.wait_for(GlobTool().execute(path=sys.argv[1], pattern='a*'*30+'b'), 1)
    assert 'no files matched' in result, result
asyncio.run(main())
"""
            try:
                result = await asyncio.to_thread(subprocess.run, [sys.executable, "-X", "utf8", "-c", code, tmp],
                    capture_output=True, text=True, timeout=5, cwd=Path(__file__).resolve().parents[1])
            except subprocess.TimeoutExpired:
                self.fail("Glob matching blocked cancellation for more than five seconds")
            self.assertEqual(result.returncode, 0, result.stderr)

    async def test_confined_glob_never_initializes_networking_or_an_event_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "a.py").write_text("fixture")
            code = """import sys
from xuloom.security.worker import execute
job = execute({'name': 'glob_tool', 'arguments': {'path': sys.argv[1], 'pattern': '**/*.py'}})
try:
    job.send(None)
except StopIteration as done:
    assert done.value['ok'] and 'a.py' in str(done.value), done.value
else:
    raise AssertionError('Confined operation requires an event loop')
assert 'asyncio' not in sys.modules, 'Confined imports initialized Winsock'
"""
            result = await asyncio.to_thread(subprocess.run, [sys.executable, "-X", "utf8", "-c", code, tmp],
                capture_output=True, text=True, timeout=15, cwd=Path(__file__).resolve().parents[1])
            self.assertEqual(result.returncode, 0, result.stderr)

    async def test_glob_stars_classes_and_directory_boundaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("a.py", "b.txt", ".env.local", "pkg/a.py", "pkg/deep/b.py", "pkg/a.txt"):
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("fixture")
            cases = {"**/[ab].py": {"a.py", "pkg/a.py", "pkg/deep/b.py"},
                     "pkg/*.py": {"pkg/a.py"}, "pkg/**/?.py": {"pkg/a.py", "pkg/deep/b.py"},
                     "pkg/**b.py": {"pkg/deep/b.py"}, ".env.*": {".env.local"},
                     "pkg/[!b].txt": {"pkg/a.txt"}}
            for pattern, expected in cases.items():
                with self.subTest(pattern=pattern):
                    output = await GlobTool().execute(path=tmp, pattern=pattern)
                    self.assertEqual({line.strip().removeprefix("📄 ").replace("\\", "/") for line in output.splitlines()}, expected)


class RepairAndPlanTests(AdapterFixture):
    async def test_invalid_structured_output_stops_after_two_repairs_and_keeps_work(self):
        self.adapter.script = [model_response(tool_calls=[ToolCall("write", "file_write_tool", {"file_path": "kept.txt", "content": "saved"})])]
        self.adapter.script += [model_response(text="still invalid") for _ in range(8)]
        async with self.engine() as engine:
            engine._max_turns_override = 8
            engine.set_structured_output_request({"type": "json_object"})
            result = await engine.run("Write the file and return an object", sys_print_callback=lambda _: None)
            self.assertEqual(result.reason, "structured_output_error")
            self.assertFalse(result.ok)
            self.assertTrue(result.persisted)
            self.assertEqual(len(self.adapter.requests), 4)
            self.assertEqual((self.root / "work/kept.txt").read_text(), "saved")
            self.assertTrue(any("still invalid" in str(m.get("content")) for m in engine.messages))

    async def test_structured_output_can_recover_within_the_limit(self):
        self.adapter.script = [model_response(text="invalid"), model_response(text='{"ok": true}')]
        async with self.engine() as engine:
            engine.set_structured_output_request({"type": "json_object", "required_keys": ["ok"]})
            result = await engine.run("Return an object", sys_print_callback=lambda _: None)
            self.assertTrue(result.ok)
            self.assertEqual(len(self.adapter.requests), 2)

    async def test_plan_worker_can_report_without_tools_it_is_forbidden_to_call(self):
        self.adapter.script = [model_response(text="Read-only findings") for _ in range(4)]
        async with self.engine(collaboration_mode="auto") as engine:
            engine.set_mode("plan")
            result = await engine.agents("spawn", prompt="Review independently", description="review", run_in_background=False)
            self.assertTrue(result["ok"], result)
            self.assertEqual(len(self.adapter.requests), 1)
            names = {tool["name"] for tool in self.adapter.requests[0].tools}
            self.assertNotIn("exit_plan_mode", names)
            self.assertNotIn("AskUserQuestion", names)
            from xuloom.core.command_contract import shell_name
            self.assertNotIn(shell_name(engine), names)
            self.assertEqual(engine.get_mode(), "plan")


class ConfigurationAndAdapterTests(unittest.IsolatedAsyncioTestCase):
    def test_profile_override_applies_to_plugins_and_pricing_without_copying_global_settings(self):
        from xuloom.plugins import default_plugin_names, plugins_home
        from xuloom.observability.cost import load_prices, pricing_path
        with tempfile.TemporaryDirectory() as tmp:
            home, isolated = Path(tmp) / "home", Path(tmp) / "isolated"
            for edition, directory in (("full", ".xuloom"), ("core", ".xuloom-core")):
                with self.subTest(edition=edition), patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home),
                        "XULOOM_EDITION": edition, "XULOOM_CONFIG_DIR": str(isolated)}):
                    global_root = home / directory
                    global_root.mkdir(parents=True)
                    (global_root / "plugins.json").write_text(json.dumps({"enabled": ["unrelated-plugin"]}))
                    (global_root / "pricing.json").write_text(json.dumps({"models": {"m": {"input": 77, "output": 88}}}))
                    self.assertEqual(plugins_home(), isolated)
                    self.assertEqual(pricing_path(), isolated / "pricing.json")
                    self.assertEqual(default_plugin_names(bundled=False), [])
                    self.assertEqual(load_prices(), {})
                    self.assertEqual(plugins_home(home), global_root)
                    self.assertEqual(pricing_path(home), global_root / "pricing.json")

    async def test_adapter_completion_routes_system_instructions_through_system_prompt(self):
        requests = []
        class Capture(ModelAdapter):
            async def stream_turn(self, request):
                requests.append(request)
                return model_response(text="summary")
        await Capture().complete_text(None, model="fixture", messages=[
            {"role": "system", "content": "Summarize only"}, {"role": "user", "content": "Transcript"}], max_tokens=20)
        self.assertEqual(requests[0].system_prompt, "Summarize only")
        self.assertEqual([m["role"] for m in requests[0].messages], ["user"])
        self.assertEqual([m["role"] for m in requests[0].openai_messages()], ["system", "user"])

    def test_public_message_converter_preserves_instruction_roles(self):
        messages = [{"role": role, "content": role} for role in ("system", "developer", "user", "assistant")]
        self.assertEqual([m["role"] for m in to_openai_messages(messages)], [m["role"] for m in messages])


@unittest.skipUnless(os.name == "nt", "Windows resource updater")
class CoreUpdateTests(unittest.TestCase):
    def test_update_refuses_another_edition_before_changing_files(self):
        updater = Path(__file__).resolve().parents[1] / "desktop/scripts/update-existing.ps1"
        with tempfile.TemporaryDirectory() as tmp:
            package, stage = Path(tmp) / "core", Path(tmp) / "stage"
            package.mkdir(); stage.mkdir()
            (package / "edition.json").write_text('{"edition":"core"}')
            (package / "XuloomCore.exe").write_bytes(b"original")
            (stage / "manifest.json").write_text('{"edition":"full"}')
            result = subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(updater),
                "-PackageDirectory", str(package), "-StagedResources", str(stage), "-WaitSeconds", "0"], capture_output=True, timeout=40)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("edition does not match", (stage / "status.json").read_text())
            self.assertEqual((package / "XuloomCore.exe").read_bytes(), b"original")
            self.assertFalse((stage / "backup").exists())

    def test_core_resource_update_keeps_launcher_and_rollback(self):
        updater = Path(__file__).resolve().parents[1] / "desktop/scripts/update-existing.ps1"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); package, stage = root / "core", root / "stage"
            package.mkdir(); stage.mkdir()
            executable = package / "XuloomCore.exe"
            executable.write_bytes(b"inert fixture, never run")
            (package / "edition.json").write_text('{"edition":"core"}')
            for source, target in (("app", "resources/app"), ("xuloom", "resources/python/Lib/site-packages/xuloom"),
                                   ("metadata", "resources/python/Lib/site-packages/xuloom-0.2.17.dist-info")):
                (stage / source).mkdir()
                (stage / source / "fixture").write_text("new")
                (package / target).mkdir(parents=True)
                (package / target / "fixture").write_text("old")
            (package / "RELEASE.json").write_text('{"version":"old"}')
            (stage / "RELEASE.json").write_text('{"version":"new"}')
            (stage / "manifest.json").write_text(json.dumps({"edition": "core", "metadataDirectory": "xuloom-0.2.17.dist-info",
                "pythonPackages": [], "originalExeSha256": hashlib.sha256(executable.read_bytes()).hexdigest()}))
            result = subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(updater),
                "-PackageDirectory", str(package), "-StagedResources", str(stage), "-WaitSeconds", "0"], capture_output=True, timeout=40)
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
            self.assertEqual((package / "resources/app/fixture").read_text(), "new")
            self.assertEqual((stage / "backup/app/fixture").read_text(), "old")
            self.assertEqual(executable.read_bytes(), b"inert fixture, never run")
            self.assertFalse((package / "Xuloom.exe").exists())
            self.assertEqual(json.loads((package / "RELEASE.json").read_text())["version"], "new")
            self.assertEqual(json.loads((stage / "backup/RELEASE.json").read_text())["version"], "old")
