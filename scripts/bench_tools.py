"""Offline engine tool benchmarks. See docs/bench-tools.md for scope and interpretation."""
import argparse
import asyncio
import cProfile
import gc
import hashlib
import json
import math
import os
import platform
import pstats
import sys
import tempfile
import threading
import time
import tracemalloc
import weakref
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from unittest.mock import patch


def distribution(samples):
    """All durations in milliseconds, nearest rank. Empty groups have no percentiles."""
    data = sorted(samples)
    if not data:
        return {"n": 0}
    return {"n": len(data), "total_ms": round(sum(data), 3), "max_ms": round(data[-1], 3),
            **{f"p{q}_ms": round(data[math.ceil(len(data) * q / 100) - 1], 3) for q in (50, 95, 99)}}


def resident_bytes():
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
                ("field" + str(i), ctypes.c_size_t) for i in range(8)]

        counters = Counters()
        counters.cb = ctypes.sizeof(counters)
        if ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.c_void_p(-1), ctypes.byref(counters), counters.cb):
            return counters.field1
    elif sys.platform.startswith("linux"):
        return int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    return None


@contextmanager
def observe_io():
    """Count logical bytes entering the shared atomic writer, including snapshots."""
    from xuloom.core import storage
    original = storage._atomic_write
    loop_id = threading.get_ident()
    stats = {"atomic_bytes": 0, "atomic_writes": 0, "archives": 0, "archives_on_loop": 0, "archive_bytes": 0,
             "archive_ms": 0.0}
    lock = threading.Lock()

    def observed(path, write, **kwargs):
        size = 0

        def wrapped(stream):
            nonlocal size
            result = write(stream)
            size = stream.tell()
            return result

        start = time.perf_counter()
        result = original(path, wrapped, **kwargs)
        elapsed = (time.perf_counter() - start) * 1000
        with lock:
            stats["atomic_bytes"] += size
            stats["atomic_writes"] += 1
            if Path(path).name.startswith("tool-result-"):
                stats["archives"] += 1
                stats["archives_on_loop"] += threading.get_ident() == loop_id
                stats["archive_bytes"] += size
                stats["archive_ms"] += elapsed
        return result

    with patch.object(storage, "_atomic_write", observed):
        yield stats


@asynccontextmanager
async def heartbeat():
    """Maximum observed loop gap, including the initial/final synchronous portions."""
    gaps = []
    start = time.perf_counter()
    last = start

    async def pulse():
        nonlocal last
        while True:
            await asyncio.sleep(.001)
            now = time.perf_counter()
            gaps.append((now - last) * 1000)
            last = now

    task = asyncio.create_task(pulse())
    try:
        yield gaps
    finally:
        gaps.append((time.perf_counter() - last) * 1000)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def block(index, name="probe", **params):
    return {"name": name, "id": f"{name}-{index}", "input": {"index": index, **params}}


def silent(*args):
    pass


async def invoke(engine, call):
    receipt = await engine._execute_tool_wrapper(call, silent)
    if receipt.get("is_error") or receipt.get("_cached") or receipt["tool_use_id"] != call["id"]:
        raise RuntimeError("Call rejected, replayed or mispaired: " + call["id"])
    return receipt


@asynccontextmanager
async def fixture():
    from test_model_adapters import AdapterFixture
    ctx = AdapterFixture()
    await ctx.asyncSetUp()
    try:
        yield ctx
    finally:
        await ctx.asyncTearDown()


def turn(engine):
    from xuloom.core.messages import create_user_message
    engine.messages.append(create_user_message("Run isolated checks", msg_uuid="benchmark"))
    engine._sync_message_context()


def make_tools(target):
    from xuloom import tool

    @tool(read_only=True)
    async def probe(index: int, size: int = 32, structured: bool = False, delay: float = 0):
        """Return deterministic local test data."""
        if delay:
            await asyncio.sleep(delay)
        content = "x" * size
        return {"index": index, "payload": content} if structured else content

    @tool
    async def append_row(index: int):
        """Append one numbered line within the temporary workspace."""
        with target.open("a", encoding="ascii") as stream:
            stream.write(str(index) + "\n")
        return str(index)

    return probe, append_row


