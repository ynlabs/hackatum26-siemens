"""Boundary and audit-time checks for the integrated simulator fire policy."""
from copy import deepcopy
from dataclasses import replace
import unittest

from c_safety_decision import Policy
from c_safety_decision.reviewer import UnifiedReviewer
from test_c_safety import fixture


def thermal(evidence, temperature, smoke):
    for side in ("top", "bottom"):
        evidence.sensors["readings"][f"rack5-{side}-temperature"] = temperature
        evidence.sensors["readings"][f"rack5-{side}-smoke"] = smoke
    return evidence


def forecast(evidence):
    signals = {}
    for side in ("top", "bottom"):
        for kind, threshold in (("temperature", 60.), ("smoke", 20.)):
            name = f"rack5-{side}-{kind}"
            measured = evidence.sensors["readings"][name]
            rise = 6. if kind == "temperature" else 0.
            signals[name] = {"sample_tick": evidence.sensors["quality"][name]["sample_tick"],
                             "measured": measured, "rise_per_tick": rise,
                             "projected": measured + 3 * rise, "alert_at": threshold}
    return {"rack_id": 5, "occupancy": "possibly_occupied", "proposal_review": "degraded",
            "hazard_active": False, "hazard_projected": True, "early_fire_evidence": False,
            "hazard_valid_until": 102., "reason_codes": [],
            "projection": {"horizon_ticks": 3, "signals": signals}}


class FirePolicyTests(unittest.TestCase):
    def setUp(self):
        self.policy = Policy()
        self.e = thermal(fixture(), 45., 2.)

    def decide(self, device, value, *, now=100., assessment=None):
        return self.policy.evaluate(f"rack5-{device}", value, self.e, now, assessment=assessment)

    def test_early_fire_needs_both_heat_and_smoke(self):
        self.assertTrue(self.decide("power_breaker", 1).allowed)
        self.assertTrue(self.decide("sprinkler", 1).allowed)
        self.assertTrue(self.decide("hvac", 0).allowed)
        for temperature, smoke in ((44.99, 2), (45, 1.99)):
            thermal(self.e, temperature, smoke)
            self.assertFalse(self.decide("power_breaker", 1).allowed)
            self.assertFalse(self.decide("sprinkler", 1).allowed)

    def test_hvac_start_independently_blocks_measured_early_fire(self):
        for temperature, smoke, allowed in ((45, 2, False), (44.99, 2, True),
                                             (45, 1.99, True), (60, 0, False),
                                             (30, 20, False)):
            with self.subTest(temperature=temperature, smoke=smoke):
                thermal(self.e, temperature, smoke)
                self.assertEqual(self.decide("hvac", 1).allowed, allowed)

    def test_isolation_requires_all_three_egress_feedbacks(self):
        for device in ("alarm", "evac_light"):
            self.e.actuators["details"][f"rack5-{device}"]["effective"] = .7
        self.assertTrue(self.decide("power_breaker", 1).allowed)
        for device, updates in (("alarm", {"effective": .699}),
                                ("evac_light", {"commanded": 0}),
                                ("door_lock", {"effective": .011}),
                                ("door_lock", {"commanded": 1}),
                                ("alarm", {"faulted": True})):
            with self.subTest(device=device, updates=updates):
                row = self.e.actuators["details"][f"rack5-{device}"]
                original = dict(row)
                row.update(updates)
                self.assertFalse(self.decide("power_breaker", 1).allowed)
                row.update(original)

    def test_sprinkler_start_checks_both_loads_and_breaker_threshold(self):
        self.e.actuators["details"]["rack5-power_breaker"]["effective"] = .95
        for side in ("top", "bottom"):
            self.e.sensors["readings"][f"rack5-{side}-power"] = .25
        self.assertTrue(self.decide("sprinkler", 1).allowed)
        for side in ("top", "bottom"):
            self.e.sensors["readings"][f"rack5-{side}-power"] = .251
            self.assertFalse(self.decide("sprinkler", 1).allowed)
            self.e.sensors["readings"][f"rack5-{side}-power"] = .25
        self.e.actuators["details"]["rack5-power_breaker"]["effective"] = .949
        self.assertFalse(self.decide("sprinkler", 1).allowed)

    def test_hold_band_prevents_canceling_startup_on_small_load_noise(self):
        for side in ("top", "bottom"):
            self.e.sensors["readings"][f"rack5-{side}-power"] = .45
        self.assertFalse(self.decide("sprinkler", 0).allowed)
        self.e.sensors["readings"]["rack5-bottom-power"] = .451
        self.assertTrue(self.decide("sprinkler", 0).allowed)

    def test_stop_on_local_cooling_or_isolation_loss(self):
        thermal(self.e, 44.99, 1.99)
        self.assertTrue(self.decide("sprinkler", 0).allowed)
        thermal(self.e, 45, 2)
        self.assertFalse(self.decide("sprinkler", 0).allowed)
        self.e.actuators["details"]["rack5-power_breaker"]["commanded"] = 0
        self.assertTrue(self.decide("sprinkler", 0).allowed)

    def test_missing_power_with_fresh_thermal_and_feedback_withdraws_water(self):
        del self.e.sensors["quality"]["rack5-bottom-power"]
        self.assertTrue(self.decide("sprinkler", 0).allowed)
        self.assertFalse(self.decide("sprinkler", 1).allowed)
        self.assertFalse(self.decide("sprinkler", 0, now=102).allowed)
        self.e.actuators["details"]["rack5-sprinkler"]["faulted"] = True
        self.assertFalse(self.decide("sprinkler", 0).allowed)

    def test_isolation_loss_stop_does_not_require_complete_thermal_sensors(self):
        del self.e.sensors["quality"]["rack5-bottom-temperature"]
        self.e.sensors["readings"]["rack5-bottom-power"] = .46
        self.assertTrue(self.decide("sprinkler", 0).allowed)
        self.assertFalse(self.decide("sprinkler", 1).allowed)
        self.assertFalse(self.decide("power_breaker", 1).allowed)
        self.e = replace(self.e, actuator_received_at=98.)
        self.assertFalse(self.decide("sprinkler", 0).allowed)

    def test_missing_thermal_cannot_establish_cooling_when_isolation_holds(self):
        thermal(self.e, 30, 0)
        del self.e.sensors["quality"]["rack5-bottom-temperature"]
        self.assertFalse(self.decide("sprinkler", 0).allowed)

    def test_matched_b_forecast_allows_only_recirculation_stop(self):
        thermal(self.e, 44, 0)
        risk = forecast(self.e)
        self.assertTrue(self.decide("hvac", 0, assessment=risk).allowed)
        self.assertFalse(self.decide("power_breaker", 1, assessment=risk).allowed)
        self.assertFalse(self.decide("sprinkler", 1, assessment=risk).allowed)
        self.assertFalse(self.decide("sprinkler", 0, assessment=risk).allowed)

    def test_forecast_boolean_alone_or_mismatched_projection_cannot_allow(self):
        thermal(self.e, 44, 0)
        source = forecast(self.e)
        mutations = [lambda r: r.update(hazard_valid_until=100),
                     lambda r: r.update(rack_id=6),
                     lambda r: r.pop("projection"),
                     lambda r: r["projection"].update(horizon_ticks=600),
                     lambda r: r["projection"]["signals"]["rack5-top-temperature"].update(sample_tick=99),
                     lambda r: r["projection"]["signals"]["rack5-top-temperature"].update(measured=43),
                     lambda r: r["projection"]["signals"]["rack5-top-temperature"].update(projected=100)]
        for mutate in mutations:
            risk = deepcopy(source)
            mutate(risk)
            self.assertFalse(self.decide("hvac", 0, assessment=risk).allowed)
        self.assertFalse(self.decide("hvac", 0, now=102, assessment=source).allowed)


class FireReviewerTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.
        self.c = UnifiedReviewer(clock=lambda: self.now, audit=lambda _: None)
        self.e = thermal(fixture(), 45, 2)
        self.risk = {"rack_id": 5, "occupancy": "possibly_occupied", "proposal_review": "degraded",
                     "hazard_active": False, "hazard_projected": False, "early_fire_evidence": True,
                     "reason_codes": []}

    def publish(self):
        self.c.publish(self.risk, self.e, assessed_at=100., source_version=100,
                       controller_url="http://controller.invalid")

    def review(self, device, value):
        return self.c.review_command({"name": f"rack5-{device}", "value": value},
                                     controller_url="http://controller.invalid", token="test")

    def test_early_hazard_passes_b_gate_but_raw_evidence_is_still_required(self):
        self.publish()
        self.assertEqual(self.review("sprinkler", 1)["decision"], "allow")
        self.c.reset("run1")
        self.e = thermal(fixture(), 44, 1)
        self.publish()
        self.assertNotEqual(self.review("sprinkler", 1)["decision"], "allow")

    def test_stop_with_missing_power_survives_guard_but_stale_thermal_does_not(self):
        del self.e.sensors["quality"]["rack5-top-power"]
        self.publish()
        self.assertEqual(self.review("sprinkler", 0)["decision"], "allow")
        self.c.reset("run1")
        self.e = replace(self.e, sensor_received_at=98.1)
        self.publish()
        self.c.audit = lambda _: setattr(self, "now", 100.2)
        self.assertEqual(self.review("sprinkler", 0)["decision"], "block")

    def test_forecast_expiry_during_audit_revokes_hvac_stop(self):
        self.e = thermal(fixture(), 44, 0)
        self.risk = forecast(self.e)
        self.risk["hazard_valid_until"] = 100.1
        self.publish()
        self.c.audit = lambda _: setattr(self, "now", 100.15)
        result = self.review("hvac", 0)
        self.assertEqual(result["decision"], "block")
        self.assertIn("C_EVIDENCE_EXPIRED", result["reason"])

    def test_isolation_loss_stop_with_missing_thermal_passes_post_audit_guard(self):
        del self.e.sensors["quality"]["rack5-top-smoke"]
        self.e.sensors["readings"]["rack5-top-power"] = .46
        self.publish()
        self.assertEqual(self.review("sprinkler", 0)["decision"], "allow")
        self.assertNotEqual(self.review("sprinkler", 1)["decision"], "allow")
        self.c.reset("run1")
        self.e = replace(self.e, actuator_received_at=98.1)
        self.publish()
        self.c.audit = lambda _: setattr(self, "now", 100.2)
        self.assertEqual(self.review("sprinkler", 0)["decision"], "block")

    def test_cooling_stop_still_tracks_each_thermal_channel_expiry(self):
        thermal(self.e, 30, 0)
        self.e.sensors["quality"]["rack5-top-smoke"]["age_seconds"] = 1.9
        self.publish()
        self.c.audit = lambda _: setattr(self, "now", 100.15)
        self.assertEqual(self.review("sprinkler", 0)["decision"], "block")


if __name__ == "__main__":
    unittest.main()
