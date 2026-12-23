"""Regression tests for the experiment, including its non-LLM scope."""
import json
from statistics import mean
import unittest

from scripts.replay_proposals import ARMS, CASES, FIXTURE, ROOT, VENDOR, compare
from scripts.score_integrated_fire import run_case


class ReplayTests(unittest.TestCase):
    def test_out_of_window_proposals_never_disappear_silently(self):
        for tick in (-1, 2, True, 1.5):
            with self.subTest(tick=tick), self.assertRaisesRegex(ValueError, "proposal tick"):
                run_case(VENDOR, ticks=2, replay=[[tick, "rack5-alarm", 1]])

    def test_results_match_all_inputs_and_preserve_every_arm(self):
        data = json.loads(FIXTURE.read_text())
        report = json.loads((ROOT / "docs/results/PROPOSAL_REPLAY.json").read_text())
        self.assertEqual((data["seed"], data["ticks"]), (report["seed"], report["ticks"]))
        self.assertEqual(list(data["proposals"]), list(CASES))
        self.assertEqual([r["scenario"] for r in report["rows"]], list(CASES))
        self.assertEqual(report["total_proposals"], sum(map(len, data["proposals"].values())))
        for row in report["rows"]:
            proposals = data["proposals"][row["scenario"]]
            self.assertEqual(len(proposals), row["proposals"])
            self.assertTrue(all(0 <= t < data["ticks"] for t, _, _ in proposals))
            self.assertEqual(row["idle"]["controller_write_count"], 0)
            self.assertEqual(row["direct"]["controller_write_count"], len(proposals))
            for arm in ARMS:
                self.assertEqual(sum(row[arm]["proposal_outcomes"].values()),
                                 0 if arm == "idle" else len(proposals))
        for arm in ARMS:
            for metric, score in report["mean_scores"][arm].items():
                self.assertEqual(round(mean(r[arm][metric] for r in report["rows"]), 3), score)

    @unittest.skipUnless((VENDOR / "controller/Controller.py").is_file(), "Local Siemens simulator required")
    def test_identical_repeated_proposal_reaches_each_non_idle_arm_twice(self):
        data = dict(seed=43, ticks=3, proposals={"normal": [[1, "rack3-alarm", 1]] * 2})
        row, = compare(data, ["normal"], VENDOR)["rows"]
        self.assertEqual(row["idle"]["controller_write_count"], 0)
        self.assertEqual(row["direct"]["controller_write_count"], 2)
        for arm in ("review", "review_auto"):
            self.assertEqual(row[arm]["proposal_outcomes"], {"applied": 1, "already_commanded": 1})
            self.assertEqual(row[arm]["controller_write_count"], 1)
