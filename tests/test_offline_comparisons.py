"""Checks on the experiment itself, including a positive control for denied writes."""
from copy import deepcopy
import json
from pathlib import Path
import unittest

from scripts.check_evidence import trial
from scripts.compare_offline import measured, summarize


class ComparisonTests(unittest.TestCase):
    def test_fresh_zero_and_unknown_zero_are_different_at_the_transport(self):
        result, writes = trial("zero", "boundary", "confirmed")
        self.assertEqual(result["status"], "applied")
        self.assertEqual(writes, [("/actuator/rack5-sprinkler/command", 1)])
        for top, bottom, breaker in (("missing_zero", "boundary", "confirmed"),
                                     ("zero", "absent", "confirmed"),
                                     ("zero", "zero", "absent")):
            with self.subTest(top=top, bottom=bottom, breaker=breaker):
                result, writes = trial(top, bottom, breaker)
                self.assertEqual(result["status"], "blocked")
                self.assertNotIn(("/actuator/rack5-sprinkler/command", 1), writes)
                self.assertIn(("/actuator/rack5-alarm/command", 1), writes)

    def test_report_is_complete_and_includes_regressions(self):
        path = Path(__file__).resolve().parents[1] / "docs/results/OFFLINE_PAIRS.json"
        report = json.loads(path.read_text())
        rows = report["pairs"]
        cfg = report["conditions"]
        self.assertEqual({(r["scenario"], r["seed"]) for r in rows},
                         {(s, seed) for s in cfg["scenarios"] for seed in cfg["seeds"]})
        self.assertEqual(report["summary"], summarize(rows))
        self.assertTrue(all(row["idle"]["controller_write_count"] == 0 for row in rows))
        self.assertEqual(report["summary"]["asset_score"]["lower"], 2)

    def test_bad_or_missing_data_cannot_improve_averages(self):
        row = dict(status="finished", baseline=True, seed=2, sampling_failures=[],
                   controller_write_count=0, fatality_ticks={}, fatalities=0, asset_score=42.,
                   combined_score=45., safety_score=46., near_miss_dose=0., total_hardware_loss=0.)
        metrics = measured(row, True, {"seed": 2})
        for bad in (dict(sampling_failures=[{"tick": 1}]), dict(seed=3), dict(asset_score=None),
                    dict(safety_score=float("nan")), dict(controller_write_count=1), dict(status="running")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                measured({**row, **bad}, True, {"seed": 2})
        pair = dict(scenario="normal", seed=2, idle=metrics, automatic=metrics)
        with self.assertRaises(ValueError):
            summarize([pair, deepcopy(pair)])
        with self.assertRaises(ValueError):
            summarize([])
