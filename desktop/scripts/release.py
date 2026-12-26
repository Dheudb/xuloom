"""Archive verified resources with the existing runtime; never replace a running EXE."""
import argparse
import hashlib
import json
import re
import subprocess
import zipfile
import runpy
import os
import shutil
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DESKTOP = ROOT / "desktop"
CLI_ASSETS = ("Install-CLI.cmd", "Uninstall-CLI.cmd", "xuloom.cmd", "cli_install.py")
CONTENT = runpy.run_path(str(DESKTOP / 'scripts/package_content.py'))


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def archive_files(package, replacements=()):
    """Overlay complete resource trees in the ZIP, without mutating the installation."""
    trees = [(Path(target), Path(source)) for target, source in replacements]
    files = {}
    metadata = {target.name for target, _ in trees if target.name.startswith("xuloom-") and target.name.endswith(".dist-info")}
    for path in package.rglob("*"):
        relative = path.relative_to(package)
        if metadata and any(part.startswith("xuloom-") and part.endswith(".dist-info") and part not in metadata for part in relative.parts):
            continue
        if any(relative == target or target in relative.parents for target, _ in trees):
            continue
        files[relative] = path
    for target, source in trees:
        if target.is_absolute() or ".." in target.parts or not source.is_dir():
            raise ValueError("Invalid staged resource tree")
        if source.is_symlink() or getattr(source.lstat(), "st_file_attributes", 0) & 0x400:
            raise ValueError("Refusing a linked staged resource tree")
        for path in source.rglob("*"):
            files[target / path.relative_to(source)] = path
    return sorted(files.items())


def verify_provenance(app, revision, sources):
    provenance = json.loads((app / 'build-provenance.json').read_text(encoding='utf-8'))
    payload = (app / 'build-validation.json').read_bytes()
    validation = json.loads(payload)
    if provenance.get('dirty') is not False or provenance.get('sourceCommit') != revision or provenance.get('sourceHashes') != sources:
        raise ValueError('Application provenance does not match the clean release commit')
    if validation.get('passed') is not True or validation.get('cleanSource') is not True or validation.get('sourceCommit') != revision or validation.get('sources') != sources:
        raise ValueError('Validation does not certify the release commit')
    if hashlib.sha256(payload).hexdigest() != provenance.get('validationReceiptSha256'):
        raise ValueError('Packaged validation hash does not match provenance')
    return provenance


