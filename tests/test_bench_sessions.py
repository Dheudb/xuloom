"""Deterministic checks for the benchmark driver, no clock thresholds."""
from copy import deepcopy
from pathlib import Path
import runpy
import tempfile
import unittest

BENCH = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts" / "bench_sessions.py"))


class SessionBenchmarkTests(unittest.TestCase):
    def test_lost_or_detached_receipt_is_not_a_performance_gain(self):
        row, assistant, result = BENCH["receipt"](1)
        state = {"messages": [{"role": "user"}, assistant, result],
                 "metadata": {"tool_activity": {"recent": [row]}}}
        BENCH["verify_activity"](state, 1)
        for operation in ("omit", "unlink", "duplicate"):
            with self.subTest(operation=operation), self.assertRaises(ValueError):
                bad = deepcopy(state)
                rows = bad["metadata"]["tool_activity"]["recent"]
                if operation == "omit":
                    rows.clear()
                elif operation == "duplicate":
                    rows.append(rows[0])
                else:
                    bad["messages"][2]["_source_assistant_uuid"] = "another-source"
                BENCH["verify_activity"](bad, 1)

    def test_publications_and_merges_are_counted(self):
        with tempfile.TemporaryDirectory() as directory:
            report = BENCH["run_history"](1000, Path(directory), 1)
        self.assertEqual(report["merge_ms"]["samples"], 1)
        self.assertGreater(report["snapshot_bytes"]["p50"], 1 << 20)
        self.assertGreater(report["append_bytes"]["p50"], 0)
        self.assertLess(report["append_primary_bytes"]["p50"], report["snapshot_bytes"]["p50"] // 2)

    def test_different_workloads_and_regressed_bytes_are_rejected(self):
        report = {"complete": True, "script_sha256": "same", "mode": "quick", "receipt_chars": 4000,
                  "history_trials": 1, "history": {},
                  "checkpoints": {"40": {"retained_receipts": 40, "full_ms": {"samples": 1},
                                         "incremental_ms": {"samples": 39}, "writes_bytes": 2_000_000}}}
        BENCH["compare"](report, deepcopy(report))
        for key, value in (("complete", False), ("mode", "full"), ("script_sha256", "other")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                BENCH["compare"](report, {**report, key: value})
        bad = deepcopy(report)
        bad["checkpoints"]["40"]["writes_bytes"] = 4_000_000
        with self.assertRaisesRegex(ValueError, "writes regressed"):
            BENCH["compare"](report, bad)