async def calls(full):
    marks = (100, 500, 1000) if full else (5, 10, 20)
    out = {}
    async with fixture() as ctx:
        target = ctx.root / "work" / "effects.txt"
        tools = make_tools(target)
        async with ctx.engine(extra_tools=tools) as warm:
            turn(warm)
            await invoke(warm, block(0))
        async with ctx.engine(extra_tools=tools) as engine:
            turn(engine)
            elapsed = []
            rss = [resident_bytes()]
            with observe_io() as io:
                for i in range(1, marks[-1] + 1):
                    start = time.perf_counter()
                    receipt = await invoke(engine, block(i))
                    elapsed.append((time.perf_counter() - start) * 1000)
                    if receipt["content"] != "x" * 32:
                        raise RuntimeError("Small text contract changed")
                    if i % 10 == 0 or i in marks:
                        rss.append(resident_bytes())
                    if i in marks:
                        out[str(i)] = {**distribution(elapsed), **io, "rss_start": rss[0],
                                       "rss_peak": max(rss) if rss[0] is not None else None,
                                       "rss_end": rss[-1], "window": distribution(elapsed[-min(100, i):])}
                        print("calls", i, out[str(i)], file=sys.stderr, flush=True)
        async with ctx.engine(extra_tools=tools) as engine:
            turn(engine)
            n = 30 if full else 3
            for name in ("structured", "effect", "read_batch"):
                samples = []
                with observe_io() as io:
                    for i in range(n):
                        start = time.perf_counter()
                        if name == "read_batch":
                            batch = [block(10000 + 10 * i + k, delay=.002) for k in range(8)]
                            result = await engine._execute_tool_batches(batch, silent)
                            if ([r["tool_use_id"] for r in result] != [b["id"] for b in batch]
                                    or any(r["is_error"] for r in result)):
                                raise RuntimeError("Batch interrupted or receipt mismatch")
                        elif name == "structured":
                            receipt = await invoke(engine, block(i, structured=True))
                            if json.loads(receipt["content"]) != {"index": i, "payload": "x" * 32}:
                                raise RuntimeError("Business JSON contract changed")
                        else:
                            await invoke(engine, block(i, name="append_row"))
                        samples.append((time.perf_counter() - start) * 1000)
                    out[name] = {**distribution(samples), **io}
            if target.read_text().splitlines() != list(map(str, range(n))):
                raise RuntimeError("Side effect missing, reordered or duplicated")
    return out


@contextmanager
def observe_render():
    """Instrument the actual serializer, including already imported aliases."""
    from contextlib import ExitStack
    from xuloom.context.tool_results import serialize_tool_result
    costs = []

    def timed(*args, **kwargs):
        start = time.perf_counter()
        try:
            return serialize_tool_result(*args, **kwargs)
        finally:
            costs.append((time.perf_counter() - start) * 1000)

    with ExitStack() as stack:
        for key, module in list(sys.modules.items()):
            if key.startswith("xuloom.") and module is not None:
                for attr, obj in list(vars(module).items()):
                    if obj is serialize_tool_result:
                        stack.enter_context(patch.object(module, attr, timed))
        yield costs


