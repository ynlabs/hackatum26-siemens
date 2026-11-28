"""Reproduce first-tick initialization/delay evidence with no live service."""

from pathlib import Path
import unittest

from scripts.diagnose_initial_fatalities import diagnose


VENDOR_CODE = Path(__file__).resolve().parents[2] / "HackaTUM11-Datacenter-VM-Package/datacenter/code"


class DiagnosticInputTests(unittest.TestCase):
    def test_missing_official_code_is_rejected_before_running(self):
        with self.assertRaises(ValueError):
            diagnose(Path("/nonexistent/offline-simulator"), scenario="occupied_fire")


@unittest.skipUnless((VENDOR_CODE / "controller/Controller.py").is_file(),
                     "Official Siemens simulator is not installed beside this checkout")
class FirstTickDiagnosticTests(unittest.TestCase):
    def test_first_tick_fatality_and_observation_gap_are_not_fixed_by_prequeued_cooling(self):
        baseline = diagnose(VENDOR_CODE, scenario="occupied_fire")
        probe = diagnose(VENDOR_CODE, scenario="occupied_fire", probe=True)
        self.assertTrue(baseline["controller_guardrails_enabled"])
        self.assertEqual(baseline["status"], "finished")
        self.assertEqual(baseline["fatalities"], 3)
        self.assertEqual(baseline["fatality_ticks"], probe["fatality_ticks"])
        self.assertEqual(set(baseline["fatality_ticks"].values()), {0})
        # Scenario propagation changes latent neighboring temperature before
        # its delayed public temperature reading catches up.
        neighbor = baseline["initial"]["1"]
        self.assertLess(neighbor["observed"]["rack1-top-temperature"], 60)
        self.assertGreater(neighbor["latent"]["rack1-top-temperature"], 110)
        for rack in probe["after_first_tick"].values():
            for name, state in rack["actuators"].items():
                if name.endswith(("-hvac", "-exhaust_fan", "-sprinkler", "-gas_pump")):
                    self.assertEqual(state["effective"], 0)
        self.assertTrue(any(row["name"].endswith("-sprinkler") and row["status"] == "applied"
                            for row in probe["commands"]))
        self.assertFalse(any(row["name"].endswith("-gas_pump") for row in probe["commands"]))


if __name__ == "__main__":
    unittest.main()
