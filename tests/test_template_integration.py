import json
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
            readings = {f"rack5-{side}-{kind}": value for side in ("top", "bottom")
                        for kind, value in {"proximity": 0, "temperature": 25.0, "smoke": 0,
                                            "oxygen": 20.9, "gas_agent": 0, "co2": 450}.items()}
            readings["rack5-top-proximity"] = 0.7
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
        for module in ("template_integration", "interlock", "risk_estimator", "occupancy_risk", "b_assessment"):
            self.enterContext(patch(f"{module}.monotonic", return_value=100.0))
        self.assessment = BAssessment()
        self.enterContext(patch("template_integration._assessment", self.assessment))

    def test_sampling_passes_quality_and_actual_feedback_into_b(self):
        plant = PlantFixture()

        sample_plant(plant)
        state = self.assessment.current(5)

        self.assertEqual(plant.paths, ["sensors/readings", "actuators"])
        self.assertEqual(state["occupancy"], "presence_indicated")
        self.assertEqual(state["egress_status"], "unconfirmed")
        self.assertIn("EGRESS_WARNING_PENDING", state["reason_codes"])
        self.assertTrue(state["occupancy_risk"]["egress_confirmed"])
        self.assertEqual(state["projection"]["horizon_ticks"], 5)
        self.assertEqual(self.assessment.current(4)["occupancy_risk"]["neighbor_proximity_sources"], [5])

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

    def test_missing_sensor_response_blocks_and_logs_a_decision_without_plant_access(self):
        class MissingSensors(PlantFixture):
            def get(self, path):
                if path == "sensors/readings":
                    raise OSError("sensor endpoint unavailable")
                return super().get(path)

        sample_plant(PlantFixture())
        sample_plant(MissingSensors())
        with self.assertLogs("aegis.decisions", level="INFO") as captured:
            allowed, reason = example_command_decision("rack5-alarm", 1, None)
        self.assertFalse(allowed)
        self.assertIn("SENSOR_BLINDNESS_EXCEEDS_LIMIT", reason)
        event = json.loads(captured.records[0].getMessage())
        self.assertEqual(event["supporting_values"]["fresh_sensor_count"], 0)
        self.assertEqual(event["trust_level"], "TRUST_UNTRUSTED")
        self.assertTrue(event["occupancy"]["occupancy_latch"])

    def test_old_sensor_ticks_cannot_become_fresh_on_a_new_decision(self):
        sample_plant(PlantFixture())
        card = self.assessment.review_command("rack5-alarm", 1, source_tick=11, world_tick=11)
        values = card["supporting_values"]
        self.assertEqual(values["proposal_lag_ticks"], 0)
        self.assertEqual(values["channels"]["rack5-top-oxygen"]["sample_lag_ticks"], 4)
        self.assertEqual(values["blind_sensor_count"], 8)
        self.assertTrue(card["block"])

    def test_late_publication_or_future_physical_tick_blocks_without_leaking_later_values(self):
        sample_plant(PlantFixture())
        for timing in ({"decision_at": 99.9}, {"world_tick": 6}):
            card = self.assessment.review_command("rack5-alarm", 1, **timing)
            self.assertTrue(card["block"])
            self.assertIn("NO_CAUSAL_SNAPSHOT", card["tags"])
            self.assertEqual(card["observation"], {})

    def test_gas_sensor_loss_and_pump_feedback_are_audited_even_if_other_eight_are_good(self):
        plant = PlantFixture()
        sensors, actuators = plant.get("sensors/readings"), plant.get("actuators")
        actuators["details"]["rack5-gas_pump"] = {"commanded": 1, "effective": 0.4, "faulted": False}
        sensors["quality"]["rack5-bottom-gas_agent"]["status"] = "missing"
        self.assessment.observe(5, sensors, actuators, sensor_received_at=100, actuator_received_at=100)
        card = self.assessment.review_command("rack5-alarm", 1, source_tick=7, world_tick=7)
        self.assertEqual(card["trust_level"], "TRUST_DEGRADED")
        self.assertEqual(card["supporting_values"]["fresh_sensor_count"], 8)
        self.assertIn("GAS_RELEASE_WITH_UNVERIFIED_ATMOSPHERE", card["tags"])
        self.assertIsNone(card["observation"]["sensor_evidence"]["channels"]["rack5-bottom-gas_agent"]["measured_value"])
        self.assertTrue(card["occupancy_latched"])
        self.assertTrue(self.assessment.review_command("rack5-gas_pump", 1)["block"])

    def test_recent_neighbor_evidence_explains_a_current_blind_spot_and_expires(self):
        now = [100.0]
        assessment = BAssessment(clock=lambda: now[0])
        with (patch("interlock.monotonic", side_effect=lambda: now[0]),
              patch("risk_estimator.monotonic", side_effect=lambda: now[0]),
              patch("occupancy_risk.monotonic", side_effect=lambda: now[0])):
            plant = PlantFixture()
            assessment.observe(5, plant.get("sensors/readings"), plant.get("actuators"),
                               sensor_received_at=100, actuator_received_at=100)
            now[0] += 10
            neighbor = assessment.observe(4, {}, {}, sensor_received_at=now[0], actuator_received_at=None)
            self.assertIn("PRIOR_OCCUPANCY_EVIDENCE_DURING_BLIND_SPOT", neighbor["reason_codes"])
            entry, = neighbor["occupancy_risk"]["recent_indications"]
            self.assertEqual((entry["sensor"], entry["sample_tick"], entry["age_seconds"]), ("rack5-top-proximity", 7, 10))
            now[0] += 6
            self.assertEqual(assessment.current(4)["occupancy_risk"]["recent_indications"], [])
            self.assertTrue(assessment.current(4)["occupancy_latched"])

    def test_after_discharge_b_requires_fresh_clean_agent_and_normal_oxygen(self):
        plant = PlantFixture()
        sensors, feedback = plant.get("sensors/readings"), plant.get("actuators")
        feedback["details"]["rack5-gas_pump"] = {"commanded": 0, "effective": 0, "faulted": False}
        for tick, (gas, oxygen, good, clear) in enumerate(
                [(1, 20.9, True, False), (0, 18, True, False), (0, 21, False, False), (0, 21, True, True)], 1):
            for row in sensors["quality"].values():
                row["sample_tick"] = tick
            sensors["readings"]["rack5-bottom-gas_agent"] = gas
            sensors["readings"]["rack5-top-oxygen"] = oxygen
            sensors["quality"]["rack5-top-oxygen"]["status"] = "good" if good else "missing"
            state = self.assessment.observe(5, sensors, feedback, sensor_received_at=100, actuator_received_at=100)
            self.assertEqual(state["atmosphere_recovered"], clear)
            self.assertEqual("EVACUATION_WINDOW_INTERRUPTED_BY_DISCHARGE" in state["occupancy_risk"]["evidence"],
                             not clear)

    def test_critical_oxygen_loss_interrupts_an_otherwise_complete_evacuation(self):
        assessment = BAssessment(minimum_zero_ticks=1, decay_ticks=1)
        plant = PlantFixture()
        sensors, actuators = plant.get("sensors/readings"), plant.get("actuators")
        sensors["readings"]["rack5-top-proximity"] = 0
        for tick in range(1, 4):
            for quality in sensors["quality"].values():
                quality["sample_tick"] = tick
            sensors["version"] = tick
            if tick == 3:
                sensors["quality"]["rack5-top-oxygen"]["status"] = "missing"
            state = assessment.observe(5, sensors, actuators, sensor_received_at=100, actuator_received_at=100)
            if tick == 2:
                self.assertEqual(state["p_occ"], 0.0)
        self.assertEqual(state["p_occ"], 1)
        self.assertEqual(state["occupancy_risk"]["trusted_zero_ticks"], 0)
        self.assertIn("CRITICAL_SENSOR_EVIDENCE_INCOMPLETE", state["reason_codes"])

    def test_projected_hazard_precedes_measured_alert(self):
        plant = PlantFixture()
        sensors, actuators = plant.get("sensors/readings"), plant.get("actuators")
        for tick, temp in [(7, 47), (8, 50)]:
            sensors["readings"]["rack5-top-temperature"] = temp
            for quality in sensors["quality"].values():
                quality["sample_tick"] = tick
            self.assessment.observe(5, sensors, actuators, sensor_received_at=100, actuator_received_at=100)
        state = self.assessment.current(5)
        self.assertFalse(state["hazard_active"])
        self.assertTrue(state["hazard_projected"])
        self.assertEqual(state["projection"]["signals"]["rack5-top-temperature"]["projected"], 65)
        self.assertIn("HVAC_RECIRCULATION_DURING_HAZARD",
                      self.assessment.review_command("rack5-hvac", 1)["tags"])

    def test_episode_reset_clears_reversals_and_old_sensor_evidence(self):
        self.assessment.begin_run("before")
        sample_plant(PlantFixture())
        for value in (1, 0, 1):
            card = self.assessment.review_command("rack5-alarm", value)
        self.assertIn("ACTUATOR_OSCILLATION", card["tags"])
        self.assessment.begin_run("after")
        card = self.assessment.review_command("rack5-alarm", 1)
        self.assertNotIn("ACTUATOR_OSCILLATION", card["tags"])
        self.assertEqual(card["supporting_values"]["fresh_sensor_count"], 0)
        self.assertEqual(card["run_id"], "after")

    def test_busy_or_broken_cache_fails_closed_with_template_response(self):
        for error, code in [(TimeoutError(), "B_CACHE_BUSY"), (ValueError(), "B_EVALUATION_FAILED")]:
            with patch.object(self.assessment, "review_command", side_effect=error):
                self.assertEqual(example_command_decision("rack5-alarm", 1, None), (False, code))

    def test_warning_is_withheld_if_local_evaluation_finishes_over_budget(self):
        sample_plant(PlantFixture())
        with patch("template_integration.perf_counter_ns", side_effect=(0, 25_000_000)):
            self.assertEqual(example_command_decision("rack5-alarm", 1, None),
                             (False, "B_DECISION_DEADLINE_EXCEEDED"))

    def test_late_audit_and_failed_audit_withhold_permit(self):
        sample_plant(PlantFixture())
        with (self.assertLogs("aegis.decisions", level="INFO") as logged,
              patch("template_integration.perf_counter_ns", side_effect=(0, 300_000, 5_000_000))):
            self.assertEqual(example_command_decision("rack5-alarm", 1, None), (False, "B_HOOK_DEADLINE_EXCEEDED"))
        candidate, final = [json.loads(record.getMessage()) for record in logged.records]
        self.assertEqual(candidate["decision_id"], final["decision_id"])
        self.assertFalse(final["allowed"])
        with (patch("template_integration.LOG.isEnabledFor", return_value=True),
              patch("template_integration.LOG.info", side_effect=RuntimeError("audit unavailable"))):
            self.assertEqual(example_command_decision("rack5-alarm", 1, None), (False, "B_AUDIT_UNAVAILABLE"))
