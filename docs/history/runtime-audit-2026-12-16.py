"""Offline diagnostic probes. Run from checkout root with Python 3.10+."""

import asyncio
import json
import math
import os
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


async def probe(root):
    from xuloom import ApprovalPolicy, EngineConfig, QueryEngine, RunResult, ToolCall, model_response, tool
    from xuloom.testing import EvalCase, ScriptedModel, run_eval

    base = EngineConfig(
        cwd=str(root), edition="core", collaboration_mode="solo", approval_policy=ApprovalPolicy("full")
    )
    with ScriptedModel([model_response(text="one"), model_response(text="two")]) as model:
        async with QueryEngine(model.config(base)) as e:
            with patch.object(e, "persist_session_state", return_value=False) as save:
                r = await e.run("storage down", sys_print_callback=lambda *_: None)
                print(
                    "save failure:",
                    save.call_count,
                    "saves,",
                    len(model.requests),
                    "requests,",
                    r.reason,
                    r.persisted,
                )
    with ScriptedModel([model_response(text="one")]) as model:
        async with QueryEngine(model.config(base)) as e:
            await e.run("old message", sys_print_callback=lambda *_: None)

            def snapshot(request):
                from xuloom.core.session import SessionManager

                with SessionManager(cwd=str(root)) as reader:
                    print(
                        "on second request: new input on disk =",
                        "second_unique_prompt" in str(reader.load_session(e.session_id)),
                    )
                return model_response(text="two")

            model.script.append(snapshot)
            r = await e.run("second_unique_prompt", sys_print_callback=lambda *_: None)
            print("second turn:", r.reason)
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    marker = root / "late.txt"

    @tool
    def slow_write() -> str:
        """Write a marker when released."""
        started.set()
        if release.wait(timeout=12):
            marker.write_text("done", encoding="utf-8")
        finished.set()
        return "done"

    call = ToolCall("slow", "slow_write", {})
    with ScriptedModel([model_response(tool_calls=[call]), model_response(text="done")]) as model:
        async with QueryEngine(model.config(base, extra_tools=(slow_write,))) as e:
            task = asyncio.create_task(e.run("write", sys_print_callback=lambda *_: None))
            try:
                if not await asyncio.to_thread(started.wait, 8):
                    raise RuntimeError("Tool did not start")
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                try:
                    await asyncio.wait_for(e.aclose(), 6)
                except RuntimeError as error:
                    if "synchronous tool" not in str(error):
                        raise
                    print("close deferred:", error)
                print(
                    "after close attempt: exists",
                    marker.exists(),
                    "lease",
                    e.session_manager.owns_writer(e.session_id),
                    "uncertain",
                    e.in_progress_tools.get("slow", {}).get("recovery_uncertain"),
                )
            finally:
                release.set()
                await asyncio.to_thread(finished.wait, 3)
            await e.aclose()
            print("after thread release and close: exists", marker.exists(), "lease", e.session_manager.owns_writer(e.session_id))
    with ScriptedModel([]) as model:
        cases = [EvalCase("limit", "no response", checks=[{"type": "max_requests", "value": 0}])]
        report = await run_eval(cases, model.config(base))
        case = report.cases[0]
        print(
            "requests: actual",
            len(model.requests),
            "reported",
            case.requests,
            "reason",
            case.reason,
            "passed",
            case.passed,
        )
    print(
        "status",
        {
            r: RunResult("", r, True).status
            for r in ("cost_limit", "approval_required", "input_required", "session_busy")
        },
    )

    from xuloom.core.session import SessionManager

    with SessionManager(session_dir=root / "fault") as manager:
        if not manager.save_session_state("case", []):
            raise RuntimeError(manager.last_save_error)
        version = manager._version
        reads = 0

        def fail_after_publish(path):
            nonlocal reads
            reads += 1
            if reads == 2:
                raise OSError("simulated read failure")
            return version(path)

        messages = [{"role": "user", "content": "changed"}]
        with patch.object(manager, "_version", side_effect=fail_after_publish):
            print("save with failed readback", manager.save_session_state("case", messages))
        print(
            "visible revision",
            json.loads((root / "fault" / "case.json").read_bytes())["revision"],
            "retry",
            manager.save_session_state("case", messages),
            manager.last_save_error,
        )
    from xuloom.testing import ReplayModel

    tape = [
        {
            "turn": 1,
            "response": {
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "done"}],
                "usage": {"input_tokens": 100, "output_tokens": 10},
            },
        }
    ]
    with ReplayModel(tape) as replay:
        async with QueryEngine(
            replay.config(base, model="priced", model_prices={"priced": {"input": 1, "output": 2}})
        ) as e:
            r = await e.run("offline", sys_print_callback=lambda *_: None)
            print("replay", r.reason, "meter USD", e.cost_meter.task_usd, "usage", e.session_token_usage)
    from xuloom.scaling.control import Controller
    from xuloom.scaling.store import Store

    store = Store(root / "runs.sqlite3")
    with store.connection() as db:
        for i in range(1001):
            store.put_db(db, "run", {"id": f"run{i:04}", "nodes": [], "status": "completed"})
    controller = Controller(store=store, local=object())
    with patch.object(controller, "view", side_effect=lambda row: row["id"]):
        rows = await controller.dispatch("list", {})
    print("Scaling listing", len(rows), "newest row", rows[0], "latest missing", "run1000" not in rows)


