"""Stage public application resources for the existing installation; never replace its EXE."""
import argparse
from datetime import datetime
import hashlib
import json
import runpy
from pathlib import Path
import shutil
import subprocess
import sys
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[2]
DESKTOP = ROOT / "desktop"


def source_hashes():
    files = set()
    for name in ("xuloom", "tests", "scripts", "examples", "docs", "desktop/src", "desktop/electron", "desktop/tests", "desktop/scripts", "desktop/cli"):
        files.update(p for p in (ROOT/name).rglob("*") if p.is_file() and p.suffix in {".py", ".md", ".tsx", ".ts", ".css", ".cjs", ".ps1", ".cmd"} and "__pycache__" not in p.parts)
    files.update(p for p in (ROOT / "desktop/electron/mobile").rglob("*") if p.is_file())
    vendor = ROOT / "desktop/vendor/anydive"
    files.update(p for name in ("app", "assets", "docs") for p in (vendor / name).rglob("*") if p.is_file())
    files.update(p for p in vendor.glob("*") if p.is_file())
    files.add(ROOT / "desktop/vite.config.ts")
    files.update(ROOT/name for name in ("setup.py", "pyproject.toml", "README.md", "README.en.md", "desktop/package.json", "desktop/package-lock.json", "xuloom/editions.json"))
    return {p.relative_to(ROOT).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(files)}


