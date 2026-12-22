"""Reproducibility checks that require neither the vendor packages nor network access."""
from pathlib import Path
import tempfile
import unittest

from scripts.benchmark_incidents import JOBS, propose, read_table, summary, validate


class BenchmarkTests(unittest.TestCase):
    def test_round_robin_and_table_numbers_override_conflicting_labels(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "table"
            source.write_text("| Assessed Band | a | b | c | d | e | f | g |\n" + "".join(
                f"| **{level}** | {int(level == 'FIRE')} (OFF) | 0 | 0 | 0 | 0 | 0 | 0 |\n"
                for level in ("NORMAL", "WARNING", "FIRE", "CATASTROPHIC")))
            table = read_table(source)
        actuators = {f"rack{i}-{k}": dict(commanded=0) for i in (1, 2) for k in "abcdefg"}
        observed = {"rack2-bottom-smoke": 5}
        self.assertEqual(propose(table, 0, [1, 2], observed, actuators), [])
        self.assertEqual(propose(table, 1, [1, 2], observed, actuators), [("rack2-a", 1)])
        actuators["rack2-a"]["commanded"] = 1
        self.assertEqual(propose(table, 3, [1, 2], observed, actuators), [])

    def test_incomplete_or_duplicate_matrix_is_rejected(self):
        rows = [dict(scenario=s, seed=n) for s, n in JOBS]
        for bad in (rows[:-1], rows[1:] + [rows[-1]]):
            with self.assertRaises(ValueError):
                summary(bad)

    def test_runtime_failure_is_not_counted_as_a_policy_veto(self):
        for result in (dict(status="blocked", reason="INTEGRATION_REVIEW_ERROR"),
                       dict(status="delivery_unknown"), dict(status="applied", audit_warning="lost")):
            with self.assertRaises(RuntimeError):
                validate(result)