def write_archive(output, files, record, zip_program=None):
    """Standard Deflate ZIP in both paths; an optional compressor is build-only."""
    prefix = 'Xuloom-win32-x64/'
    names = [relative.as_posix().casefold() for relative, _ in files]
    if (len(set(names)) != len(names) or 'release.json' in names
            or any(relative.is_absolute() or '..' in relative.parts for relative, _ in files)):
        raise ValueError('Invalid release-relative file')
    if zip_program is None:
        with zipfile.ZipFile(output, 'x', compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            for relative, path in files:
                archive.write(path, prefix + relative.as_posix())
            archive.writestr(prefix + 'RELEASE.json', json.dumps(record, indent=2) + '\n')
        return
    program = Path(zip_program).resolve(strict=True)
    if output.exists():
        raise ValueError('Refusing to replace an existing archive')
    # This short-lived input tree contains only already-validated release files.
    # Hard links avoid copying the entire runtime; no target file is modified.
    with tempfile.TemporaryDirectory(prefix='xuloom-zip-input-') as temporary:
        root = Path(temporary)
        for relative, path in files:
            target = root / prefix / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(path, target)
            except OSError:
                shutil.copyfile(path, target)
        (root / prefix / 'RELEASE.json').write_text(json.dumps(record, indent=2) + '\n', encoding='utf-8')
        compressed = root / 'archive.zip'
        subprocess.run([str(program), 'a', '-tzip', '-mm=Deflate', '-mx=9', '-mfb=258', '-mpass=15', '-mmt=2', '-bd', '-bsp0',
                        str(compressed), 'Xuloom-win32-x64'], cwd=root, check=True)
        try:
            os.link(compressed, output)
        except FileExistsError:
            raise
        except OSError:
            with compressed.open('rb') as source, output.open('xb') as target:
                shutil.copyfileobj(source, target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--staged-resources", type=Path, help="Use a validated resource update without changing the running installation")
    parser.add_argument('--zip-program', type=Path, help='Optional trusted build-time 7-Zip console executable; always writes standard Deflate ZIP')
    args = parser.parse_args()
    if not re.fullmatch(r"v\d+\.\d+\.\d+(?:-[a-z0-9.]+)?", args.tag):
        raise SystemExit("Use a version tag such as v0.1.0")
    if git("status", "--porcelain", "--untracked-files=normal"):
        raise SystemExit("Commit the release sources before creating a distributable")
    package = DESKTOP / "release/Xuloom-win32-x64"
    app = package / "resources/app"
    site = package / "resources/python/Lib/site-packages/xuloom"
    replacements = []
    if args.staged_resources:
        stage = args.staged_resources.resolve()
        if not stage.is_relative_to((DESKTOP / "build").resolve()):
            raise SystemExit("Staged resources must be inside desktop/build")
        manifest = json.loads((stage / "manifest.json").read_text(encoding="utf-8"))
        if hashlib.sha256((package / "Xuloom.exe").read_bytes()).hexdigest() != manifest["originalExeSha256"]:
            raise SystemExit("Staged resources belong to a different runtime")
        metadata_directory = manifest["metadataDirectory"]
        if not re.fullmatch(r"xuloom-[0-9A-Za-z_.-]+\.dist-info", metadata_directory):
            raise SystemExit("Invalid staged package metadata")
        app, site = stage / "app", stage / "xuloom"
        replacements = [(Path("resources/app"), app), (Path("resources/python/Lib/site-packages/xuloom"), site),
            (Path("resources/python/Lib/site-packages") / metadata_directory, stage / "metadata")]
        for dependency in manifest["pythonPackages"]:
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", dependency) or dependency in {"xuloom", metadata_directory}:
                raise SystemExit("Invalid staged dependency")
            replacements.append((Path("resources/python/Lib/site-packages") / dependency, stage / "dependencies" / dependency))
        if len({target for target, _ in replacements}) != len(replacements):
            raise SystemExit("Duplicate staged resource tree")
        if ({p.name for p in app.iterdir()} - {"dist", "electron", "vendor", "package.json", "build-provenance.json", "build-validation.json"}
                or not {"dist", "electron", "package.json"} <= {p.name for p in app.iterdir()}):
            raise SystemExit("Unexpected staged application resource")
    metadata = json.loads((app / "package.json").read_text(encoding="utf-8"))
    if metadata["version"] != args.tag[1:]:
        raise SystemExit("Application resource version must match the release tag")
    revision = git('rev-parse', 'HEAD')
    verify_provenance(app, revision, runpy.run_path(str(DESKTOP/'scripts/stage-update.py'))['source_hashes']())
    vendor = app / "vendor"
    if {p.name for p in vendor.iterdir()} != {"anydive"}:
        raise SystemExit("Unexpected bundled desktop runtime")
    runtime = vendor / "anydive"
    if not (runtime / "node_modules/koffi/package.json").is_file():
        raise SystemExit("Missing AnyDive Windows dependencies")
    for name in ("LICENSE", "NOTICE.md", "NOTICE_zh.md", "SECURITY_zh.md", "package.json", "package-lock.json"):
        if (runtime / name).read_bytes() != (DESKTOP / "vendor/anydive" / name).read_bytes():
            raise SystemExit("Mismatched AnyDive resource " + name)
    # Reject old resources, missing new modules, and additional private skill payloads.
    for directory, installed, patterns in [
        (ROOT / "xuloom", site, ("*.py", "*.md")),
        (DESKTOP / "dist", app / "dist", ("*",)),
        (DESKTOP / "electron", app / "electron", ("*",)),
        *((DESKTOP / "vendor/anydive" / name, runtime / name, ("*",)) for name in ("app", "docs", "assets")),
    ]:
        source = {p.relative_to(directory) for pattern in patterns for p in directory.rglob(pattern) if p.is_file()}
        actual = {p.relative_to(installed) for pattern in patterns for p in installed.rglob(pattern) if p.is_file()}
        if source != actual or any((directory / name).read_bytes() != (installed / name).read_bytes() for name in source):
            raise SystemExit("Installed resources do not match source: " + directory.name)
    if sorted(p.parent.name for p in (site / "skills/builtin").glob("*/SKILL.md")) != ['code-development', 'code-review', 'data-analysis', 'debug-issue', 'document-summary', 'document-writing', 'experiment-design', 'skill-creator', 'web-research']:
        raise SystemExit("Unexpected bundled skills")
    # Only known application roots may be published. User state stays outside this package.
    allowed = {p.name for p in (DESKTOP / "node_modules/electron/dist").iterdir()} - {"electron.exe"}
    allowed.update({"Xuloom.exe", "START-HERE.txt", "LICENSE-Xuloom.txt", *CLI_ASSETS})
    if any(p.name not in allowed for p in package.iterdir()):
        raise SystemExit("Unexpected file in portable installation")
    if {p.name for p in (package / "resources").iterdir()} != {"app", "python", "default_app.asar"}:
        raise SystemExit("Unexpected resource directory")
    output = DESKTOP / "release" / f"Xuloom-{args.tag}-windows-x64.zip"
    checksum = output.with_name("SHA256SUMS.txt")
    if output.exists():
        raise SystemExit("Release archive already exists; never overwrite a published build")
    record = {"tag": args.tag, "sourceCommit": revision, "platform": "windows-x64",
              "version": metadata["version"], "buildId": metadata.get("buildId"),
              "bundledSkills": ['code-development', 'code-review', 'data-analysis', 'debug-issue', 'document-summary', 'document-writing', 'experiment-design', 'skill-creator', 'web-research']}
    skipped = 0
    files = []
    omitted = {}
    for relative, path in archive_files(package, replacements):
        if relative.as_posix() in CLI_ASSETS:
            continue  # Always package the public installer matching this source commit.
        if path.is_symlink() or getattr(path.lstat(), "st_file_attributes", 0) & 0x400:
            raise SystemExit("Refusing a linked package path")
        if not path.is_file():
            continue
        # pip's generated launcher embeds the build interpreter's absolute path.
        local_launcher = relative.as_posix() == "resources/python/Lib/site-packages/bin/xuloom.exe"
        reason = CONTENT['omitted_reason'](relative.as_posix())
        if reason or "__pycache__" in relative.parts or path.suffix in {".pyc", ".pyo"} or path.name == "direct_url.json" or local_launcher:
            skipped += 1
            category = reason or 'build cache and local metadata'
            omitted[category] = omitted.get(category, 0) + path.stat().st_size
            continue
        dependency_workspace = relative.as_posix().startswith("resources/python/Lib/site-packages/anthropic/")
        forbidden = {".git", ".xuloom", ".env", "history"}
        if not dependency_workspace:
            forbidden.add("workspaces")
        if any(part.lower() in forbidden for part in relative.parts):
            raise SystemExit("Refusing user/private data in archive")
        files.append((relative, path))
    files.extend((Path(name), DESKTOP / 'cli' / name) for name in CLI_ASSETS)
    record['compression'] = 'zip-deflate'
    record['omittedBytesByReason'] = omitted
    write_archive(output, files, record, args.zip_program)
    with zipfile.ZipFile(output) as archive:
        bad = archive.testzip()
        if bad:
            raise SystemExit("Archive integrity check failed: " + bad)
    hasher = hashlib.sha256()
    with output.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    digest = hasher.hexdigest()
    checksum.write_text(digest + "  " + output.name + "\n", encoding="utf-8")
    print(json.dumps({"archive": str(output), "bytes": output.stat().st_size, "sha256": digest,
                      "checksum": str(checksum), "sourceCommit": revision, "excludedCachesAndLocalMetadata": skipped}))


if __name__ == "__main__":
    main()