def manifest_root(stage):
    """Use the extended Windows path for inventory, including deep npm dependencies."""
    value = str(stage.absolute())
    if sys.platform != "win32" or value.startswith("\\\\?\\"):
        return stage
    return Path("\\\\?\\UNC\\" + value[2:] if value.startswith("\\\\") else "\\\\?\\" + value)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package-directory", type=Path, default=DESKTOP / "release/Xuloom-win32-x64")
    parser.add_argument("--validation-receipt", type=Path)
    args = parser.parse_args()
    sources = source_hashes()
    validation = None
    if args.validation_receipt:
        validation = json.loads(args.validation_receipt.read_text(encoding="utf-8"))
        if validation.get("passed") is not True or validation.get("sources") != sources:
            raise SystemExit("Validation receipt does not certify the current source")
        if validation.get('cleanSource') is True and (validation.get('sourceCommit') != subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
                or subprocess.check_output(['git','status','--porcelain','--untracked-files=normal'],cwd=ROOT).strip()):
            raise SystemExit('Clean validation no longer matches the candidate commit')
    package = args.package_directory.resolve()
    marker = package / "edition.json"
    product = json.loads(marker.read_text(encoding="utf-8")).get("edition", "full") if marker.is_file() else "full"
    if product not in {"full", "core"}: raise SystemExit("Unknown installed edition")
    executable = package / ("XuloomCore.exe" if product == "core" else "Xuloom.exe")
    renderer = DESKTOP / ("dist-core" if product == "core" else "dist")
    core = runpy.run_path(str(Path(__file__).with_name("build-core.py"))) if product == "core" else None
    if core:
        info = json.loads((renderer / "edition-build.json").read_text(encoding="utf-8"))
        if info.get("edition") != "core" or any(Path(name).name in core["EXCLUDED_PAGES"] for name in info["modules"]):
            raise SystemExit("Build the Core renderer without Full pages before staging")
    if not executable.is_file() or not (package / "resources/python/python.exe").is_file():
        raise SystemExit("The existing installation and its bundled runtime are required")
    if not (renderer / "index.html").is_file():
        raise SystemExit("Run npm run build before staging resources")
    build_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    # Leave room for nested npm files in Windows resource updates.
    stage = DESKTOP / "build" / ("update-" + uuid.uuid4().hex[:12])
    stage.mkdir(parents=True)
    dependencies = stage / "dependencies"
    subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", "--no-compile", "--target", str(dependencies), "prompt_toolkit>=3.0,<4"], check=True)
    search = runpy.run_path(str(Path(__file__).with_name('bundled_search.py')))
    search['prepare_search'](dependencies)
    # setuptools copies incrementally; retired modules must not survive in wheels.
    cached = ROOT / "build/lib/xuloom"
    if cached.exists():
        if cached.resolve() != ROOT.resolve() / "build/lib/xuloom" or cached.is_symlink():
            raise SystemExit("Refusing a linked package build cache")
        shutil.rmtree(cached)
    wheels = stage / "wheels"; wheels.mkdir()
    subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-index", "--no-deps", "--no-build-isolation",
        "--wheel-dir", str(wheels), str(ROOT)], cwd=ROOT, check=True)
    wheel, = wheels.glob("xuloom-*.whl")
    with zipfile.ZipFile(wheel) as archive:
        metadata, = {name.split("/")[0] for name in archive.namelist() if ".dist-info/" in name}
        for member in archive.infolist():
            relative = Path(member.filename)
            if member.is_dir(): continue
            if relative.is_absolute() or ".." in relative.parts:
                raise SystemExit("Invalid wheel member")
            if relative.parts[0] == "xuloom": target = stage / relative
            elif relative.parts[0] == metadata: target = stage / "metadata" / Path(*relative.parts[1:])
            else: raise SystemExit("Unexpected distribution root: " + relative.parts[0])
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read(member))
    source = ROOT / "xuloom"
    if (source / "editions.json").read_bytes() != (stage / "xuloom/editions.json").read_bytes():
        raise SystemExit("Edition manifest does not match public source")
    for pattern in ("*.py", "*.md"):
        expected = {path.relative_to(source) for path in source.rglob(pattern)}
        actual = {path.relative_to(stage / "xuloom") for path in (stage / "xuloom").rglob(pattern)}
        if expected != actual or any((source / path).read_bytes() != (stage / "xuloom" / path).read_bytes() for path in expected):
            raise SystemExit("Wheel resources do not match public source")
    skills = sorted(path.parent.name for path in (stage / "xuloom/skills/builtin").glob("*/SKILL.md"))
    if skills != ['code-development', 'code-review', 'data-analysis', 'debug-issue', 'document-summary', 'document-writing', 'experiment-design', 'skill-creator', 'web-research']:
        raise SystemExit("Unexpected bundled skills")
    app = stage / "app"; app.mkdir()
    shutil.copytree(renderer, app / "dist")
    shutil.copytree(DESKTOP / "electron", app / "electron")
    if not core:
        subprocess.run(["node", str(DESKTOP / "scripts/bundle-anydive.cjs"), str(app)], check=True)
    if core:
        for name in core["OMITTED"]:
            target = stage / "xuloom" / name
            if not target.resolve().is_relative_to((stage / "xuloom").resolve()) or target.is_symlink():
                raise SystemExit("Unsafe optional package path")
            if target.exists(): shutil.rmtree(target)
        (stage / "xuloom/tools/media_tool.py").unlink(missing_ok=True)
        (stage / "xuloom/edition.json").write_text('{"edition":"core"}\n', encoding="utf-8")
        for name in ("remote-workspace.cjs", "maintenance.cjs", "browser-capture.cjs", "anydive.cjs"):
            (app / "electron" / name).unlink(missing_ok=True)
        skills = []
    version = json.loads((DESKTOP / "package.json").read_text(encoding="utf-8"))["version"]
    if metadata != "xuloom-" + version + ".dist-info":
        raise SystemExit("Python distribution and application versions must match")
    (app / "package.json").write_text(json.dumps({"name": "xuloom-core-desktop" if core else "xuloom-desktop", "productName": "Xuloom Core" if core else "Xuloom", "edition": product,
        "version": version, "main": "electron/main.cjs", "buildId": build_id}, indent=2), encoding="utf-8")
    if validation:
        shutil.copyfile(args.validation_receipt, app / "build-validation.json")
    subprocess.run([str(package / "resources/python/python.exe"), "-I", "-B", "-c",
        "import sys;sys.path[:0]=[sys.argv[1],sys.argv[1]+'/dependencies'];import xuloom,xuloom.core.session_mutation,xuloom.core.engine,xuloom.skills.terminal;from xuloom.protocols.mcp_bridge import MCP_AVAILABLE;assert MCP_AVAILABLE;assert xuloom.__version__==sys.argv[2];print('Staged engine, version and bundled dependencies verified')",
        str(stage), version], cwd=stage, check=True)
    manifest = {"edition": product, "metadataDirectory": metadata, "buildId": build_id, "pythonPackages": [p.name for p in dependencies.iterdir() if p.name != "__pycache__"],
        "originalExeSha256": hashlib.sha256(executable.read_bytes()).hexdigest(), "bundledSkills": skills}
    replacements = ['resources/app', 'resources/python/Lib/site-packages/xuloom']
    replacements += ['resources/python/Lib/site-packages/' + name for name in manifest['pythonPackages']]
    policy = runpy.run_path(str(DESKTOP / 'scripts/package_content.py'))
    manifest['retiredFiles'] = policy['retirements'](package, replacements)
    if source_hashes() != sources: raise SystemExit("Source changed while staging")
    provenance = dict(edition=product, sourceCommit=subprocess.check_output(["git", "rev-parse", "HEAD"],cwd=ROOT,text=True).strip(),
        sourceHashes=sources, sourceTreeSha256=hashlib.sha256(json.dumps(sources,sort_keys=True).encode()).hexdigest(),
        dirty=bool(subprocess.check_output(["git","status","--porcelain"],cwd=ROOT)),
        validationReceiptSha256=hashlib.sha256(args.validation_receipt.read_bytes()).hexdigest() if validation else None)
    (app/"build-provenance.json").write_text(json.dumps(provenance,indent=2),encoding="utf-8")
    release = package / "RELEASE.json"
    record = json.loads(release.read_text(encoding="utf-8")) if release.is_file() else {}
    record.update(version=version, tag="v" + version, edition=product, buildId=build_id, sourceCommit=provenance["sourceCommit"])
    (stage / "RELEASE.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
    inventory = manifest_root(stage)
    manifest.update(**provenance, resourceHashes={p.relative_to(inventory).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
        for directory in ("xuloom", "app", "metadata", "dependencies")
        for p in sorted((inventory/directory).rglob("*")) if p.is_file() and "__pycache__" not in p.parts})
    manifest["resourceHashes"]["RELEASE.json"] = hashlib.sha256((stage / "RELEASE.json").read_bytes()).hexdigest()
    if validation: shutil.copyfile(args.validation_receipt,stage/"validation-receipt.json")
    (stage / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    search['validate_search_executables'](inventory)
    print(json.dumps({"stage": str(stage), "target": str(package), **manifest}))


if __name__ == "__main__":
    main()
