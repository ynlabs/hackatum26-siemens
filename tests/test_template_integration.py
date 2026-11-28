import unittest
from unittest.mock import patch

from b_assessment import BAssessment
from template_integration import example_command_decision, sample_plant


class PlantFixture:
    def __init__(self):
        self.paths = []

    def get(self, path):
        self.paths.append(path)
        if path == "sensors/readings":
            readings = {"rack5-top-proximity": 0.7, "rack5-top-temperature": 25.0}
            quality = {name: {"status": "good", "sample_tick": 7, "age_seconds": 0}
                       for name in readings}
            return {"version": 7, "readings": readings, "quality": quality}
        if path == "actuators":
            return {"details": {
                "rack5-door_lock": {"commanded": 0, "effective": 0, "faulted": False},
                "rack5-alarm": {"commanded": 1, "effective": 1, "faulted": False},
                "rack5-evac_light": {"commanded": 1, "effective": 0.6, "faulted": False},
            }}
        raise AssertionError(f"Unexpected Plant request: {path}")


class TemplateIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.assessment = BAssessment()
        self.enterContext(patch("template_integration._assessment", self.assessment))
        for module in ("template_integration", "interlock", "risk_estimator"):
            self.enterContext(patch(f"{module}.monotonic", return_value=100.0))

    def test_sampling_passes_quality_and_actual_feedback_into_b(self):
        plant = PlantFixture()

        sample_plant(plant)
        state = self.assessment.current(5)

        self.assertEqual(plant.paths, ["sensors/readings", "actuators"])
        self.assertEqual(state["occupancy"], "presence_indicated")
        self.assertEqual(state["egress_status"], "unconfirmed")
        self.assertIn("EGRESS_WARNING_PENDING", state["reason_codes"])

    def test_hook_uses_the_template_pair_and_never_fetches_during_a_decision(self):
        plant = PlantFixture()
        sample_plant(plant)
        plant.paths.clear()

        allowed, allow_reason = example_command_decision("rack5-evac_light", 1.0, plant)
        blocked, block_reason = example_command_decision("rack5-alarm", 0.0, plant)
        invalid, _ = example_command_decision("rack5-alarm", True, plant)

        self.assertIs(allowed, True)
        self.assertIs(blocked, False)
        self.assertIs(invalid, False)
        self.assertTrue(allow_reason)
        self.assertTrue(block_reason)
        self.assertEqual(plant.paths, [])
