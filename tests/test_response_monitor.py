"""Isolation monitoring reports failures; it never grants execution permits."""

from copy import deepcopy
import json
import unittest

from response_monitor import SuppressionMonitor


def frame(now, *, effective=.948, load=.1, water=0, hazard=True, forecast=False):
    signals = {
        device: {"commanded": value, "effective": float(value), "faulted": False}
        for device, value in (("power_breaker", 1), ("sprinkler", water), ("alarm", 1),
                              ("evac_light", 1), ("door_lock", 0))
    }
    signals["power_breaker"]["effective"] = effective
    channels = {
        f"rack2-{side}-{kind}": {"state": "fresh", "measured_value": value}
        for side in ("top", "bottom")
        for kind, value in (("temperature", 75 if hazard else 30),
                            ("smoke", 25 if hazard else 0), ("power", load))
    }
    view = {"rack_id": 2, "command_cache_valid_until": now + 2,
            "observation_fresh": True, "hazard_active": hazard, "hazard_projected": forecast,
            "early_fire_evidence": hazard, "signals": signals,
            "sensor_evidence": {"channels": channels},
            "power_isolation_confirmed": effective >= .95 and load <= .25}
    return {2: view}, {"details": {f"rack2-{device}": deepcopy(value)
                                  for device, value in signals.items()}}


