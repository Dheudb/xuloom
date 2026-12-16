"""Offline large-history benchmark. Run from the checkout root, with optional --source PATH."""
import argparse
import asyncio
import os
from pathlib import Path
import statistics
import sys
import tempfile
import time
import tracemalloc
from unittest.mock import patch


def rotations(root, size):
    """Include two periodic full snapshots, then recover a journal after reopening."""
    from xuloom.core import storage
    from xuloom.core.session import SessionManager
    messages = [{"role": "user", "content": str(i) + "x" * 10000} for i in range(size * 100)]
    directory = root / str(size)
    sizes = []
    publish = storage._atomic_write

    def count_bytes(path, write, **kwargs):
        publish(path, write, **kwargs)
        if Path(path).name == "trial.json":
            sizes.append(Path(path).stat().st_size)

    with SessionManager(directory) as manager:
        assert manager.save_session_state("trial", messages)
        start = time.perf_counter()
        with patch.object(storage, "_atomic_write", count_bytes):
            for i in range(1, 66):
                messages.append({"role": "assistant", "content": f"answer {i}"})
                assert manager.save_session_state("trial", messages, {"turn": i}), manager.last_save_error
        elapsed = time.perf_counter() - start
    with SessionManager(directory) as reader:
        state = reader.load_session_state("trial")
        assert state["messages"] == messages and state["metadata"] == {"turn": 65}
    full = [i for i, n in enumerate(sizes, 1) if n >= 1024**2]
    print(size, "MB", len(sizes), "saves", len(full), "full snapshots", full if len(full) < 10 else "",
          "bytes", sum(sizes), "elapsed ms", round(1000 * elapsed, 1), flush=True)


async def measure(root, size, runs, memory=False):
    from xuloom.core import storage
    from xuloom import ApprovalPolicy, EngineConfig, QueryEngine, ToolCall, model_response, tool
    from xuloom.core.session import SessionManager
    from xuloom.testing import ScriptedModel

    @tool(read_only=True)
    async def echo(index: int):
        """Return one number."""
        return str(index)

    base = EngineConfig(cwd=str(root), edition="core", collaboration_mode="solo",
                        approval_policy=ApprovalPolicy("full"), extra_tools=(echo,))
    history = [{"role": "user" if i % 2 == 0 else "assistant",
                "content": [{"type": "text", "text": "x" * 10000}]} for i in range(size * 100)]
    history.append({"role": "user", "_is_meta": True, "_origin": "system",
                    "content": "[CompactionBoundary: benchmark]"})
    for count in (0, 30):
        samples = []
        for _ in range(runs):
            script = [model_response(text="ok", input_tokens=30, output_tokens=2)]
            if count:
                script.insert(0, model_response(tool_calls=[
                    ToolCall(f"r{i}", "echo", {"index": i}) for i in range(count)], input_tokens=30, output_tokens=2))
            with ScriptedModel(script) as model:
                async with QueryEngine(model.config(base)) as engine:
                    # Hold auxiliary traffic constant so the model only serves actor requests.
                    engine.session_memory_manager.should_extract = lambda *_: False
                    engine.memory_extractor.should_extract = lambda *_: False
                    engine.messages.extend(history)
                    engine._update_compact_boundary()
                    engine._sync_message_context()
                    assert engine.persist_session_state()
                    lag = []
                    written = []
                    publish = storage.atomic_bytes

                    def count_bytes(path, content):
                        if str(path) == engine.session_manager.last_save_path:
                            written.append(len(content))
                        return publish(path, content)

                    async def heartbeat():
                        while True:
                            start = time.perf_counter()
                            await asyncio.sleep(0.01)
                            lag.append(1000 * (time.perf_counter() - start) - 10)

                    beat = asyncio.create_task(heartbeat())
                    await asyncio.sleep(.03)
                    if memory:
                        tracemalloc.start()
                    start = time.perf_counter()
                    try:
                        with patch.object(storage, "atomic_bytes", count_bytes):
                            result = await engine.run("measure", sys_print_callback=lambda *_: None)
                        elapsed = 1000 * (time.perf_counter() - start)
                        await asyncio.sleep(.03)
                    finally:
                        if memory:
                            _, peak = tracemalloc.get_traced_memory()
                            tracemalloc.stop()
                        beat.cancel()
                        await asyncio.gather(beat, return_exceptions=True)
                    assert result.ok and len(model.requests) == 1 + bool(count), (result, len(model.requests))
                    with SessionManager(cwd=str(root)) as reader:
                        state = reader.load_session_state(engine.session_id)
                    assert state["messages"][:len(history)] == history
                    assert len(state["metadata"]["tool_activity"]["recent"]) == count
                    assert state["metadata"]["last_run_result"]["ok"]
                    assert written
                    metrics = [round(peak / 1024**2, 3)] if memory else [round(elapsed, 1), round(max(lag), 1)]
                    samples.append([*metrics, len(written), sum(written)])
        label = "peak MiB" if memory else "elapsed ms, lag ms"
        print(size, "MB", count, "reads", samples, "median", label, "commits, bytes",
              [statistics.median(column) for column in zip(*samples)], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--sizes", type=int, nargs="+", default=[5, 20])
    parser.add_argument("--rotations", action="store_true", help="measure a 65-save series including snapshot rotation")
    parser.add_argument("--memory", action="store_true", help="measure traced Python allocations separately from timing")
    args = parser.parse_args()
    sys.path.insert(0, str(args.source.resolve()))
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("XULOOM_", "OPENAI_", "ANTHROPIC_"))}
        env.update(XULOOM_DATA_DIR=str(root / "data"), XULOOM_CONFIG_DIR=str(root / "config"),
                   HOME=folder, USERPROFILE=folder)
        with patch.dict(os.environ, env, clear=True):
            for size in args.sizes:
                if args.rotations:
                    rotations(root, size)
                else:
                    asyncio.run(measure(root, size, args.runs, args.memory))
