"""Regressions for Assessment 0c9ce02 through B's public observation API."""

import unittest
from unittest.mock import patch

from b_risk import BAssessment
from b_risk.proposal_policy import command_allowed


class BFireUpdateTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.tick = 0
        for module in ("interlock", "occupancy_risk", "risk_estimator"):
            self.enterContext(patch(f"b_risk.{module}.monotonic", side_effect=lambda: self.now))
        self.b = BAssessment(clock=lambda: self.now, minimum_zero_ticks=1, decay_ticks=1,
                             neighbors={})
        self.b.begin_run("test-run")

    def publish(self, *, heat=50, smoke=3, load=.25, breaker=.95,
                warning=.7, gas=0, oxygen=20.9, pump=0, missing=None):
        self.now += 1
        self.tick += 1
        readings = {f"rack1-{side}-{kind}": value for side in ("top", "bottom")
                    for kind, value in {"temperature": heat, "smoke": smoke, "power": load,
                                        "oxygen": oxygen, "gas_agent": gas, "proximity": 0,
                                        "co2": 450}.items()}
        quality = {name: {"status": "good", "sample_tick": self.tick, "age_seconds": 0}
                   for name in readings}
        if missing:
            for name in (missing,) if isinstance(missing, str) else missing:
                quality[name]["status"] = "missing"
        feedback = {f"rack1-{device}": {"commanded": value, "effective": value, "faulted": False}
                    for device, value in {"alarm": 1, "evac_light": 1, "door_lock": 0,
                                          "gas_pump": pump, "power_breaker": 1,
                                          "sprinkler": 0, "hvac": 0}.items()}
        for device in ("alarm", "evac_light"):
            feedback[f"rack1-{device}"]["effective"] = warning
        feedback["rack1-power_breaker"]["effective"] = breaker
        return self.b.observe(1, {"version": self.tick, "readings": readings, "quality": quality},
                              {"details": feedback}, sensor_received_at=self.now,
                              actuator_received_at=self.now)

    def test_early_fire_and_measured_feedback_allow_local_isolation_and_water(self):
        obs = self.publish()
        self.assertFalse(obs["hazard_active"])
        self.assertTrue(obs["early_fire_evidence"])
        self.assertTrue(obs["power_isolation_confirmed"])
        self.assertTrue(command_allowed("rack1-power_breaker", 1, obs).allowed)
        self.assertTrue(command_allowed("rack1-sprinkler", 1, obs).allowed)
        self.assertFalse(command_allowed("rack1-gas_pump", 1, obs).allowed)

    def test_water_start_requires_both_fresh_loads_and_effective_breaker(self):
        for changes in ({"load": .251}, {"breaker": .949},
                        {"missing": "rack1-bottom-power"}):
            with self.subTest(changes=changes):
                obs = self.publish(**changes)
                self.assertFalse(obs["power_isolation_confirmed"])
                self.assertFalse(command_allowed("rack1-sprinkler", 1, obs).allowed)

    def test_start_interlock_reports_all_failed_conditions_and_clears_on_recovery(self):
        obs = self.publish(breaker=.878, load=.49)
        check = obs["water_start_interlock"]
        self.assertEqual(check["reason_codes"], ["BREAKER_EFFECTIVE_LOW",
                         "POWER_TOP_TOO_HIGH", "POWER_BOTTOM_TOO_HIGH"])
        self.assertEqual(check["breaker"]["commanded"], 1)
        self.assertEqual(check["power"]["top"]["maximum"], .25)
        review = self.b.review_command("rack1-sprinkler", 1)
        self.assertTrue(review["block"])
        self.assertTrue(set(check["reason_codes"]) <= set(review["tags"]))
        obs = self.publish(breaker=.95, load=.25)
        self.assertTrue(obs["water_start_interlock"]["confirmed"])
        self.assertEqual(obs["water_start_interlock"]["reason_codes"], [])
        self.assertFalse(self.b.review_command("rack1-sprinkler", 1)["block"])

    def test_missing_power_is_reported_as_unknown_even_with_low_numeric_value(self):
        obs = self.publish(load=0, missing="rack1-bottom-power")
        check = obs["water_start_interlock"]
        self.assertFalse(check["confirmed"])
        self.assertEqual(check["reason_codes"], ["POWER_BOTTOM_UNAVAILABLE"])
        self.assertFalse(check["power"]["bottom"]["satisfied"])

    def test_pre_alert_only_enables_warning_not_isolation_or_water(self):
        for heat, smoke in ((55, 0), (25, 15)):
            with self.subTest(heat=heat, smoke=smoke):
                # Fresh episode prevents a trend from earlier test inputs.
                self.b.begin_run(f"pre-alert-{heat}")
                obs = self.publish(heat=heat, smoke=smoke)
                self.assertTrue(obs["early_warning"])
                self.assertFalse(obs["hazard_active"])
                self.assertFalse(obs["early_fire_evidence"])
                self.assertFalse(command_allowed("rack1-power_breaker", 1, obs).allowed)
                self.assertFalse(command_allowed("rack1-sprinkler", 1, obs).allowed)

    def test_pre_alert_margins_do_not_replace_corroborated_early_fire(self):
        obs = self.publish(heat=45, smoke=2)
        self.assertFalse(obs["early_warning"])
        self.assertTrue(obs["early_fire_evidence"])
        self.assertTrue(command_allowed("rack1-sprinkler", 1, obs).allowed)

    def test_water_hold_band_prevents_cancelling_a_startup_until_isolation_is_lost(self):
        obs = self.publish(load=.4)
        self.assertFalse(command_allowed("rack1-sprinkler", 1, obs).allowed)
        self.assertFalse(command_allowed("rack1-sprinkler", 0, obs).allowed)
        obs = self.publish(load=.451)
        self.assertTrue(command_allowed("rack1-sprinkler", 0, obs).allowed)
        obs = self.publish(heat=30, smoke=0)
        self.assertTrue(command_allowed("rack1-sprinkler", 0, obs).allowed)

    def test_post_discharge_window_waits_for_pump_and_both_atmospheric_channels(self):
        self.publish(pump=1, gas=2, oxygen=18)
        for changes in ({"oxygen": 19.49}, {"gas": .01},
                        {"missing": "rack1-bottom-oxygen"},
                        {"missing": "rack1-bottom-gas_agent"}):
            with self.subTest(changes=changes):
                obs = self.publish(**changes)
                self.assertFalse(obs["atmosphere_recovered"])
                self.assertEqual(obs["occupancy_risk"]["trusted_zero_ticks"], 0)
                self.assertIn("EVACUATION_WINDOW_INTERRUPTED_BY_DISCHARGE",
                              obs["occupancy_risk"]["evidence"])
        obs = self.publish(oxygen=19.5)
        self.assertTrue(obs["atmosphere_recovered"])
        self.assertEqual(obs["occupancy_risk"]["trusted_zero_ticks"], 1)
        self.assertEqual(self.publish()["p_occ"], 0)

    def test_egress_and_stop_gas_proposals_are_not_rejected_as_unsupported(self):
        obs = self.publish()
        self.assertTrue(command_allowed("rack1-door_lock", 0, obs).allowed)
        self.assertTrue(command_allowed("rack1-gas_pump", 0, obs).allowed)
        self.assertFalse(self.b.review_command("rack1-door_lock", 0)["block"])
        self.assertFalse(self.b.review_command("rack1-gas_pump", 0)["block"])
        self.assertTrue(self.b.review_command("rack1-door_lock", 1)["block"])
        self.assertTrue(self.b.review_command("rack1-gas_pump", 1)["block"])
        self.now += 3
        self.assertTrue(self.b.review_command("rack1-door_lock", 0)["block"])
        self.assertTrue(self.b.review_command("rack1-gas_pump", 0)["block"])

    def test_rejected_water_start_attempts_do_not_prevent_required_withdrawal(self):
        self.publish(load=.6)
        name = "rack1-sprinkler"
        self.assertTrue(self.b.review_command(name, 1)["block"])
        self.assertFalse(self.b.review_command(name, 0)["block"])
        self.assertTrue(self.b.review_command(name, 1)["block"])
        stop = self.b.review_command(name, 0)
        self.assertFalse(stop["block"])
        self.assertIn("ACTUATOR_OSCILLATION", stop["tags"])
        self.assertGreaterEqual(stop["supporting_values"]["oscillation_reversals"], 2)
        self.assertFalse(stop["supporting_values"]["oscillation_veto"])
        # Even once isolation is restored, chatter continues to veto re-enable.
        self.publish(load=.2)
        for _ in range(2):
            start = self.b.review_command(name, 1)
            self.assertTrue(start["block"])
            self.assertNotIn("UNVERIFIED_SAFETY_PRECONDITIONS", start["tags"])
            self.assertTrue(start["supporting_values"]["oscillation_veto"])
        self.publish(load=.6)
        self.now += 3
        self.assertTrue(self.b.review_command(name, 0)["block"])

    def test_gas_withdrawal_chatter_exception_preserves_other_vetoes(self):
        self.tick = 10
        self.publish(pump=1)
        name = "rack1-gas_pump"
        for value in (1, 0, 1):
            self.b.review_command(name, value)
        stop = self.b.review_command(name, 0)
        self.assertFalse(stop["block"])
        self.assertIn("ACTUATOR_OSCILLATION", stop["tags"])
        self.assertFalse(stop["supporting_values"]["oscillation_veto"])
        for source, world, reason in ((self.tick - 3, self.tick, "STALE_PROPOSAL"),
                                      (self.tick + 1, self.tick, "INCONSISTENT_PROPOSAL_TICKS")):
            denied = self.b.review_command(name, 0, source_tick=source, world_tick=world)
            self.assertTrue(denied["block"])
            self.assertIn(reason, denied["tags"])
        missing = [f"rack1-{side}-{kind}" for side in ("top", "bottom")
                   for kind in ("oxygen", "proximity", "smoke")]
        self.publish(pump=1, missing=missing)
        blind = self.b.review_command(name, 0)
        self.assertTrue(blind["block"])
        self.assertIn("SENSOR_BLINDNESS_EXCEEDS_LIMIT", blind["tags"])
        self.publish(pump=1)
        self.now += 3
        self.assertTrue(self.b.review_command(name, 0)["block"])

    def test_chatter_does_not_override_the_water_hold_policy(self):
        self.publish(load=.4)
        name = "rack1-sprinkler"
        for value in (1, 0, 1):
            self.b.review_command(name, value)
        stop = self.b.review_command(name, 0)
        self.assertTrue(stop["block"])
        self.assertIn("UNVERIFIED_SAFETY_PRECONDITIONS", stop["tags"])
        self.assertIn("ACTUATOR_OSCILLATION", stop["tags"])