class SuppressionMonitorTests(unittest.TestCase):
    def setUp(self):
        self.monitor = SuppressionMonitor()

    def observe(self, now, **kwargs):
        views, actuators = frame(now, **kwargs)
        return self.monitor.update(views, actuators, now=now, available=True)["racks"][0]

    def test_inadequate_feedback_escalates_without_changing_requested_state(self):
        row = self.observe(100)
        self.assertEqual(row["state"], "waiting_isolation")
        self.assertFalse(row["requires_attention"])
        self.assertEqual(row["breaker"]["commanded"], 1)
        self.assertEqual(row["breaker"]["effective"], .948)
        for now in range(101, 110):
            self.assertEqual(self.observe(now)["state"], "waiting_isolation")
        row = self.observe(110)
        self.assertEqual(row["state"], "isolation_failed")
        self.assertTrue(row["requires_attention"])
        self.assertEqual(row["blocked_since"], 100)
        self.assertEqual(row["elapsed_seconds"], 10)
        self.assertIn("BREAKER_EFFECTIVE_LOW", row["reason_codes"])

    def test_loss_while_sprinkling_is_immediately_visible(self):
        row = self.observe(100, water=1)
        self.assertEqual(row["state"], "isolation_lost")
        self.assertTrue(row["requires_attention"])
        waiting = self.observe(101, water=0)
        self.assertEqual(waiting["state"], "waiting_isolation")
        self.assertTrue(waiting["requires_attention"])
        self.assertEqual(self.observe(111, water=0)["state"], "isolation_failed")

    def test_health_distinguishes_degradation_from_pending_and_unknown(self):
        for health, fault, expected in ((.90, False, "degraded"), (1, False, "pending_or_unexplained"),
                                        (None, False, "insufficient_health_unknown"), (1, True, "faulted")):
            with self.subTest(health=health, fault=fault):
                self.monitor.reset()
                views, actuators = frame(100)
                for feedback in (views[2]["signals"]["power_breaker"], actuators["details"]["rack2-power_breaker"]):
                    feedback["faulted"] = fault
                    if health is not None:
                        feedback["health"] = health
                row = self.monitor.update(views, actuators, now=100, available=True)["racks"][0]
                self.assertEqual(row["breaker_condition"], expected)
                self.assertFalse(row["isolation_start_confirmed"])
                if health is None:
                    self.assertNotIn("health", row["breaker"])
                expired = self.monitor.snapshot(now=103, available=True)["racks"][0]
                self.assertEqual(expired["breaker_condition"], "observation_unavailable")

    def test_recovery_requires_both_breaker_and_fresh_low_power(self):
        self.observe(100)
        self.observe(111)
        row = self.observe(112, effective=.97, load=.30)
        self.assertEqual(row["state"], "isolation_failed")
        self.assertIn("POWER_TOP_TOO_HIGH", row["reason_codes"])
        row = self.observe(113, effective=.97, load=.20)
        self.assertEqual(row["state"], "ready_to_suppress")
        self.assertTrue(row["candidate_only"])
        self.assertTrue(row["start_policy_allowed"])
        self.assertFalse(row["requires_attention"])
        self.assertIsNone(row["blocked_since"])
        self.assertEqual(row["sprinkler"]["commanded"], 0)

    def test_hold_band_does_not_report_loss_for_a_valid_active_sprinkler(self):
        row = self.observe(100, effective=.97, load=.40, water=1)
        self.assertEqual(row["state"], "suppression_requested")
        self.assertTrue(row["isolation_hold_confirmed"])
        self.assertFalse(row["isolation_start_confirmed"])
        self.assertFalse(row["start_policy_allowed"])

    def test_stale_snapshot_cannot_report_ready(self):
        self.observe(100, effective=.97)
        for available, now in ((True, 102), (False, 101)):
            row = self.monitor.snapshot(now=now, available=available)["racks"][0]
            self.assertEqual(row["state"], "observation_unavailable")
            self.assertFalse(row["start_policy_allowed"])
            self.assertEqual(row["start_policy_rule"], "OBSERVATION_UNAVAILABLE")
            self.assertFalse(row["isolation_start_confirmed"])

    def test_observation_gap_preserves_blocked_timer_and_previous_failure(self):
        self.observe(100)
        self.observe(110)
        views, actuators = frame(120, effective=.97)
        row = self.monitor.update(views, actuators, now=120, available=False)["racks"][0]
        self.assertEqual(row["state"], "observation_unavailable")
        self.assertEqual(row["blocked_since"], 100)
        self.assertTrue(row["requires_attention"])
        self.assertEqual(self.observe(121)["state"], "isolation_failed")

    def test_missing_or_faulted_feedback_never_reports_ready(self):
        for issue in ("power", "thermal", "breaker", "faulted", "sprinkler_faulted", "mismatch"):
            with self.subTest(issue=issue):
                self.monitor.reset()
                views, actuators = frame(100, effective=.97)
                view = views[2]
                if issue == "power":
                    del view["sensor_evidence"]["channels"]["rack2-bottom-power"]
                elif issue == "thermal":
                    view["sensor_evidence"]["channels"]["rack2-bottom-smoke"]["state"] = "stale"
                elif issue == "breaker":
                    del actuators["details"]["rack2-power_breaker"]
                elif issue in ("faulted", "sprinkler_faulted"):
                    device = "power_breaker" if issue == "faulted" else "sprinkler"
                    actuators["details"][f"rack2-{device}"]["faulted"] = True
                    view["signals"][device]["faulted"] = True
                else:
                    actuators["details"]["rack2-power_breaker"]["effective"] = .8
                row = self.monitor.update(views, actuators, now=100, available=True)["racks"][0]
                self.assertNotEqual(row["state"], "ready_to_suppress")
                self.assertFalse(row["start_policy_allowed"])

    def test_forecast_only_does_not_claim_suppression_ready(self):
        row = self.observe(100, effective=.97, hazard=False, forecast=True)
        self.assertEqual(row["state"], "monitoring")
        self.assertIn("PROJECTED_HAZARD_ONLY", row["reason_codes"])
        self.assertFalse(row["start_policy_allowed"])

    def test_new_episode_clears_failure_and_returned_values_are_detached(self):
        self.observe(100)
        row = self.observe(111)
        row["breaker"]["commanded"] = 0
        self.assertEqual(self.monitor.snapshot(now=111, available=True)["racks"][0]["breaker"]["commanded"], 1)
        self.monitor.reset()
        self.assertEqual(self.monitor.snapshot(now=1, available=True), {"racks": [], "requires_attention": False})
        self.assertEqual(self.observe(2)["blocked_since"], 2)

    def test_normal_racks_are_not_recorded_and_invalid_ids_cannot_expand_storage(self):
        views, actuators = frame(100, hazard=False)
        views[999] = {**views[2], "rack_id": 999, "hazard_active": True}
        self.assertEqual(self.monitor.update(views, actuators, now=100, available=True)["racks"], [])

    def test_configuration_and_time_are_finite_and_valid(self):
        for value in (0, -1, True, float("inf"), float("nan")):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    SuppressionMonitor(timeout_seconds=value)
                with self.assertRaises(ValueError):
                    SuppressionMonitor(heartbeat_seconds=value)
        self.observe(100)
        for now in (99, float("nan"), float("inf"), True):
            with self.assertRaises(ValueError):
                self.monitor.snapshot(now=now, available=True)
        json.dumps(self.monitor.snapshot(now=100, available=True), allow_nan=False)


if __name__ == "__main__":
    unittest.main()