async def outputs(full):
    sizes = (1024, 102400, 1048576, 10485760, 52428800) if full else (1024, 102400)
    count = 7 if full else 2
    out = {}
    for size in sizes:
        async with fixture() as ctx, ctx.engine(extra_tools=make_tools(ctx.root / "unused")) as engine:
            turn(engine)
            await invoke(engine, block(0, size=8192))
            times, renders, writes, gaps = [], [], [], []
            with observe_io() as io, observe_render() as costs:
                for i in range(1, count + 1):
                    costs.clear()
                    previous = io["archive_ms"]
                    async with heartbeat() as ticks:
                        start = time.perf_counter()
                        await invoke(engine, block(i, size=size))
                        times.append((time.perf_counter() - start) * 1000)
                    if not costs:
                        raise RuntimeError("Result renderer moved; update the benchmark observer")
                    renders.append(sum(costs))
                    writes.append(io["archive_ms"] - previous)
                    gaps.append(max(ticks))
            if size > 5000 and (io["archives"] != count or io["archive_bytes"] != size * count):
                raise RuntimeError("Expected one complete artifact per call")
            gc.collect()
            tracemalloc.start()
            try:
                await invoke(engine, block(count + 1, size=size))
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            out[str(size)] = {**io, "latency": distribution(times), "render_including_archive": distribution(renders),
                              "archive": distribution(writes), "loop_gap": distribution(gaps), "heap_peak": peak}
            print("outputs", size, out[str(size)]["latency"], file=sys.stderr, flush=True)
    return out


async def child_wave(width, fault):
    """Run actual local child engines under the same parent, without model/network traffic."""
    import re
    from test_model_adapters import ToolCall, model_response
    from xuloom.core.engine import QueryEngine

    async with fixture() as ctx, ctx.engine(collaboration_mode="auto") as parent:
        parent.require_writer()
        turn(parent)
        worker = parent.available_tools["agent_tool"]
        keys = [f"CHILD_{i:02d}_MARKER" for i in range(width)]
        for key in keys:
            (ctx.root / "work" / f"{key}.txt").write_text(f"evidence={key}", encoding="utf-8")
        entered, never = asyncio.Event(), asyncio.Event()
        starts, delays, durations = {}, [], []
        created, clients = [], []
        constructor = QueryEngine.__init__

        def observe_init(engine, *args, **kwargs):
            constructor(engine, *args, **kwargs)
            if engine.agent_depth:
                created.append(weakref.ref(engine))
                clients.extend(client for client in (engine.client, engine.compactor.client) if client is not None)

        async def step(request):
            content = json.dumps(request.messages)
            markers = set(re.findall(r"CHILD_\d+_MARKER", content))
            if len(markers) != 1 or not markers.issubset(keys):
                raise ValueError("Worker read another task or missing its marker")
            key = markers.pop()
            if f"evidence={key}" in content:
                return model_response(text="done " + key)
            delays.append((time.perf_counter() - starts[key]) * 1000)
            if fault and key == keys[0]:
                entered.set()
                await never.wait()
            if fault and key == keys[1]:
                raise ValueError("Controlled adapter exception")
            await asyncio.sleep(.003)
            return model_response(tool_calls=[ToolCall("read", "Read", {"file_path": f"{key}.txt"})])

        async def drive(key):
            starts[key] = time.perf_counter()
            try:
                return await worker._run_single_subagent(task=key, allowed_tools=["file_read_tool"], inherit_context=False,
                                                         parent_depth=0, parent_agent_id=parent.agent_id)
            finally:
                durations.append((time.perf_counter() - starts[key]) * 1000)

        ctx.adapter.script = [step] * (width * 6)
        before = set(asyncio.all_tasks())
        with patch.object(QueryEngine, "__init__", observe_init), observe_io() as io:
            start = time.perf_counter()
            async with heartbeat() as ticks:
                tasks = [asyncio.create_task(drive(key)) for key in keys]
                try:
                    if fault:
                        await asyncio.wait_for(entered.wait(), 30)
                        tasks[0].cancel()
                    rows = await asyncio.gather(*tasks, return_exceptions=True)
                finally:
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
            elapsed = (time.perf_counter() - start) * 1000
        for i, row in enumerate(rows):
            if fault and i == 0:
                if not isinstance(row, asyncio.CancelledError):
                    raise RuntimeError("Worker did not propagate cancellation")
            elif fault and i == 1:
                if not isinstance(row, dict) or row["status"] == "completed":
                    raise RuntimeError("Worker exception not reported")
            elif not isinstance(row, dict) or row["status"] != "completed" or row["result"] != "done " + keys[i]:
                raise RuntimeError(f"Missing or incorrect worker result at {i}: {row!r}"[:240])
        if len(created) != width or parent.tool_context["subagent_tasks"].input_events or any(not c.is_closed for c in clients):
            raise RuntimeError("Child lifecycle not closed")
        closed = len(clients)
        clients.clear()
        del rows, tasks, task, row
        ctx.adapter.requests.clear()
        ctx.adapter.script.clear()
        await asyncio.sleep(0)
        gc.collect()
        return dict(width=width, injected_faults=fault, elapsed_ms=round(elapsed, 3), latency=distribution(durations),
                    first_model_wait=distribution(delays), loop_gap=distribution(ticks), closed_clients=closed,
                    reachable_while_parent_open=sum(ref() is not None for ref in created),
                    pending_tasks=len(asyncio.all_tasks() - before), **io)


