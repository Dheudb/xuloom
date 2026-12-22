"""Offline persistence benchmark. Run with --root <checkout> --mode quick|full --output <file>."""
import argparse
import asyncio
from contextlib import contextmanager
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import platform
import sys
import tempfile
from time import perf_counter
from unittest.mock import patch

STAMP = "2026-01-01T00:00:00Z"
SID = "history"
TURN = "one-turn"
CHARS = 4000


def ms(start):
    return (perf_counter() - start) * 1000


def distribution(values):
    if not values:
        return {"samples": 0}
    rows = sorted(values)
    return {"samples": len(rows), "total": round(sum(rows), 3), "max": round(rows[-1], 3),
            **{f"p{p}": round(rows[math.ceil(p * len(rows) / 100) - 1], 3) for p in (50, 95, 99)}}


def peak_rss():
    """Process lifetime high water mark, including imports."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("size", wintypes.DWORD), ("faults", wintypes.DWORD),
                        ("peak", ctypes.c_size_t), ("other", ctypes.c_size_t * 7)]

        counters = Counters()
        counters.size = ctypes.sizeof(counters)
        handle = ctypes.windll.kernel32.GetCurrentProcess
        handle.restype = wintypes.HANDLE
        if not ctypes.windll.psapi.GetProcessMemoryInfo(wintypes.HANDLE(handle()), ctypes.byref(counters), counters.size):
            raise ctypes.WinError()
        return counters.peak
    import resource
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == "darwin" else 1024)


@contextmanager
def measure_writes():
    """Observe logical bytes committed by the real atomic writer; no file-system block accounting."""
    from xuloom.core import storage
    original = storage._atomic_write
    totals = []

    def measured(path, write, **options):
        def count(stream):
            value = write(stream)
            totals.append(stream.tell())
            return value
        return original(path, count, **options)

    with patch.object(storage, "_atomic_write", measured):
        yield totals


def receipt(index):
    from xuloom.core.messages import create_assistant_message, create_tool_result_message
    name = "sample_tool"
    identity = f"call-{index:05d}"
    raw = identity.ljust(CHARS, ".")
    args = {"index": index}
    digest = sha256(json.dumps([name, args], sort_keys=True).encode()).hexdigest()
    block = {"type": "tool_result", "tool_use_id": identity, "content": raw, "is_error": False}
    row = {"requested_name": name, "tool_name": name, "tool_use_id": identity, "status": "ok",
           "result_preview": raw[:280], "tool_result": block, "user_turn_id": TURN, "input_digest": digest,
           "media": [], "receipt_scope": "a" * 64}
    call = {"type": "tool_use", "name": name, "id": identity, "input": args}
    assistant = create_assistant_message([call], msg_uuid=f"a{index}", timestamp=STAMP)
    result = create_tool_result_message([block], msg_uuid=f"r{index}", source_assistant_uuid=f"a{index}", timestamp=STAMP)
    return row, assistant, result


def verify_activity(state, count):
    history = state["messages"]
    recent = state["metadata"]["tool_activity"]["recent"]
    if len(recent) != count or len(history) != 2 * count + 1:
        raise ValueError("Missing messages or receipts")
    for i, row in enumerate(reversed(recent), 1):
        expected, assistant, result = receipt(i)
        if row != expected or history[i * 2 - 1] != assistant or history[i * 2] != result:
            raise ValueError(f"Receipt or message mismatch at {i}")


async def run_checkpoints(marks):
    from test_model_adapters import AdapterFixture
    from xuloom.core import session_journal as journal
    from xuloom.core.messages import create_user_message
    from xuloom.core.session import SessionManager
    from xuloom.core.tool_execution import _stage_result

    ctx = AdapterFixture()
    await ctx.asyncSetUp()
    results = {}
    try:
        async with ctx.engine() as engine:
            manager = engine.session_manager
            engine.require_writer()
            engine.messages.append(create_user_message("A" * 1_100_000, msg_uuid=TURN, timestamp=STAMP))
            await engine._confirm_checkpoint()
            path = Path(manager._session_path(engine.session_id))
            seed_bytes = path.stat().st_size
            gaps, saves, stages, sizes, freezes, builds = [], [], [], [], [], []
            full, deltas = [], []
            original_freeze = manager._freeze

            def freeze(*args, **kwargs):
                start = perf_counter()
                value = original_freeze(*args, **kwargs)
                freezes.append(ms(start))
                return value

            # Release 0.3.1 separates metadata assembly from the public detached export.
            from xuloom.core.engine_parts import persistence
            provider, field = ((persistence, "_session_fields") if hasattr(persistence, "_session_fields")
                               else (engine, "_build_session_metadata"))
            original_build = getattr(provider, field)

            def build(*args, **kwargs):
                start = perf_counter()
                value = original_build(*args, **kwargs)
                builds.append(ms(start))
                return value

            async def heartbeat():
                while True:
                    start = perf_counter()
                    await asyncio.sleep(.001)
                    gaps.append(ms(start))

            with (patch.object(manager, "_freeze", freeze), patch.object(provider, field, build),
                  measure_writes() as writes):
                for i in range(1, max(marks) + 1):
                    row, assistant, result = receipt(i)
                    engine.messages.extend([assistant, result])
                    start = perf_counter()
                    _stage_result(engine, row, row["tool_result"]["content"])
                    stages.append(ms(start))
                    writes.clear()
                    pulse = asyncio.create_task(heartbeat())
                    try:
                        await asyncio.sleep(0)
                        start = perf_counter()
                        await engine._confirm_checkpoint()
                        saves.append(ms(start))
                        await asyncio.sleep(.001)
                    finally:
                        pulse.cancel()
                        await asyncio.gather(pulse, return_exceptions=True)
                    if not writes:
                        raise RuntimeError("Unmeasured storage path")
                    sizes.append(sum(writes))
                    delta = manager._baseline is not None and manager._baseline.entries
                    (deltas if delta else full).append(saves[-1])
                    if i not in marks:
                        continue
                    if len(builds) != i or len(freezes) != i:
                        raise RuntimeError("Missed or repeated metadata assembly during checkpoint")
                    with SessionManager(manager.session_dir) as reader:
                        start = perf_counter()
                        restored = reader.load_session_state(engine.session_id)
                        load = ms(start)
                    verify_activity(restored, i)
                    encoding = []
                    for _ in range(3):
                        start = perf_counter()
                        logical = len(journal.encode(restored["metadata"]))
                        encoding.append(ms(start))
                    on_disk = journal.decode(path.read_bytes())
                    physical = len(journal.encode(on_disk["metadata"]))
                    del on_disk, restored
                    results[str(i)] = dict(seed_bytes=seed_bytes, writes_bytes=sum(sizes), last_write_bytes=sizes[-1],
                        full_ms=distribution(full), incremental_ms=distribution(deltas), save_ms=distribution(saves),
                        freeze_ms=distribution(freezes), metadata_build_ms=distribution(builds),
                        stage_ms=distribution(stages), loop_gap_ms=distribution(gaps),
                        peak_rss_bytes=peak_rss(), restore_ms=round(load, 3), retained_receipts=i,
                        logical_metadata_bytes=logical, head_metadata_bytes=physical, metadata_encode_ms=distribution(encoding))
                    print(f"{i} receipts: {len(full)} full, {len(deltas)} incremental, {sum(sizes)} bytes, "
                          f"{physical} bytes head metadata, {sum(saves):.1f} ms saved", flush=True)
    finally:
        await ctx.asyncTearDown()
    return results


def run_history(count, directory, samples):
    from xuloom.core.session import SessionManager
    from xuloom.core import session_journal as journal
    data = {}

    def record(key, value):
        data.setdefault(key, []).append(value)

    for trial in range(samples):
        folder = directory / f"{count}-{trial}"
        messages = [{"role": "user" if i % 2 == 0 else "assistant",
                     "content": str(i).ljust(1100 if count == 1000 else 100, ".")} for i in range(count)]
        with SessionManager(folder) as manager, measure_writes() as writes:
            manager.acquire_writer(SID)

            def save(label):
                writes.clear()
                start = perf_counter()
                if not manager.save_session_state(SID, messages, {"scenario": "history"}):
                    raise RuntimeError(manager.last_save_error)
                record(label + "_ms", ms(start))
                record(label + "_bytes", sum(writes))

            save("snapshot")
            start = perf_counter()
            _, keep = manager._baseline.freeze(messages, manager._make_json_safe)
            record("prefix_ms", ms(start))
            if keep != count:
                raise ValueError("Unchanged prefix was not preserved")
            messages.append({"role": "user", "content": "append"})
            save("append")
            # Distinguish a small delta from an extra snapshot copy on filesystems without hard links.
            record("append_primary_bytes", Path(manager._session_path(SID)).stat().st_size)
            if not manager._baseline.entries:
                raise ValueError("Expected an incremental save")
            path = Path(manager._session_path(SID))
            start = perf_counter()
            decoded = journal.read_checkpoint(path)
            record("read_replay_ms", ms(start))
            if decoded["messages"] != messages:
                raise ValueError("Invalid incremental replay")
            del decoded
            with SessionManager(folder) as reader:
                start = perf_counter()
                restored = reader.load_session_state(SID)
                record("restore_ms", ms(start))
                if restored["messages"] != messages:
                    raise ValueError("Cold restore changed history")
                del restored
            messages[-1]["content"] = "edit"
            save("small_edit")
            while len(manager._baseline.entries) < journal.SNAPSHOT_INTERVAL - 1:
                before = len(manager._baseline.entries)
                save("unchanged")
                if len(manager._baseline.entries) <= before:
                    raise ValueError("Unexpected early snapshot rotation")
            save("merge")
            if manager._baseline.entries or journal.read_checkpoint(path)["messages"] != messages:
                raise ValueError("Snapshot rotation did not preserve history")
            messages[0]["content"] = "changed first message"
            save("early_edit")
            messages[:] = [{"role": "user", "content": "summary"}, *messages[-20:]]
            save("compacted")
            with SessionManager(folder) as reader:
                if reader.load_session(SID) != messages:
                    raise ValueError("Compacted history did not persist")
    print(f"{count} history rows x {samples}: {distribution(data['restore_ms'])} ms restore", flush=True)
    return {**{k: distribution(v) for k, v in data.items()}, "peak_rss_bytes": peak_rss()}


async def run(root, mode, folder, output):
    sys.path[:0] = [str(root), str(root / "tests")]
    import xuloom
    if not Path(xuloom.__file__).resolve().is_relative_to(root):
        raise ValueError("Wrong Xuloom import root")
    full = mode == "full"
    samples = 3 if full else 1
    marks = [1, 50, 100, 250, 500, 1000] if full else [1, 40]
    report = {"script_sha256": sha256(Path(__file__).read_bytes()).hexdigest(), "mode": mode,
              "cpu_count": os.cpu_count(), "version": xuloom.__version__, "platform": platform.platform(),
              "python": platform.python_version(), "receipt_chars": CHARS, "history_trials": samples,
              "warmup": "one initial seed checkpoint; timings exclude fixture setup",
              "checkpoints": await run_checkpoints(marks), "history": {}, "complete": False}
    output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    for count in ([1000, 10000, 100000] if full else [1000]):
        report["history"][str(count)] = run_history(count, folder, samples)
    report["complete"] = True
    output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


def compare(before, after):
    """Detect deterministic I/O regressions; wall-clock times remain observations."""
    keys = ("script_sha256", "mode", "receipt_chars", "history_trials")
    if (not before.get("complete") or not after.get("complete") or any(before[key] != after[key] for key in keys)
            or any(before[key].keys() != after[key].keys() for key in ("checkpoints", "history"))):
        raise ValueError("Incomplete or different benchmark workloads")
    for name, current in after["checkpoints"].items():
        previous = before["checkpoints"][name]
        count = int(name)
        if (current["retained_receipts"] != count or
                current["full_ms"]["samples"] + current["incremental_ms"]["samples"] != count):
            raise ValueError(f"Receipt or publication count mismatch at {count}")
        if current["full_ms"]["samples"] > previous["full_ms"]["samples"] + 1:
            raise ValueError(f"Snapshot frequency regressed at {count}")
        if current["writes_bytes"] > previous["writes_bytes"] * 1.2 + 4096:
            raise ValueError(f"Cumulative writes regressed at {count}")
    for name, current in after["history"].items():
        if current["append_primary_bytes"]["max"] >= current["snapshot_bytes"]["p50"] / 2:
            raise ValueError(f"Append unexpectedly stored the full history at {name}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--mode", choices=("quick", "full"), default="quick")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--compare", type=Path, help="Validate against a prior result from this script and mode")
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    output = args.output.resolve()
    if args.compare and output == args.compare.resolve():
        parser.error("Use different files for baseline and output")
    before = json.loads(args.compare.read_text(encoding="utf-8")) if args.compare else None
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="xuloom-session-bench-") as temp:
        home = Path(temp)
        for key in list(os.environ):
            if key.startswith(("XULOOM_", "OPENAI_", "ANTHROPIC_")):
                del os.environ[key]
        os.environ.update(HOME=temp, USERPROFILE=temp, XULOOM_DATA_DIR=str(home / "data"), XULOOM_CONFIG_DIR=str(home / "config"))
        sys.dont_write_bytecode = True
        previous = Path.cwd()
        try:
            os.chdir(home)
            asyncio.run(run(root, args.mode, home, output))
        finally:
            os.chdir(previous)
    if before is not None:
        compare(before, json.loads(output.read_text(encoding="utf-8")))
        print("Comparable workloads, complete recoveries and bounded writes")


if __name__ == "__main__":
    main()
