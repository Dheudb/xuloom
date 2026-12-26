"""Build a coexisting Core app from a public Full ZIP and the current source wheel.

The original installation and its user data are never modified. Core gets a
separate executable, command, configuration namespace and history directory.
"""
import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path, PurePosixPath
import runpy
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[2]
DESKTOP = ROOT / "desktop"
OMITTED = ("media", "scaling", "computer_use", "voice_input", "maintenance", "skills/builtin")
EXCLUDED_PAGES = frozenset({
    "AnyDiveControl.tsx", "VoiceControl.tsx",
    "ScalingWorkbench.tsx",
    "MediaSettings.tsx",
    "RemoteSettings.tsx",
    "MaintenanceSettings.tsx",
    "ComputerUseSettings.tsx",
    "TaskReadiness.tsx",
    "PipelineTree.tsx",
    "SchedulePanel.tsx",
    "GoalEditor.tsx",
    "GoalStrip.tsx",
})


def extract_public_archive(archive, destination):
    """Bound extraction to a generated staging directory and refuse links/traversal."""
    names = set()
    with zipfile.ZipFile(archive) as source:
        record = json.loads(source.read("Xuloom-win32-x64/RELEASE.json"))
        if record.get("platform") != "windows-x64" or record.get("edition", "full") != "full":
            raise ValueError("A public Windows Full archive is required")
        for item in source.infolist():
            prefix = "Xuloom-win32-x64/"
            if not item.filename.startswith(prefix):
                raise ValueError("Unexpected archive root")
            relative = PurePosixPath(item.filename[len(prefix):])
            if relative.is_absolute() or ".." in relative.parts or any(":" in part or "\\" in part for part in relative.parts):
                raise ValueError("Unsafe archive member")
            if stat.S_ISLNK(item.external_attr >> 16):
                raise ValueError("Linked archive entries are not accepted")
            key = relative.as_posix().casefold()
            if key in names:
                raise ValueError("Duplicate archive member")
            names.add(key)
            if item.is_dir() or not relative.parts:
                continue
            if relative.parts[:3] == ("resources", "app", "vendor"):
                continue
            if relative.as_posix() == "RELEASE.json" or relative.parts[:3] == ("resources", "app", "dist"):
                continue
            if relative.parts[:4] == ("resources", "python", "Lib", "site-packages") and len(relative.parts) > 4:
                package = relative.parts[4]
                if package == "xuloom" or package.startswith("xuloom-") and package.endswith(".dist-info"):
                    continue
            target = destination.joinpath(*relative.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with source.open(item) as reader, target.open("xb") as writer:
                shutil.copyfileobj(reader, writer)
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-archive", type=Path, required=True)
    parser.add_argument("--validation-receipt", type=Path, required=True)
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("This product build targets Windows x64")
    output = DESKTOP / "release/XuloomCore-win32-x64"
    if output.exists():
        raise SystemExit("Existing Core installation preserved; use a resource update instead of rebuilding over it")
    checks = runpy.run_path(str(Path(__file__).with_name("stage-update.py")))
    sources = checks["source_hashes"]()
    validation = json.loads(args.validation_receipt.read_text(encoding="utf-8"))
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    if not validation.get("passed") or validation.get("sources") != sources or validation.get("sourceCommit") != revision or not validation.get("cleanSource"):
        raise SystemExit("Validation must certify this clean source commit")
    if subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT).strip():
        raise SystemExit("Commit the source before building the product")
    renderer = DESKTOP / "dist-core"
    if not (renderer / "edition-build.json").is_file():
        raise SystemExit("Build the Core renderer with VITE_XULOOM_EDITION=core first")
    module_manifest = json.loads((renderer / "edition-build.json").read_text(encoding="utf-8"))
    if module_manifest.get("edition") != "core" or any(Path(name).name in EXCLUDED_PAGES for name in module_manifest["modules"]):
        raise SystemExit("Core renderer unexpectedly contains optional full-edition pages")
    stage = DESKTOP / "build" / ("core-product-" + uuid.uuid4().hex)
    stage.mkdir(parents=True)
    base = extract_public_archive(args.base_archive, stage)
    site = stage / "resources/python/Lib/site-packages"
    cached = ROOT / "build/lib/xuloom"
    if cached.exists():
        if cached.resolve() != ROOT.resolve() / "build/lib/xuloom" or cached.is_symlink():
            raise ValueError("Refusing a linked wheel cache")
        shutil.rmtree(cached)
    wheels = stage / "build-wheels"; wheels.mkdir()
    subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-index", "--no-deps", "--no-build-isolation", "--wheel-dir", str(wheels), str(ROOT)], cwd=ROOT, check=True)
    wheel, = wheels.glob("xuloom-*.whl")
    with zipfile.ZipFile(wheel) as source:
        for member in source.infolist():
            relative = PurePosixPath(member.filename)
            if relative.is_absolute() or ".." in relative.parts or relative.parts[0] != "xuloom" and not relative.parts[0].endswith(".dist-info"):
                raise ValueError("Unexpected wheel member")
            if not member.is_dir():
                target = site.joinpath(*relative.parts); target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(source.read(member))
    shutil.rmtree(wheels)
    engine = site / "xuloom"
    for name in OMITTED:
        target = engine / name
        if not target.resolve().is_relative_to(engine.resolve()) or target.is_symlink():
            raise ValueError("Unsafe optional package path")
        if target.exists(): shutil.rmtree(target)
    (engine / "tools/media_tool.py").unlink(missing_ok=True)
    (engine / "edition.json").write_text('{"edition":"core"}\n', encoding="utf-8")
    app = stage / "resources/app"
    # The base contains public app files only, but all current app resources are rebuilt.
    if not app.resolve().is_relative_to(stage.resolve()) or app.is_symlink(): raise ValueError("Unsafe app resources")
    if app.exists(): shutil.rmtree(app)
    app.mkdir()
    shutil.copytree(renderer, app / "dist")
    shutil.copytree(DESKTOP / "electron", app / "electron")
    for name in ("remote-workspace.cjs", "maintenance.cjs", "browser-capture.cjs", "anydive.cjs"):
        (app / "electron" / name).unlink(missing_ok=True)
    version = json.loads((DESKTOP / "package.json").read_text(encoding="utf-8"))["version"]
    build = datetime.now().strftime("%Y%m%d-%H%M%S")
    metadata = {"name": "xuloom-core-desktop", "productName": "Xuloom Core", "version": version, "edition": "core", "buildId": build, "main": "electron/main.cjs"}
    (app / "package.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    (app / "build-validation.json").write_bytes(args.validation_receipt.read_bytes())
    provenance = {"sourceCommit": revision, "dirty": False, "edition": "core", "sourceHashes": sources,
                  "sourceTreeSha256": hashlib.sha256(json.dumps(sources, sort_keys=True).encode()).hexdigest(),
                  "validationReceiptSha256": hashlib.sha256(args.validation_receipt.read_bytes()).hexdigest()}
    (app / "build-provenance.json").write_text(json.dumps(provenance, indent=2), encoding="utf-8")
    (stage / "Xuloom.exe").rename(stage / "XuloomCore.exe")
    for name in ("Install-CLI.cmd", "Uninstall-CLI.cmd", "cli_install.py"):
        shutil.copyfile(DESKTOP / "cli" / name, stage / name)
    (stage / "xuloom.cmd").unlink(missing_ok=True)
    (stage / "xuloom-core.cmd").write_bytes(b'@echo off\r\nsetlocal DisableDelayedExpansion\r\n"%~dp0resources\\python\\python.exe" -I -X utf8 -m xuloom.core_entry %*\r\nexit /b %errorlevel%\r\n')
    (stage / "edition.json").write_text('{"edition":"core"}\n', encoding="utf-8")
    (stage / "START-HERE.txt").write_text("Xuloom Core\n\nRun XuloomCore.exe. Install-CLI.cmd registers xuloom-core; reopen your terminal afterward.\nConfiguration/history are separate from Xuloom Full. Configure your model in /model or Settings.\nNo bundled generation, Scaling, SSH or external Agent backend. Ordinary local subagents, tools, Skills, MCP, hooks and model adapters remain available.\n", encoding="utf-8")
    record = {"edition": "core", "version": version, "sourceCommit": revision, "buildId": build, "baseRuntime": base, "omittedPackages": list(OMITTED)}
    (stage / "RELEASE.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
    # Verify the isolated installed runtime before exposing the final launch path.
    code = "import xuloom,sys; from xuloom import EngineConfig,QueryEngine; import asyncio; e=QueryEngine(EngineConfig()); assert e.config.edition=='core'; assert not e.plugins; assert not any(n.startswith(('xuloom.media','xuloom.scaling','xuloom.computer_use')) for n in sys.modules); asyncio.run(e.aclose()); print('Core runtime verified')"
    env = {key: value for key, value in __import__("os").environ.items() if not key.startswith(("XULOOM_", "OPENAI_", "ANTHROPIC_"))}
    with tempfile.TemporaryDirectory(prefix="xuloom-core-package-check-") as temporary:
        env.update(HOME=temporary, USERPROFILE=temporary, XULOOM_CONFIG_DIR=temporary + "/config", XULOOM_DATA_DIR=temporary + "/data")
        subprocess.run([str(stage / "resources/python/python.exe"), "-I", "-B", "-c", code], cwd=stage, env=env, check=True)
    if checks["source_hashes"]() != sources: raise SystemExit("Source changed during build")
    output.parent.mkdir(exist_ok=True)
    stage.rename(output)
    print(json.dumps({"package": str(output), "executable": str(output / "XuloomCore.exe"), **record}))


if __name__ == "__main__":
    main()