async def benchmark(root):
    from xuloom import ApprovalPolicy, EngineConfig, QueryEngine, ToolCall, model_response, tool
    from xuloom.core.session import SessionManager
    from xuloom.testing import ScriptedModel

    def stats(samples):
        ordered = sorted(samples)
        return (
            f"p50={statistics.median(samples):.1f}ms p95={ordered[math.ceil(0.95 * len(samples)) - 1]:.1f}ms"
        )

    with SessionManager(session_dir=root / "bench") as manager:
        for count in (10, 100, 500):
            sid = f"bench{count}"
            messages = [
                {
                    "role": "user" if i % 2 == 0 else "assistant",
                    "content": [{"type": "text", "text": "a" * 10000}],
                }
                for i in range(count)
            ]
            samples = []
            for _ in range(21):
                start = time.perf_counter()
                if not manager.save_session_state(sid, messages):
                    raise RuntimeError(manager.last_save_error)
                samples.append((time.perf_counter() - start) * 1000)
            print("save", Path(manager.last_save_path).stat().st_size, stats(samples[1:]))
            assert manager.load_session(sid) == messages

    @tool(read_only=True)
    async def echo_probe(index: int):
        """Return the index."""
        return str(index)

    base = EngineConfig(cwd=str(root), collaboration_mode="solo", approval_policy=ApprovalPolicy("full"))
    for edition in ("core", "full"):
        times = []
        for _ in range(6):
            with ScriptedModel([model_response(text="ok", input_tokens=10, output_tokens=1)]) as model:
                config = model.config(base, edition=edition)
                start = time.perf_counter()
                async with QueryEngine(config) as e:
                    times.append(1000 * (time.perf_counter() - start))
                    result = await e.run("hello", sys_print_callback=lambda *_: None)
                    assert result.ok
                    request = model.requests[0]
        print(
            edition,
            "warm init median ms",
            round(statistics.median(times[1:]), 1),
            "first tools",
            len(request.tools),
            "system chars",
            len(request.system_prompt),
        )

    for count in (1, 10, 30):
        calls = [ToolCall(f"x{i}", "echo_probe", {"index": i}) for i in range(count)]
        with ScriptedModel(
            [
                model_response(tool_calls=calls, input_tokens=30, output_tokens=10),
                model_response(text="ok", input_tokens=30, output_tokens=2),
            ]
        ) as model:
            async with QueryEngine(model.config(base, edition="core", extra_tools=(echo_probe,))) as e:
                costs, sizes, lag = [], [], []
                original = e.persist_session_state

                def trace():
                    start = time.perf_counter()
                    ok = original()
                    costs.append((time.perf_counter() - start) * 1000)
                    sizes.append(Path(e.session_manager.last_save_path).stat().st_size)
                    return ok

                async def heartbeat():
                    while True:
                        start = time.perf_counter()
                        await asyncio.sleep(0.01)
                        lag.append((time.perf_counter() - start) * 1000 - 10)

                beat = asyncio.create_task(heartbeat())
                await asyncio.sleep(0.02)
                with patch.object(e, "persist_session_state", side_effect=trace):
                    start = time.perf_counter()
                    res = await e.run("echo", sys_print_callback=lambda *_: None)
                    elapsed = (time.perf_counter() - start) * 1000
                await asyncio.sleep(0.03)
                beat.cancel()
                await asyncio.gather(beat, return_exceptions=True)
                assert res.ok and len(model.requests) == 2
                results = model.requests[-1].messages[-1]["content"]
                assert len(results) == count and all(not row["is_error"] for row in results)
                print(
                    "tools",
                    count,
                    "requests",
                    len(model.requests),
                    "run ms",
                    round(elapsed, 1),
                    "saves",
                    len(costs),
                    "save ms",
                    round(sum(costs), 1),
                    "max lag ms",
                    round(max(lag), 1),
                    "checkpoint bytes",
                    sizes[-1],
                    "total bytes",
                    sum(sizes),
                )

    produced = asyncio.Event()

    async def stream(request):
        for _ in range(10000):
            await request.emit_text("x")
        produced.set()
        return model_response(text="x" * 10000, input_tokens=10, output_tokens=2500)

    with ScriptedModel([stream]) as model:
        async with QueryEngine(model.config(base, edition="core")) as e:
            iterator = e.submit_message("stream", sys_print_callback=lambda *_: None)
            first = await iterator.__anext__()
            await asyncio.wait_for(produced.wait(), timeout=5)
            print(
                "stream first",
                first["type"],
                "remaining deltas",
                len([1 async for ev in iterator if ev["type"] == "text_delta"]),
            )

    from xuloom.protocols.mcp_bridge import MCPBridge

    bridge = MCPBridge(str(root / "mock.json"))
    open_count = 0
    max_open = 0

    async def fake_connect(name, raw, ready, stop):
        nonlocal open_count, max_open
        open_count += 1
        max_open = max(max_open, open_count)
        await asyncio.sleep(0.1)
        open_count -= 1
        ready.set_result({})
        await stop.wait()

    config = {"mcpServers": {f"fixture{i}": {} for i in range(4)}}
    with (
        patch("xuloom.protocols.mcp_bridge.MCP_AVAILABLE", True),
        patch.object(bridge.store, "read", return_value=config),
        patch.object(bridge, "_connection", new=fake_connect),
    ):
        start = time.perf_counter()
        try:
            await bridge.load_and_connect()
            print(
                "4 mock MCP handshakes 100ms, peak",
                max_open,
                "elapsed ms",
                round((time.perf_counter() - start) * 1000, 1),
            )
        finally:
            await bridge.cleanup()

    from xuloom.agents.tasks import SubagentTasks

    tasks = SubagentTasks(limit=4, queue_limit=128)
    peak = 0

    async def worker(i):
        nonlocal peak
        peak = max(peak, len(tasks.running))
        await asyncio.sleep(0.002)
        return {"status": "completed", "agent_id": str(i)}

    for i in range(100):
        tasks.launch(str(i), worker(i))
    await asyncio.gather(*tasks.tasks.values())
    await tasks.close()
    print(
        "100 workers, peak",
        peak,
        "unsettled",
        tasks.has_unsettled_work(),
        "task refs after close",
        len(tasks.tasks),
        "result refs",
        len(tasks.results),
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("XULOOM_", "OPENAI_", "ANTHROPIC_"))}
        env.update(
            XULOOM_CONFIG_DIR=str(root / "config"),
            XULOOM_DATA_DIR=str(root / "data"),
            HOME=folder,
            USERPROFILE=folder,
        )
        with patch.dict(os.environ, env, clear=True):
            if "--benchmark" in sys.argv:
                asyncio.run(benchmark(root))
            else:
                asyncio.run(probe(root))
