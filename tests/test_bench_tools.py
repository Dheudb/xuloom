"""Deterministic tool benchmark invariants, without machine-dependent timing thresholds."""
import unittest
from copy import deepcopy

from scripts.bench_tools import compare, distribution


class BenchToolTests(unittest.TestCase):
    def report(self):
        return {
            "complete": True, "mode": "full", "section": "all", "script_sha256": "fixture",
            "calls": {"100": {"n": 100, "atomic_bytes": 200_000, "total_ms": 19}},
            "outputs": {"102400": {"archives": 7, "archive_bytes": 716800, "archives_on_loop": 0, "latency": {"n": 7}}},
            "agents": {"1": {"trials": [{"pending_tasks": 0, "reachable_while_parent_open": 0}]}},
            "profile": {"1": {"calls": 25}},
        }

    def test_nearest_rank_is_defined_for_short_samples(self):
        self.assertEqual(distribution([]), {"n": 0})
        self.assertEqual(distribution([5, 2, 9, 4])["p50_ms"], 4)
        self.assertEqual(distribution([5, 2, 9, 4])["p99_ms"], 9)

    def test_lag_is_reported_but_never_gated_on_wall_time(self):
        before = self.report()
        current = deepcopy(before)
        current["calls"]["100"]["total_ms"] *= 200
        before["outputs"]["102400"]["archives_on_loop"] = 7
        compare(before, current)

    def test_regression_requires_comparable_samples_and_clean_lifecycle(self):
        for path, change in (
            (("mode",), "quick"), (("complete",), False), (("script_sha256",), "stale"),
            (("calls", "100", "n"), 10), (("calls", "100", "atomic_bytes"), 500_000),
            (("outputs", "102400", "archives_on_loop"), 1), (("outputs", "102400", "archive_bytes"), 0),
            (("agents", "1", "trials", 0, "pending_tasks"), 1), (("agents", "1", "trials", 0, "reachable_while_parent_open"), 1),
            (("profile", "1", "calls"), 26),
        ):
            with self.subTest(path=path):
                current = self.report()
                row = current
                for key in path[:-1]:
                    row = row[key]
                row[path[-1]] = change
                with self.assertRaises(ValueError):
                    compare(self.report(), current)