async def agents(full):
    results = {}
    await child_wave(1, False)
    for width in ((1, 4, 8, 16) if full else (1, 2)):
        trials = [await child_wave(width, False) for _ in range(3 if full else 1)]
        row = dict(wall=distribution([trial["elapsed_ms"] for trial in trials]), trials=trials)
        gc.collect()
        tracemalloc.start()
        try:
            await child_wave(width, False)
            row["heap_peak"] = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        results[str(width)] = row
        print("agents", width, row["wall"], file=sys.stderr, flush=True)
    results["faults"] = await child_wave(4 if full else 2, True)
    return results


def profile_rows(profiler):
    rows = {}
    interest = {"scope", "deepcopy", "_input_digest", "dumps", "_digest", "stat",
                "serialize_tool_result", "_build_session_metadata", "_make_json_safe", "_freeze", "observation_fields"}
    for (path, _, name), (primitive, total, own, inclusive, _) in pstats.Stats(profiler).stats.items():
        if name in interest or name.startswith("<built-in method") and ("stat>" in name or "sha256" in name):
            rows[f"{Path(path).stem}.{name}"] = dict(primitive=primitive, total=total, own_ms=round(own * 1000, 3),
                                                    inclusive_ms=round(inclusive * 1000, 3))
    return rows


async def profile(full):
    from xuloom.core.tool_feedback import scope
    from xuloom.core.tool_execution import _input_digest
    from xuloom import tool
    from copy import deepcopy
    count = 25 if full else 4
    out = {}

    @tool(read_only=True)
    async def metadata_probe(rows: list[dict[str, str]]):
        """Count rows passed through a validated custom tool."""
        return str(len(rows))

    async with fixture() as ctx, ctx.engine(extra_tools=(metadata_probe,)) as engine:
        turn(engine)
        for length in (1, 128):
            payload = {"rows": [{"text": "z" * 1024, "source": str(i)} for i in range(length)]}
            warm = block(0, "metadata_probe")
            warm["input"] = payload
            await invoke(engine, {**warm, "id": f"warm-{length}"})
            c = cProfile.Profile()
            c.enable()
            try:
                for i in range(count):
                    await invoke(engine, {**warm, "id": f"probe-{length}-{i}"})
            finally:
                c.disable()
            micro = {}
            for key, cb in (("scope", lambda: scope(engine)), ("deepcopy", lambda: deepcopy(payload)),
                            ("input_digest", lambda: _input_digest("metadata_probe", payload))):
                samples = []
                for _ in range(count * 10):
                    start = time.perf_counter()
                    cb()
                    samples.append((time.perf_counter() - start) * 1000)
                micro[key] = distribution(samples)
            out[str(length)] = dict(calls=count, main_thread=profile_rows(c), micro=micro)
    return out


SECTIONS = ("calls", "outputs", "agents", "profile")


