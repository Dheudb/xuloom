"""Isolated cold replay, rotation and prefix costs. Use --source to compare checkouts."""
import argparse
import gc
from pathlib import Path
from statistics import median
import sys
import tempfile
import time
import tracemalloc
from unittest.mock import patch


def sample(fn, memory):
    gc.collect()
    if memory:
        tracemalloc.start()
    start = time.perf_counter()
    value = fn()
    elapsed = (time.perf_counter() - start) * 1000
    if memory:
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        return value, round(peak / 1024**2, 3)
    return value, round(elapsed, 2)


def run(root, count, chars, runs, memory):
    from xuloom.core.session import SessionManager
    from xuloom.core import session_journal
    messages = [{"role": "user", "content": [{"type": "text", "text": str(i) + "x" * chars}]} for i in range(count)]
    samples = []
    with SessionManager(root) as writer:
        assert writer.save_session_state("cold", messages)
        for turn in range(runs):
            messages.append({"role": "assistant", "content": str(turn)})
            assert writer.save_session_state("cold", messages)
            with SessionManager(root) as reader:
                state, cold = sample(lambda: reader.load_session_state("cold"), memory)
                assert state["messages"] == messages
            path = writer.last_save_path
            (_, keep), prefix = sample(lambda: writer._freeze(path, messages, {}), memory)
            assert keep == len(messages)
            with patch.object(session_journal, "SNAPSHOT_INTERVAL", 2):
                ok, merge = sample(lambda: writer.save_session_state("cold", messages), memory)
            assert ok and not session_journal.snapshot_path(path).exists()
            assert session_journal.read_checkpoint(path)["messages"] == messages
            samples.append([cold, prefix, merge])
    print(count, chars, "cold, prefix, merge", "MiB" if memory else "ms",
          [median(column) for column in zip(*samples)], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--runs", type=int, default=3)
    args = parser.parse_args()
    sys.path.insert(0, str(args.source.resolve()))
    for count, chars in [(2000, 10000), (30000, 600)]:
        for memory in (False, True):
            with tempfile.TemporaryDirectory() as temp:
                run(temp, count, chars, 1 if memory else args.runs, memory)
