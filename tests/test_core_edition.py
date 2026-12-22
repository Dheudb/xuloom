"""Core shares the engine and public extensions, without full-edition defaults."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.test_model_adapters import AdapterFixture
from xuloom import EngineConfig, tool
from xuloom.editions import profile
from xuloom.models import ToolCall, model_response

ROOT = Path(__file__).resolve().parents[1]


class CoreEngineTests(AdapterFixture):
    async def test_default_tools_are_small_real_and_have_no_pipeline_schema(self):
        async with self.engine(edition="core", collaboration_mode="auto") as engine:
            names = set(engine.available_tools) | set(engine.latent_tools)
            self.assertEqual(names, set(profile("core")["tools"]))
            self.assertEqual(engine.plugins, [])
            self.assertEqual(engine.tool_context["collaboration"]["concurrency"], 4)
            self.assertEqual(engine.tool_context["skill_registry"].active(), [])
            for name in ("agent_tool", "spawn_agent"):
                schema = engine.available_tools[name].get_tool_definition()["input_schema"]
                self.assertNotIn("PipelineStage", json.dumps(schema))
                self.assertNotIn("stages", schema["properties"])
            self.assertNotIn("tool_sequence", engine._build_tool_prompt_summary())
            self.adapter.script = [model_response(text="hello")]
            result = await engine.run("hello", sys_print_callback=lambda _: None)
            self.assertTrue(result.ok)
            self.assertEqual(len(self.adapter.requests), 1)

    async def test_ordinary_native_subagent_inherits_core_and_can_be_collected(self):
        self.adapter.script = [model_response(text="CORE_CHILD_RESULT")]
        async with self.engine(edition="core", collaboration_mode="auto") as engine:
            result = await engine.agents("spawn", prompt="answer one independent question", description="ordinary child")
            self.assertTrue(result["ok"], result)
            self.assertIn("CORE_CHILD_RESULT", json.dumps(result))
            self.assertEqual(len(self.adapter.requests), 1)
            child_tools = {row["name"] for row in self.adapter.requests[0].tools}
            self.assertFalse(child_tools & {"media_tool", "ultra_prepare", "schedule_tool", "browser_tool"})
            listing = await engine.agents("list")
            self.assertTrue(listing["ok"], listing)
            self.assertEqual(len(engine.subagent_registry), 1)

    async def test_public_plugin_tools_hooks_and_model_adapter_still_work(self):
        seen = []
        @tool
        def core_echo(value: str) -> str:
            """Echo an explicitly supplied value."""
            return value.upper()
        def plugin(api):
            api.add_tool(core_echo)
            api.add_hook("AfterToolUse", lambda payload: seen.append(payload))
        self.adapter.script = [model_response(tool_calls=[ToolCall("echo", "core_echo", {"value": "core"})]), model_response(text="done")]
        async with self.engine(edition="core", plugins=[plugin]) as engine:
            result = await engine.run("echo core", sys_print_callback=lambda _: None)
            self.assertTrue(result.ok, result)
            self.assertTrue(seen)
            self.assertEqual(len(self.adapter.requests), 2)
            self.assertIn("CORE", json.dumps(self.adapter.requests[1].messages))

    async def test_full_modes_and_pipeline_calls_are_rejected_before_model_work(self):
        async with self.engine(edition="core", collaboration_mode="auto") as engine:
            with self.assertRaises(ValueError):
                engine.set_collaboration_mode("ultra")
            result = await engine.agents("pipeline", run_id="not-allowed", items=[], stages=[])
            self.assertFalse(result["ok"], result)
            self.assertEqual(self.adapter.requests, [])

    async def test_cancel_stops_owned_core_worker_and_preserves_receipt(self):
        started = asyncio.Event()
        async def hold(request):
            started.set()
            await asyncio.Event().wait()
        self.adapter.script = [hold]
        async with self.engine(edition="core", collaboration_mode="auto") as engine:
            result = await engine.agents("spawn", prompt="wait for cancellation", run_in_background=True)
            self.assertTrue(result["ok"], result)
            await asyncio.wait_for(started.wait(), 5)
            identity = engine.subagent_registry[0]["agent_id"]
            result = await engine.agents("cancel", agent_id=identity)
            self.assertTrue(result["ok"], result)
            self.assertTrue(all(task.done() for task in engine.tool_context["subagent_tasks"].tasks.values()))


class CoreEntryTests(unittest.TestCase):
    def run_core(self, *arguments, text=None, code=None):
        with tempfile.TemporaryDirectory() as folder:
            env = {key: value for key, value in os.environ.items() if not key.startswith(("XULOOM_", "OPENAI_", "ANTHROPIC_", "GIT_CONFIG_"))}
            env.update(HOME=folder, USERPROFILE=folder, LOCALAPPDATA=folder, PYTHONPATH=str(ROOT), PYTHONIOENCODING="utf-8")
            argv = [sys.executable, "-X", "utf8", "-c", code] if code else [sys.executable, "-X", "utf8", "-m", "xuloom.core_entry", *arguments]
            return subprocess.run(argv, cwd=folder, env=env, input=text, encoding="utf-8", text=True, capture_output=True, timeout=40)

    def test_cli_version_uses_the_installed_engine(self):
        from xuloom import __version__
        result = self.run_core("--version")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), f"xuloom-core {__version__}")

    def test_core_cli_help_has_no_bundled_features_or_advanced_commands(self):
        result = self.run_core("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("xuloom-core", result.stdout)
        self.assertIn("{solo,auto}", result.stdout)
        self.assertNotIn("ultra", result.stdout.lower())
        for word in ("scaling", "media", "maintenance", "pipeline", "remote"):
            self.assertNotIn(word, result.stdout.lower())
        for word in ("exec", "plugins", "mcp", "context", "serve"):
            self.assertIn(word, result.stdout)

    def test_removed_command_does_not_fall_through_to_a_chat_prompt(self):
        for command in ("scaling", "media"):
            result = self.run_core(command)
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("not included in Xuloom Core", result.stderr)

    def test_core_help_and_engine_do_not_import_media_scaling_or_computer_use(self):
        code = '''
from xuloom.editions import configure_core
configure_core()
from xuloom.cli import parser
parser()
from xuloom import EngineConfig, QueryEngine
import sys, asyncio, json
engine=QueryEngine(EngineConfig())
print(json.dumps({"plugins":[p.name for p in engine.plugins],"edition":engine.config.edition,
 "imports":[name for name in sys.modules if name.startswith(("xuloom.media", "xuloom.scaling", "xuloom.computer_use", "xuloom.maintenance"))]}))
asyncio.run(engine.aclose())
'''
        result = self.run_core(code=code)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"plugins": [], "edition": "core", "imports": []})

    def test_core_configuration_namespace_is_independent(self):
        result = self.run_core(code='from xuloom.editions import configure_core; configure_core(); from xuloom.core.config import CONFIG_DIR; from xuloom.plugins import plugins_home; print(CONFIG_DIR.name,plugins_home().name)')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), ".xuloom-core .xuloom-core")

    def test_core_definitions_are_saved_in_its_own_discoverable_directory(self):
        from xuloom.skills.registry import SkillRegistry
        from xuloom.desktop.capability_config import create_definition
        with tempfile.TemporaryDirectory() as folder:
            registry = SkillRegistry(folder, home=folder, edition="core")
            target = create_definition(registry, {"kind": "skills", "scope": "project", "name": "core-test", "description": "test", "prompt": "test"})
            self.assertIn(".xuloom-core", target)
            self.assertEqual(registry.resolve("core-test")["name"], "core-test")
            self.assertEqual(registry.settings_path.parent.name, ".xuloom-core")
            self.assertFalse((Path(folder) / ".xuloom").exists())
            with self.assertRaisesRegex(ValueError, "Core"):
                create_definition(registry, {"kind": "agents", "scope": "project", "name": "foreign", "description": "test", "prompt": "test", "backend": "codex"})

    def test_core_does_not_migrate_or_remove_full_legacy_history(self):
        result = self.run_core(code='''
from xuloom.editions import configure_core
configure_core()
from pathlib import Path
from xuloom.core.storage import migrate_project
import json
old = Path.cwd() / ".xuloom/sessions/full-session.json"
old.parent.mkdir(parents=True)
old.write_text("{}")
target = migrate_project(Path.cwd())
assert old.is_file(), "Full legacy history must remain untouched"
assert not (target / "sessions/full-session.json").exists()
print("separate")
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "separate")

    def test_core_prices_memory_instructions_and_workspace_inheritance_are_separate(self):
        result = self.run_core(code='''
from xuloom.editions import configure_core
configure_core()
from pathlib import Path
from xuloom.observability.cost import pricing_path
from xuloom.context.context import ContextBuilder
from xuloom.context.memory_files import MemoryFileManager
from xuloom.memory.extract_memories import MemoryExtractor
from xuloom.memory.session_memory import SessionMemoryManager
from xuloom.features.plans import get_plans_directory
from xuloom.core.session_mutation import _workspace
from xuloom.core.storage import data_directory
import hashlib,json,os
home=Path.home(); cwd=Path.cwd()
assert pricing_path().parent.name == ".xuloom-core"
full = home / ".xuloom"
full.mkdir()
(full / "instructions.md").write_text("FULL_ONLY_SENTINEL")
core = home / ".xuloom-core"
core.mkdir()
(core / "instructions.md").write_text("CORE_ONLY_SENTINEL")
text = ContextBuilder(str(cwd))._load_project_instructions()
assert "CORE_ONLY_SENTINEL" in text and "FULL_ONLY_SENTINEL" not in text
project_hash = hashlib.sha256(os.path.abspath(cwd).encode()).hexdigest()[:16]
old_project = full / "projects" / project_hash / "memory/MEMORY.md"
old_project.parent.mkdir(parents=True);old_project.write_text("FULL_MEMORY")
old_session = full / "sessions/owned/session-memory/summary.md"
old_session.parent.mkdir(parents=True);old_session.write_text("FULL_SESSION")
old_plan = full / "plans/full.md"
old_plan.parent.mkdir();old_plan.write_text("FULL_PLAN")
assert MemoryFileManager(str(cwd))._get_auto_memory_paths() == []
assert not Path(MemoryExtractor(project_dir=str(cwd)).memory_dir).exists()
assert not Path(SessionMemoryManager("owned").memory_path).exists()
get_plans_directory()
assert old_project.is_file() and old_session.is_file() and old_plan.is_file()
assert not (data_directory() / "plans/full.md").exists()
(cwd / ".xuloom-core/skills/example").mkdir(parents=True,exist_ok=True)
spec = _workspace(cwd, cwd / "chat-owned", "owned")
assert ".xuloom-core/capabilities.json" in spec["files"]
assert ".xuloom/capabilities.json" not in spec["files"]
print("isolated")
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "isolated")

    def test_basic_image_preview_is_not_blocked_as_media_generation(self):
        from xuloom.editions import require_method
        require_method("media.read", "core")
        with self.assertRaises(ValueError):
            require_method("media.models", "core")

    def test_engine_config_keeps_existing_positional_model_argument(self):
        self.assertEqual(EngineConfig("existing-model").model, "existing-model")

    def test_core_desktop_rpc_rejects_removed_capabilities_without_engine_creation(self):
        async def check():
            from xuloom.desktop.bridge import DesktopBridge
            bridge = DesktopBridge(lambda _: None)
            try:
                for method in ("media.models", "scaling.config", "remote.profiles", "agents.pipeline", "computerUse.get"):
                    with self.assertRaises(ValueError):
                        await bridge.dispatch(method, {})
                self.assertIsNone(bridge.engine)
            finally:
                await bridge.close()
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"XULOOM_EDITION": "core", "XULOOM_DATA_DIR": folder}):
            asyncio.run(check())


if __name__ == "__main__":
    unittest.main()
