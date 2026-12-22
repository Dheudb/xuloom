"""Regression tests for glob_tool, grep_tool, __main__ guard, Core OS paths, Plan mode, and Server Core modes."""
import importlib
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import warnings

from tests.test_model_adapters import AdapterFixture
from xuloom import EngineConfig
from xuloom.server import HttpError, XuloomServer
from xuloom.tools.glob_tool import GlobTool
from xuloom.tools.grep_tool import GrepTool


class GlobAndGrepRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_glob_tool_matches_recursive_patterns_sorts_by_mtime_and_uses_real_newlines(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            older = root / "pkg" / "sub" / "older_mod.py"
            newer = root / "pkg" / "recent_mod.py"
            ignored = root / "node_modules" / "skip.py"
            empty_dir = root / "unrelated_empty_dir"
            for item in (older.parent, newer.parent, ignored.parent, empty_dir):
                item.mkdir(parents=True, exist_ok=True)
            older.write_text("x = 1\n", encoding="utf-8")
            newer.write_text("x = 2\n", encoding="utf-8")
            ignored.write_text("x = 3\n", encoding="utf-8")
            now = time.time()
            os.utime(older, (now - 120, now - 120))
            os.utime(newer, (now - 10, now - 10))

            tool = GlobTool()
            tool.context = {}

            recursive = await tool.execute(path=str(root), pattern="**/*.py")
            self.assertNotIn("\\n", recursive)
            self.assertIn("\n", recursive)
            self.assertNotIn("unrelated_empty_dir", recursive)
            self.assertNotIn("node_modules", recursive)
            lines = [line.strip() for line in recursive.splitlines() if line.strip()]
            self.assertEqual(len(lines), 2, recursive)
            self.assertIn("recent_mod.py", lines[0])
            self.assertIn("older_mod.py", lines[1])

            scoped = await tool.execute(path=str(root), pattern="pkg/sub/*.py")
            self.assertIn("older_mod.py", scoped)
            self.assertNotIn("recent_mod.py", scoped)

            wildcard_mid = await tool.execute(path=str(root), pattern="*recent*.py")
            self.assertIn("recent_mod.py", wildcard_mid)
            self.assertNotIn("older_mod.py", wildcard_mid)

            unfiltered = await tool.execute(path=str(root))
            self.assertNotIn("\\n", unfiltered)
            self.assertIn("\n", unfiltered)

    async def test_glob_preserves_leading_dots_in_explicit_patterns(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".github/workflows").mkdir(parents=True)
            (root / ".github/workflows/ci.yml").write_text("fixture", encoding="utf-8")
            (root / ".env.example").write_text("fixture", encoding="utf-8")
            (root / "env.example").write_text("unrelated", encoding="utf-8")
            for pattern, expected in ((".github/**/*.yml", ".github/workflows/ci.yml"),
                                      ("./.github/**/*.yml", ".github/workflows/ci.yml"),
                                      (".env.*", ".env.example")):
                with self.subTest(pattern=pattern):
                    result = await GlobTool().execute(path=str(root), pattern=pattern)
                    self.assertIn(expected, result.replace("\\", "/"))
                    self.assertEqual(len(result.splitlines()), 1, result)

    async def test_glob_rejects_excessive_patterns_with_actionable_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            for pattern, detail in (("{a,b}" * 9, "256"), ("a" * 4097, "4096")):
                with self.subTest(pattern_size=len(pattern)):
                    result = await GlobTool().execute(path=tmp, pattern=pattern)
                    self.assertTrue(result.startswith("Error "), result)
                    self.assertIn(detail, result)

    def test_grep_tool_module_emits_no_pydantic_deprecation_warnings(self):
        sys.modules.pop("xuloom.tools.grep_tool", None)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            importlib.import_module("xuloom.tools.grep_tool")
        deprecations = [w for w in caught if "PydanticDeprecated" in type(w.message).__name__ or "ConfigDict" in str(w.message)]
        self.assertEqual(deprecations, [])

    async def test_grep_tool_sorts_files_by_mtime_on_drive_paths_and_preserves_context_blocks(self):
        import shutil
        if not shutil.which("rg") and not (Path(sys.prefix) / "Lib/site-packages/xuloom_search/rg.exe").is_file():
            self.skipTest("ripgrep is not installed")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            older = root / "alpha_old.py"
            newer = root / "zeta_new.py"
            older.write_text("line1\nMATCH_TOKEN = 'old'\nline3\n", encoding="utf-8")
            newer.write_text("before_new\nMATCH_TOKEN = 'new'\nafter_new\n", encoding="utf-8")
            now = time.time()
            os.utime(older, (now - 300, now - 300))
            os.utime(newer, (now - 5, now - 5))

            tool = GrepTool()
            tool.context = {}
            output = await tool.execute(pattern="MATCH_TOKEN", path=str(root), context=1)
            lines = output.splitlines()
            self.assertTrue(lines, "Expected grep matches")
            self.assertNotEqual(lines[0].strip(), "--", f"Separator floated to top:\n{output}")
            new_idx = next(i for i, line in enumerate(lines) if "zeta_new.py" in line and "MATCH_TOKEN" in line)
            old_idx = next(i for i, line in enumerate(lines) if "alpha_old.py" in line and "MATCH_TOKEN" in line)
            self.assertLess(new_idx, old_idx, f"Expected newer file before older file:\n{output}")
            self.assertIn("before_new", lines[new_idx - 1])
            self.assertIn("after_new", lines[new_idx + 1])


class EntryAndCorePathTests(unittest.TestCase):
    def test_importing_dunder_main_does_not_invoke_cli(self):
        sys.modules.pop("xuloom.__main__", None)
        with patch("xuloom.main.main", side_effect=AssertionError("__main__ ran main() at import time")):
            importlib.import_module("xuloom.__main__")

    def test_core_data_directory_matches_os_conventions(self):
        from xuloom.editions import core_data_directory
        win_default = PureWindowsPath(str(core_data_directory(platform="win32", home="C:/Users/alice", env={})))
        self.assertEqual(win_default.parts[-3:], ("AppData", "Local", "XuloomCore"))

        win_local = PureWindowsPath(str(core_data_directory(platform="win32", home="C:/Users/alice", env={"LOCALAPPDATA": "D:/LocalData"})))
        self.assertEqual(win_local, PureWindowsPath("D:/LocalData/XuloomCore"))

        mac = PurePosixPath(core_data_directory(platform="darwin", home="/Users/alice", env={}).as_posix())
        self.assertEqual(mac, PurePosixPath("/Users/alice/Library/Application Support/XuloomCore"))

        linux_default = PurePosixPath(core_data_directory(platform="linux", home="/home/alice", env={}).as_posix())
        self.assertEqual(linux_default, PurePosixPath("/home/alice/.local/share/xuloom-core"))

        linux_xdg = PurePosixPath(core_data_directory(platform="linux", home="/home/alice", env={"XDG_DATA_HOME": "/var/lib/alice-xdg"}).as_posix())
        self.assertEqual(linux_xdg, PurePosixPath("/var/lib/alice-xdg/xuloom-core"))


class ModeAndServerBoundaryTests(AdapterFixture):
    async def test_plan_mode_hides_command_tool_and_sibling_cancel_covers_it(self):
        async with self.engine() as engine:
            self.assertIn("command_tool", engine.SIBLING_CANCEL_TOOLS)
            engine.set_mode("plan")
            visible_names = {item.get("function", item)["name"] for item in engine._get_anthropic_tools_schema()}
            from xuloom.core.command_contract import shell_name
            self.assertNotIn(shell_name(engine), visible_names)
            self.assertNotIn("bash_tool", visible_names)

    async def test_server_respects_core_edition_collaboration_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            server = XuloomServer(EngineConfig(edition="core", model="test-model", model_provider=self.adapter.name, api_key="k"), root=tmp)
            try:
                with self.assertRaises(HttpError) as ctx:
                    await server._create_session({"collaboration_mode": "ultra"})
                self.assertEqual(ctx.exception.status, 400)
                created = await server._create_session({"collaboration_mode": "auto"})
                self.assertTrue(created["session_id"])
            finally:
                await server.close()


if __name__ == "__main__":
    unittest.main()
