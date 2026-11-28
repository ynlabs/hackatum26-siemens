import unittest
from unittest.mock import patch

from b_risk.occupancy_risk import OccupancyRiskEstimator


def snapshots(tick, racks=(1,), *, version=None):
    readings = {
        f"rack{rack}-{side}-{sensor}": value
        for rack in racks for side in ("top", "bottom")
        for sensor, value in (("proximity", 0.0), ("co2", 450.0))
    }
    quality = {name: {"status": "good", "sample_tick": tick, "age_seconds": 0.0} for name in readings}
    sensors = {"version": tick if version is None else version, "readings": readings, "quality": quality}
    actuators = {"details": {
        f"rack{rack}-{device}": {"commanded": 0 if device == "door_lock" else 1,
                                 "effective": effective, "faulted": False}
        for rack in racks for device, effective in (("door_lock", 0.0), ("alarm", 1.0), ("evac_light", 0.0))
    }}
    return sensors, actuators


class OccupancyRiskTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.enterContext(patch("b_risk.occupancy_risk.monotonic", side_effect=lambda: self.now))

    def publish(self, estimator, sensors, actuators, *, racks=(1,), actuator_received_at=None, fires=None):
        receipt = self.now if actuator_received_at is None else actuator_received_at
        return estimator.observe_many(sensors, actuators, rack_ids=racks, sensor_received_at=self.now,
                                      actuator_received_at=receipt, fire_observed_by_rack=fires)

    def test_decay_needs_independent_fresh_ticks_and_never_verifies_clearance(self):
        estimator = OccupancyRiskEstimator(minimum_zero_ticks=2, decay_ticks=2)
        risks = []
        for tick in range(1, 5):
            self.now += 1
            sensors, actuators = snapshots(tick)
            if tick > 2:
                actuators["details"]["rack1-alarm"]["faulted"] = True
                actuators["details"]["rack1-evac_light"]["effective"] = 1.0
            risks.append(self.publish(estimator, sensors, actuators)[1])

        self.assertEqual([risk["trusted_zero_ticks"] for risk in risks], [1, 2, 3, 4])
        self.assertEqual([risk["p_occ"] for risk in risks], [1.0, 1.0, 0.5, 0.0])
        self.assertTrue(all(risk["egress_confirmed"] for risk in risks))
        self.assertFalse(risks[-1]["occupancy_latch"])
        self.assertFalse(risks[-1]["clearance_verified"])
        self.assertTrue(risks[-1]["occupancy_cannot_be_excluded"])

        self.now += 3
        stale = estimator.current(1)
        self.assertEqual(stale["p_occ"], 1.0)
        self.assertTrue(stale["occupancy_latch"])
        self.assertIn("OCCUPANCY_OBSERVATION_STALE", stale["evidence"])

    def test_pending_relock_and_warning_switch_off_restart_the_evacuation_window(self):
        estimator = OccupancyRiskEstimator(minimum_zero_ticks=1, decay_ticks=1)
        for tick in (1, 2):
            self.now += 1
            self.publish(estimator, *snapshots(tick))
        self.assertEqual(estimator.current(1)["p_occ"], 0)
        sensors, actuators = snapshots(3)
        actuators["details"]["rack1-door_lock"]["commanded"] = 1
        self.now += 1
        self.assertEqual(self.publish(estimator, sensors, actuators)[1]["p_occ"], 1)
        sensors, actuators = snapshots(4)
        actuators["details"]["rack1-alarm"]["commanded"] = 0
        self.now += 1
        self.assertFalse(self.publish(estimator, sensors, actuators)[1]["egress_confirmed"])

    def test_duplicate_polls_do_not_add_ticks_or_extend_expiry(self):
        estimator = OccupancyRiskEstimator(minimum_zero_ticks=1, decay_ticks=1)
        sensors, actuators = snapshots(1)
        self.assertEqual(self.publish(estimator, sensors, actuators)[1]["trusted_zero_ticks"], 1)
        self.now += 1
        self.assertEqual(self.publish(estimator, sensors, actuators)[1]["trusted_zero_ticks"], 1)
        self.now += 1
        expired = self.publish(estimator, sensors, actuators)[1]
        self.assertEqual(expired["trusted_zero_ticks"], 0)
        self.assertIn("PROXIMITY_EVIDENCE_INCOMPLETE", expired["evidence"])

    def test_asynchronous_sensor_ticks_count_only_when_both_have_advanced(self):
        estimator = OccupancyRiskEstimator(minimum_zero_ticks=1, decay_ticks=1)
        self.publish(estimator, *snapshots(1))
        self.now += 0.5
        sensors, actuators = snapshots(2)
        sensors["quality"]["rack1-bottom-proximity"]["sample_tick"] = 1
        partial = self.publish(estimator, sensors, actuators)[1]
        self.assertEqual(partial["trusted_zero_ticks"], 1)
        self.now += 0.5
        paired = self.publish(estimator, *snapshots(2))[1]
        self.assertEqual(paired["trusted_zero_ticks"], 2)
        self.assertEqual(paired["p_occ"], 0.0)

    def test_version_regression_and_missing_sample_rearm_streak(self):
        estimator = OccupancyRiskEstimator(minimum_zero_ticks=1, decay_ticks=1)
        self.publish(estimator, *snapshots(1, version=13))
        self.now += 1
        self.assertEqual(self.publish(estimator, *snapshots(2, version=14))[1]["p_occ"], 0.0)
        self.now += 1
        reset = self.publish(estimator, *snapshots(1, version=0))[1]
        self.assertEqual(reset["p_occ"], 1.0)
        self.assertIn("OBSERVATION_CLOCK_REGRESSED", reset["evidence"])
        self.now += 1
        sensors, actuators = snapshots(2)
        del sensors["readings"]["rack1-bottom-co2"]
        missing = self.publish(estimator, sensors, actuators)[1]
        self.assertIn("CO2_EVIDENCE_INCOMPLETE", missing["evidence"])

    def test_skipped_ticks_restart_the_streak_and_rack_minimum_can_extend_it(self):
        estimator = OccupancyRiskEstimator(minimum_zero_ticks=1, decay_ticks=1, egress_ticks_by_rack={1: 3})
        for tick in (1, 2, 4, 5, 6):
            self.now += 1
            risk = self.publish(estimator, *snapshots(tick))[1]
            self.assertEqual(risk["p_occ"], 1.0)
        self.assertEqual(risk["trusted_zero_ticks"], 3)
        self.assertEqual(risk["required_zero_ticks"], 3)
        self.now += 1
        self.assertEqual(self.publish(estimator, *snapshots(7))[1]["p_occ"], 0.0)

    def test_commanded_values_and_out_of_order_feedback_do_not_prove_egress(self):
        estimator = OccupancyRiskEstimator(minimum_zero_ticks=1, decay_ticks=1)
        self.publish(estimator, *snapshots(1))
        self.now += 1
        sensors, actuators = snapshots(2)
        actuators["details"]["rack1-alarm"]["effective"] = 0.5
        pending = self.publish(estimator, sensors, actuators)[1]
        self.assertFalse(pending["egress_confirmed"])
        self.assertEqual(pending["p_occ"], 1.0)
        self.now += 0.25
        previous = self.publish(estimator, *snapshots(3), actuator_received_at=self.now - 0.75)[1]
        self.assertFalse(previous["egress_confirmed"])
        self.assertEqual(previous["trusted_zero_ticks"], 0)

    def test_configured_neighbors_consume_both_positive_signals_after_batching(self):
        racks = (1, 2, 3, 4)
        topology = {1: (2,), 2: (3,), 4: (2,)}
        first = OccupancyRiskEstimator(minimum_zero_ticks=1, decay_ticks=1, neighbors=topology)
        second = OccupancyRiskEstimator(minimum_zero_ticks=1, decay_ticks=1, neighbors=topology)
        for estimator in (first, second):
            self.publish(estimator, *snapshots(1, racks), racks=racks)
        self.now += 1
        sensors, actuators = snapshots(2, racks)
        sensors["readings"]["rack1-top-proximity"] = 0.5
        sensors["readings"]["rack4-top-co2"] = 490.0
        forward = self.publish(first, sensors, actuators, racks=racks)
        reverse = self.publish(second, sensors, actuators, racks=reversed(racks))
        self.assertEqual(forward, reverse)
        self.assertEqual(forward[1]["status"], "presence_indicated")
        self.assertIn("UNATTRIBUTED_CO2_RISE", forward[4]["evidence"])
        self.assertEqual(forward[2]["p_occ"], 1.0)
        self.assertEqual(forward[2]["neighbor_proximity_sources"], [1])
        self.assertEqual(forward[2]["neighbor_co2_sources"], [4])
        self.assertEqual(forward[3]["p_occ"], 0.0)

    def test_fire_context_does_not_attribute_co2_to_people(self):
        estimator = OccupancyRiskEstimator(neighbors={1: (2,)})
        racks = (1, 2)
        self.publish(estimator, *snapshots(1, racks), racks=racks)
        self.now += 1
        sensors, actuators = snapshots(2, racks)
        sensors["readings"]["rack1-top-co2"] = 600.0
        risks = self.publish(estimator, sensors, actuators, racks=racks, fires={1: True})
        self.assertIn("FIRE_OBSERVED", risks[1]["evidence"])
        self.assertNotIn("UNATTRIBUTED_CO2_RISE", risks[1]["evidence"])
        self.assertEqual(risks[2]["neighbor_co2_sources"], [])

    def test_fire_allows_continuous_egress_but_a_lost_proximity_sample_relatches(self):
        estimator = OccupancyRiskEstimator()
        for tick in range(1, 16):
            self.now += 1
            sensors, feedback = snapshots(tick)
            for name in ("alarm", "evac_light"):
                feedback["details"]["rack1-" + name].update(commanded=1, effective=0.7)
            sensors["readings"]["rack1-top-co2"] += 30 * tick
            if tick == 15:
                sensors["quality"]["rack1-top-proximity"]["status"] = "missing"
            risk = self.publish(estimator, sensors, feedback, fires={1: True})[1]
            if tick == 14:
                self.assertEqual(risk["p_occ"], 0)
                self.assertIn("FIRE_OBSERVED", risk["evidence"])
        self.assertTrue(risk["occupancy_latch"])


if __name__ == "__main__":
    unittest.main()
