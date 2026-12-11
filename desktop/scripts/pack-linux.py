"""Build an Ubuntu/Debian amd64 package from verified Electron and a bundled CPython.

Build-only inputs are explicit; the installed app never downloads a runtime.
"""
import argparse
import hashlib
import json
from pathlib import Path
import platform
import runpy
import shutil
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[2]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--electron-archive', required=True, type=Path)
    parser.add_argument('--electron-sha256', required=True)
    parser.add_argument('--runtime', required=True, type=Path)
    parser.add_argument('--validation-receipt', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    if sys.platform != 'linux' or platform.machine() != 'x86_64':
        parser.error('Build on Linux x86_64 with dpkg-deb available')
    if args.output.exists():
        parser.error('Output already exists; existing packages are preserved')
    raw = args.electron_archive.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != args.electron_sha256:
        parser.error('Electron archive checksum differs from the upstream SHASUMS256.txt')
    validation = json.loads(args.validation_receipt.read_text(encoding='utf8'))
    hashes = runpy.run_path(str(ROOT / 'desktop/scripts/stage-update.py'))['source_hashes']()
    if not validation.get('passed') or validation.get('sources') != hashes or not validation.get('cleanSource'):
        parser.error('Validation receipt does not certify these release sources')
    metadata = json.loads((ROOT / 'desktop/package.json').read_text(encoding='utf8'))
    if not (args.runtime / 'bin/python3').is_file():
        parser.error('A relocatable CPython runtime is required')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='xuloom-deb-') as directory:
        stage = Path(directory)
        app = stage / 'opt/xuloom'
        app.mkdir(parents=True)
        with zipfile.ZipFile(args.electron_archive) as archive:
            if any(Path(n).is_absolute() or '..' in Path(n).parts for n in archive.namelist()):
                raise ValueError('Unsafe Electron archive member')
            archive.extractall(app)
        for name in ('electron', 'chrome-sandbox', 'chrome_crashpad_handler'):
            (app / name).chmod(0o755)
        (app / 'chrome-sandbox').chmod(0o4755)
        (app / 'electron').rename(app / 'xuloom')
        resources = app / 'resources'
        (resources / 'app').mkdir(parents=True)
        for name in ('dist', 'electron'):
            shutil.copytree(ROOT / 'desktop' / name, resources / 'app' / name)
        (resources / 'app/package.json').write_text(json.dumps({
            'name': metadata['name'], 'version': metadata['version'], 'main': 'electron/main.cjs',
            'productName': 'Xuloom'}), encoding='utf8')
        shutil.copy2(ROOT / 'xuloom/editions.json', resources / 'app/editions.json')
        shutil.copytree(args.runtime, resources / 'python', symlinks=True,
                        ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        (resources / 'engine').mkdir()
        shutil.copy2(args.validation_receipt, resources / 'app/build-validation.json')
        (resources / 'app/build-provenance.json').write_text(json.dumps({
            'version': metadata['version'], 'sourceCommit': validation['sourceCommit'], 'dirty': False,
            'sourceHashes': hashes, 'electronArchiveSha256': digest,
            'validationReceiptSha256': hashlib.sha256(args.validation_receipt.read_bytes()).hexdigest(),
        }), encoding='utf8')
        shutil.copy2(ROOT / 'LICENSE', app / 'LICENSE-Xuloom.txt')
        binaries = stage / 'usr/bin'
        binaries.mkdir(parents=True)
        for name, command in {
            'xuloom': 'exec /opt/xuloom/resources/python/bin/python3 -I -B -m xuloom "$@"',
            'xuloom-desktop': 'exec /opt/xuloom/xuloom "$@"',
        }.items():
            target = binaries / name
            target.write_text('#!/bin/sh\n' + command + '\n', encoding='utf8')
            target.chmod(0o755)
        desktop = stage / 'usr/share/applications'
        desktop.mkdir(parents=True)
        (desktop / 'xuloom.desktop').write_text(
            '[Desktop Entry]\nType=Application\nName=Xuloom\nExec=xuloom-desktop %U\n'
            'Icon=utilities-terminal\nTerminal=false\nCategories=Development;\n'
            'MimeType=x-scheme-handler/xuloom;\n', encoding='utf8')
        control = stage / 'DEBIAN'
        control.mkdir()
        (control / 'control').write_text(
            f"Package: xuloom\nVersion: {metadata['version']}\nArchitecture: amd64\n"
            'Maintainer: Xuloom contributors <noreply@github.com>\nSection: devel\nPriority: optional\n'
            'Depends: libgtk-3-0, libnss3, libasound2, libgbm1, libatk-bridge2.0-0, '
            'libx11-xcb1, libdrm2, libxshmfence1, libxrandr2, libxdamage1, libxcomposite1, '
            'libxcursor1, libxfixes3, libxss1, libxtst6, libatspi2.0-0, ripgrep\n'
            'Recommends: bubblewrap\nDescription: Xuloom desktop and CLI with bundled Python\n'
            ' Linux x86_64 preview. System isolation is opt-in and requires working bubblewrap.\n', encoding='utf8')
        subprocess.run(['dpkg-deb', '--root-owner-group', '-Zxz', '--build', str(stage), str(args.output.resolve())], check=True)
    print(args.output)


if __name__ == '__main__':
    main()
