import json
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]


class CorePackageTests(unittest.TestCase):
    def test_deep_windows_resource_inventory_keeps_full_relative_name(self):
        inventory = runpy.run_path(str(ROOT / "desktop/scripts/stage-update.py"))["manifest_root"]
        with tempfile.TemporaryDirectory() as folder:
            root = inventory(Path(folder))
            relative = Path("app/vendor/anydive/node_modules") / ("onnx-runtime/" * 19) / "schema.js"
            path = root / relative
            path.parent.mkdir(parents=True)
            try:
                path.write_bytes(b"fixture")
                self.assertIn(relative, {p.relative_to(root) for p in root.rglob("*") if p.is_file()})
            finally:
                import shutil
                shutil.rmtree(root / "app")

    def test_extraction_refuses_paths_outside_the_generated_stage(self):
        extract = runpy.run_path(str(ROOT / "desktop/scripts/build-core.py"))["extract_public_archive"]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); archive = root / "base.zip"; stage = root / "stage"; stage.mkdir()
            with zipfile.ZipFile(archive, "w") as source:
                source.writestr("Xuloom-win32-x64/RELEASE.json", json.dumps({"platform": "windows-x64"}))
                source.writestr("Xuloom-win32-x64/../escaped.txt", "never")
            with self.assertRaises(ValueError):
                extract(archive, stage)
            self.assertFalse((root / "escaped.txt").exists())

    def test_core_cli_install_and_uninstall_preserve_the_full_command(self):
        script = ROOT / "desktop/cli/cli_install.py"
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); full = root / "full"; core = root / "core"
            for package, name in ((full, "Xuloom.exe"), (core, "XuloomCore.exe")):
                (package / "resources/python").mkdir(parents=True)
                (package / "resources/python/python.exe").touch(); (package / name).touch()
                (package / "cli_install.py").write_bytes(script.read_bytes())
            (core / "edition.json").write_text('{"edition":"core"}', encoding="utf-8")
            full_api = runpy.run_path(str(full / "cli_install.py"))
            core_api = runpy.run_path(str(core / "cli_install.py"))
            state = {"value": "existing-bin", "exists": True, "kind": 2}
            def save(value): state.update(value)
            for namespace in (full_api, core_api):
                namespace["install"].__globals__.update(read_user_path=lambda: dict(state), write_user_path=save, notify_environment=lambda: None)
            full_bin, core_bin = root / "full-bin", root / "core-bin"
            full_api["install"](full, full_bin)
            full_command = (full_bin / "xuloom.cmd").read_bytes()
            core_api["install"](core, core_bin)
            self.assertIn("xuloom.core_entry", (core_bin / "xuloom-core.cmd").read_text(encoding="utf-8"))
            self.assertEqual((full_bin / "xuloom.cmd").read_bytes(), full_command)
            core_api["uninstall"](core_bin)
            self.assertTrue((full_bin / "xuloom.cmd").exists())
            self.assertIn(str(full_bin), state["value"])
            self.assertNotIn(str(core_bin), state["value"])

    def test_validation_hashes_cover_the_shared_edition_manifest(self):
        namespace = runpy.run_path(str(ROOT / "desktop/scripts/stage-update.py"))
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name in ("setup.py", "pyproject.toml", "README.md", "README.en.md", "desktop/package.json", "desktop/package-lock.json", "desktop/vite.config.ts", "desktop/vendor/anydive/app/main.js", "xuloom/editions.json"):
                file = root / name; file.parent.mkdir(parents=True, exist_ok=True); file.write_text("{}")
            with patch.dict(namespace["source_hashes"].__globals__, ROOT=root):
                before = namespace["source_hashes"]()
                self.assertIn("desktop/vendor/anydive/app/main.js", before)
                self.assertIn("desktop/vite.config.ts", before)
                (root / "xuloom/editions.json").write_text('{"core":{}}')
                after = namespace["source_hashes"]()
            self.assertNotEqual(before["xuloom/editions.json"], after["xuloom/editions.json"])

    def test_build_core_excluded_pages_match_vite_excluded_modules(self):
        import re
        excluded_pages = runpy.run_path(str(ROOT / "desktop/scripts/build-core.py"))["EXCLUDED_PAGES"]
        vite_source = (ROOT / "desktop/vite.config.ts").read_text(encoding="utf-8")
        match = re.search(r"const excluded = \[(.*?)\];", vite_source)
        self.assertIsNotNone(match)
        vite_excluded = {item.strip().strip('"') + ".tsx" for item in match.group(1).split(",") if item.strip()}
        self.assertEqual(excluded_pages, vite_excluded)


if __name__ == "__main__":
    unittest.main()
