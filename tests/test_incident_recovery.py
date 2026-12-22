"""End-to-end simulation of incident state, evidence expiry and actuator ownership."""
import unittest

from scripts.delivery_lab import Lab
from scripts.verify_safety import Mutant, kernel_check, release_check, sequence_check, ventilation_check


class IncidentTests(unittest.TestCase):
    def setUp(self):
        self.lab = self.enterContext(Lab().open())
        self.runtime = self.lab.runtime
        self.plant = self.lab.plant

    def device(self, device, rack=5):
        return self.plant.actuators["details"][f"rack{rack}-{device}"]

    def measured(self, kind, value, rack=5):
        for side in ("top", "bottom"):
            self.plant.sensors["readings"][f"rack{rack}-{side}-{kind}"] = value

    def incident(self):
        return self.runtime.risks[5]["incident"]

    def start(self):
        self.plant.heat_rack()
        self.lab.advance(1)
        self.runtime.respond_once()
        self.assertEqual(self.incident()["phase"], "emergency")
        for name, row in self.plant.actuators["details"].items():
            if name.endswith(("-alarm", "-evac_light")):
                row["effective"] = row["commanded"]
        self.measured("temperature", 25)
        self.measured("smoke", 0)

    def advance(self, ticks):
        for _ in range(ticks):
            self.lab.advance(1)

    def test_only_automatic_can_release_and_feedback_completes_the_transition(self):
        self.start()
        self.advance(14)
        self.assertEqual(self.incident()["phase"], "recovery_pending")
        self.assertEqual(self.incident()["release"], [])
        self.lab.advance(1)
        self.assertEqual(self.incident()["phase"], "recovery_review")
        self.assertEqual(self.runtime.command("rack5-alarm", 0)["status"], "blocked")
        self.assertEqual(self.device("alarm")["commanded"], 1)
        self.runtime.respond_once()
        self.assertEqual(self.incident()["phase"], "restoring")
        self.assertEqual(self.incident()["waiting_feedback"], ["alarm", "evac_light"])
        self.assertEqual(self.device("alarm")["commanded"], 0)
        self.assertEqual(self.device("alarm")["effective"], 1)
        self.device("alarm")["effective"] = 0
        self.lab.advance(1)
        self.assertEqual(self.incident()["phase"], "restoring")
        self.device("evac_light")["effective"] = 0
        self.lab.advance(1)
        self.assertEqual(self.incident()["phase"], "normal")

    def test_external_signal_never_becomes_owned(self):
        self.device("alarm").update(commanded=1, effective=1)
        self.start()
        self.advance(15)
        self.assertEqual(self.incident()["release"], ["evac_light"])
        self.runtime.respond_once()
        self.assertEqual(self.device("alarm")["commanded"], 1)
        self.assertEqual(self.device("evac_light")["commanded"], 0)

    def test_new_episode_discards_previous_ownership(self):
        self.start()
        self.assertIn("alarm", self.incident()["owned"])
        self.plant.episode = "independent-run"
        self.lab.advance(1)
        self.assertEqual(self.incident()["owned"], [])
        self.assertEqual(self.incident()["phase"], "normal")
        self.assertEqual(self.runtime.command("rack5-alarm", 0, source="automatic")["status"], "blocked")

    def test_repeat_skip_and_fault_do_not_accumulate_stability(self):
        self.start()
        self.advance(3)
        self.lab.advance(0)
        self.assertEqual(self.incident()["clean_ticks"], 3)
        self.lab.advance(2)
        self.assertEqual(self.incident()["clean_ticks"], 1)
        self.measured("co2", 1500)
        self.lab.advance(1)
        self.assertEqual(self.incident()["clean_ticks"], 0)
        self.measured("co2", 430)
        self.lab.advance(0)
        self.assertEqual(self.incident()["clean_ticks"], 0)

    def test_remote_evidence_loss_blocks_release_and_relapse_cancels_it(self):
        self.start()
        self.advance(14)
        self.measured("proximity", 1, rack=10)
        self.lab.advance(1)
        self.assertEqual(self.incident()["release"], [])
        self.measured("proximity", 0, rack=10)
        self.advance(2)
        self.assertIn("alarm", self.incident()["release"])
        self.plant.heat_rack(3)
        self.lab.advance(1)
        self.assertEqual(self.incident()["phase"], "emergency")
        self.assertEqual(self.incident()["clean_ticks"], 0)
        self.assertEqual(self.runtime.command("rack5-alarm", 0, source="automatic")["status"], "blocked")

    def test_expired_review_hidden_and_unusable(self):
        self.start()
        self.advance(15)
        self.assertIn("alarm", self.incident()["release"])
        self.lab.now += self.runtime.settings.max_age
        rack = next(r for r in self.runtime.response_snapshot()["racks"] if r["rack_id"] == 5)
        self.assertEqual(rack["incident"]["release"], [])
        self.assertEqual(self.runtime.command("rack5-alarm", 0, source="automatic")["status"], "blocked")

    def test_discharge_stop_and_alarm_without_fire(self):
        self.measured("gas_agent", .3)
        self.lab.advance(1)
        self.assertEqual(self.incident()["phase"], "normal")
        self.measured("gas_agent", 14)
        self.lab.advance(1)
        self.assertEqual(self.incident()["phase"], "emergency")
        self.device("gas_pump").update(commanded=1, effective=1)
        self.lab.advance(1)
        self.runtime.respond_once()
        self.assertEqual(self.device("gas_pump")["commanded"], 0)
        self.assertEqual(self.device("alarm")["commanded"], 1)
        self.assertEqual(self.device("exhaust_fan")["commanded"], 0)
        self.assertEqual(self.device("power_breaker")["commanded"], 0)

    def set_plume(self, temp):
        self.measured("temperature", 110, rack=4)
        self.measured("smoke", 25, rack=4)
        self.plant.sensors["readings"]["rack5-top-temperature"] = temp
        self.measured("smoke", 6)
        for device in ("alarm", "evac_light"):
            self.device(device).update(commanded=1, effective=1)
        self.lab.advance(1)

    def test_neighbor_smoke_holds_new_mitigation_until_local_escalation(self):
        self.set_plume(50)
        self.assertTrue(self.runtime.risks[5]["asset_plan"]["defer_water"])
        self.assertEqual(self.runtime.command("rack5-power_breaker", 1)["status"], "applied")
        self.device("power_breaker").update(commanded=1, effective=1)
        self.lab.advance(1)
        self.assertEqual(self.runtime.command("rack5-sprinkler", 1)["status"], "blocked")
        self.set_plume(60)
        self.assertFalse(self.runtime.risks[5]["asset_plan"]["defer_water"])
        self.assertEqual(self.runtime.command("rack5-sprinkler", 1)["status"], "applied")

    def test_plume_cannot_indefinitely_defer_new_suppression(self):
        self.device("power_breaker").update(commanded=1, effective=1)
        self.set_plume(50)
        self.assertTrue(self.runtime.risks[5]["asset_plan"]["defer_water"])
        self.advance(3)
        self.assertFalse(self.runtime.risks[5]["asset_plan"]["defer_water"])
        self.assertEqual(self.runtime.command("rack5-sprinkler", 1)["status"], "applied")

    def test_plume_cannot_stop_existing_isolated_suppression(self):
        self.device("power_breaker").update(commanded=1, effective=1)
        self.device("sprinkler").update(commanded=1, effective=1)
        self.set_plume(50)
        self.assertEqual(self.runtime.command("rack5-sprinkler", 0)["status"], "blocked")
        self.device("power_breaker")["effective"] = .94
        self.lab.advance(1)
        self.assertEqual(self.runtime.command("rack5-sprinkler", 0)["status"], "applied")

    def test_fan_needs_separate_frames_and_stops_on_neighbor_discharge(self):
        self.set_plume(30)
        self.lab.advance(0)
        self.assertIsNone(self.runtime.risks[5]["asset_plan"]["exhaust"])
        self.advance(2)
        self.assertEqual(self.runtime.risks[5]["asset_plan"]["exhaust"], 1)
        self.assertEqual(self.runtime.command("rack5-exhaust_fan", 1)["status"], "blocked")
        self.assertEqual(self.runtime.command("rack5-exhaust_fan", 1, source="automatic")["status"], "applied")
        self.device("exhaust_fan")["effective"] = 1
        self.measured("gas_agent", 2, rack=4)
        self.lab.advance(1)
        self.assertEqual(self.runtime.risks[5]["asset_plan"]["exhaust"], 0)
        self.assertEqual(self.runtime.command("rack5-exhaust_fan", 0, source="automatic")["status"], "applied")
        self.device("exhaust_fan")["effective"] = 0
        self.measured("gas_agent", 0, rack=4)
        self.advance(4)
        self.assertIsNone(self.runtime.risks[5]["asset_plan"]["exhaust"])


class PropertyTests(unittest.TestCase):
    def test_permit_and_temporal_matrix(self):
        for report in (release_check(), sequence_check(), ventilation_check()):
            self.assertEqual(report["violations"], [])

    def test_matrix_checks_both_vetoes_and_positive_controls(self):
        self.assertEqual(kernel_check()["violations"], [])
        for fault in ("deny_all", "door_lock", "gas_pump", "sprinkler"):
            self.assertTrue(kernel_check(Mutant(fault), first_only=True)["violations"])
