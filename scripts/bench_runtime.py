"""Run both offline performance suites with the same checkout and comparator."""
import argparse
from pathlib import Path
import subprocess
import sys


def main():
    scripts = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=scripts.parent)
    parser.add_argument("--mode", choices=("quick", "full"), default="quick")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--compare-dir", type=Path)
    args = parser.parse_args()
    if args.compare_dir and args.compare_dir.resolve() == args.output_dir.resolve():
        parser.error("Baseline and output must be different directories")
    failed = []
    for suite in ("tools", "sessions"):
        filename = suite + ".json"
        cmd = [sys.executable, str(scripts / f"bench_{suite}.py"), "--root", str(args.root.resolve()),
               "--mode", args.mode, "--output", str(args.output_dir / filename)]
        if args.compare_dir:
            cmd.extend(["--compare", str(args.compare_dir / filename)])
        if subprocess.run(cmd).returncode:
            failed.append(suite)
    if failed:
        raise SystemExit("Benchmark failed: " + ", ".join(failed))


if __name__ == "__main__":
    main()