def compare(before, after):
    """Require equal inputs and evidence. Wall-clock variance does not fail CI."""
    if (not before["complete"] or not after["complete"] or
            any(before[k] != after[k] for k in ("mode", "section", "script_sha256"))):
        raise ValueError("Cannot compare unfinished or different tool workloads")
    for section in SECTIONS:
        if after["section"] not in ("all", section):
            continue
        if before[section].keys() != after[section].keys():
            raise ValueError(f"Different inputs for {section}")
        for key, row in after[section].items():
            old = before[section][key]
            label = f"{section}/{key}"
            if section == "calls":
                if row["n"] != old["n"] or not row["atomic_bytes"]:
                    raise ValueError(f"Call count or persistence mismatch at {label}")
                if key.isdigit() and int(key) >= 100 and row["atomic_bytes"] > old["atomic_bytes"] * 1.2 + 4096:
                    raise ValueError(f"Call write volume regressed at {label}")
            elif section == "outputs":
                if any(row[k] != old[k] for k in ("archives", "archive_bytes")) or row["latency"]["n"] != old["latency"]["n"]:
                    raise ValueError(f"Archive or sample count mismatch at {label}")
                if row["archives_on_loop"]:
                    raise ValueError(f"Archive on event-loop thread at {label}")
            elif section == "agents":
                trials = row.get("trials", [row])
                if len(trials) != len(old.get("trials", [old])):
                    raise ValueError(f"Trial count mismatch at {label}")
                for trial in trials:
                    if trial["pending_tasks"] or trial["reachable_while_parent_open"]:
                        raise ValueError(f"Unreleased worker resources at {label}")
            elif row["calls"] != old["calls"]:
                raise ValueError(f"Profile sample count mismatch at {label}")


async def run(args):
    import xuloom
    if Path(xuloom.__file__).resolve().parent != args.root / "xuloom":
        raise RuntimeError("Imported another checkout")
    result = {"version": xuloom.__version__, "python": platform.python_version(), "platform": platform.system(),
              "mode": args.mode, "cpus": os.cpu_count(), "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              "section": args.section, "complete": False}
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result), encoding="utf-8")
    for section in SECTIONS:
        if args.section in ("all", section):
            result[section] = await globals()[section](args.mode == "full")
            if args.output:
                args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    result["complete"] = True
    if args.output:
        args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    else:
        print(json.dumps(result, indent=2))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("quick", "full"), default="quick")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--section", choices=(*SECTIONS, "all"), default="all")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--compare", type=Path, help="Validate against a previous JSON report")
    args = parser.parse_args()
    args.root = args.root.resolve(strict=True)
    if args.output:
        args.output = args.output.resolve()
    if args.compare and args.output == args.compare.resolve():
        parser.error("Use separate files for baseline and output")
    before = json.loads(args.compare.read_text(encoding="utf-8")) if args.compare else None
    sys.path[:0] = [str(args.root), str(args.root / "tests")]
    sys.dont_write_bytecode = True
    with tempfile.TemporaryDirectory(prefix="xuloom-tools-") as tmp:
        for key in list(os.environ):
            if key.upper().startswith(("XULOOM_", "ANTHROPIC_", "OPENAI_", "GIT_CONFIG_")):
                del os.environ[key]
        os.environ.update(HOME=tmp, USERPROFILE=tmp, XULOOM_CONFIG_DIR=tmp, XULOOM_DATA_DIR=tmp, XULOOM_NETWORK_MODE="direct")
        previous = Path.cwd()
        os.chdir(tmp)
        try:
            async def isolated():
                with patch("socket.socket.connect", side_effect=OSError("Tool benchmark forbids network connections")):
                    return await run(args)
            result = asyncio.run(isolated())
        finally:
            os.chdir(previous)
    if before is not None:
        compare(before, result)
        print("Comparable inputs, bounded writes, worker cleanup and off-loop archives", file=sys.stderr)


if __name__ == "__main__":
    main()
