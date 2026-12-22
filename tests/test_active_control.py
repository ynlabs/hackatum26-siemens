"""Simulated timing, post-actuation feedback and room-level arbitration."""
from copy import deepcopy
import unittest

from b_risk.active_control import AdaptiveTiming, RoomControl, current_control
from b_risk.proposal_policy import command_allowed
from c_safety_decision.kernel import Policy
from scripts.benchmark_incidents import EXTRA_FIRE_JOBS, HOLDOUT_JOBS, JOBS, summary
from scripts.delivery_lab import Lab
from scripts.verify_safety import NOW, evidence


class ControlLab(unittest.TestCase):
    def setUp(self):
        self.lab = self.enterContext(Lab().open())
        self.runtime = self.lab.runtime
        for rack in (4, 5, 6):
            for device in ("alarm", "evac_light"):
                self.set_device(rack, device, 1, 1)

    def set_device(self, rack, device, commanded, effective, fault=False):
        self.lab.plant.actuators["details"][f"rack{rack}-{device}"].update(
            commanded=commanded, effective=effective, faulted=fault)

    def measure(self, rack, heat, smoke=8):
        values = self.lab.plant.sensors["readings"]
        values[f"rack{rack}-top-temperature"] = heat
        values[f"rack{rack}-top-smoke"] = smoke

    def control(self, rack=5):
        return self.runtime.risks[rack]["control"]

    def snapshot(self, rack=5):
        return next(v for v in self.runtime.response_snapshot()["racks"] if v["rack_id"] == rack)

    def wet(self, rack):
        self.set_device(rack, "power_breaker", 1, 1)
        self.set_device(rack, "sprinkler", 1, 1)

    def plume(self):
        self.wet(4)
        for i in range(9):
            self.measure(4, 115 - i)
            self.measure(5, 47, 2.2 if i == 8 else 0)
            self.lab.advance(1)
        self.assertEqual(self.control(4)["phase"], "cooling")
        self.assertEqual(self.control()["review_ticks"], 3)

    def test_confirmed_cooling_allows_only_a_bounded_review(self):
        self.plume()
        self.assertEqual(self.control()["zone"], "exposed")
        self.assertEqual(self.control()["upstream"], [4])
        self.assertIn(5, self.control(4)["downstream"])
        self.assertTrue(self.control()["sources_cooling"])
        self.assertTrue(self.snapshot()["asset_plan"]["defer_isolation"])
        verdict = command_allowed("rack5-power_breaker", 1, self.runtime.risks[5])
        self.assertEqual(verdict.rule, "ISOLATION_REVIEW")
        self.assertFalse(verdict.allowed)
        self.assertNotIn(("rack5-power_breaker", 1), self.runtime._response_intents())
        self.assertEqual(self.runtime.command("rack5-power_breaker", 1)["status"], "blocked")
        self.lab.advance(0)
        self.assertEqual(self.control()["review_ticks"], 3)
        for n in (2, 1, 0):
            self.measure(4, 104 + n)
            self.lab.advance(1)
            self.assertEqual(self.control()["review_ticks"], n)
        self.assertEqual(self.runtime.command("rack5-power_breaker", 1)["status"], "applied")
        self.assertEqual(self.runtime.command("rack5-sprinkler", 1)["status"], "blocked")

    def test_speeding_up_shortens_review_and_slowing_again_cannot_extend_it(self):
        self.plume()
        view = deepcopy(self.runtime.risks[5])
        timing = AdaptiveTiming()
        def remaining(tick, rate):
            view["predictions"]["reignition"]["rise_per_tick"] = rate
            return timing.remaining(view, tick, (46, 26), (3, 0), True)
        self.assertEqual(remaining(10, .1), 3)
        self.assertEqual(remaining(11, .2), 1)
        self.assertEqual(remaining(12, .1), 0)
        self.assertEqual(remaining(13, .1), 0)

    def test_temperature_or_smoke_escalation_or_missing_evidence_cancels(self):
        self.plume()
        v = self.runtime.risks[5]
        for heat, smoke in (((55, 25), (2, 0)), ((46, 45), (2, 0)), ((47, 25), (5, 0))):
            self.assertFalse(AdaptiveTiming().remaining(v, 20, heat, smoke, True))
        for key in ("hazard_active", "hazard_projected", "gas_emergency", "egress_unconfirmed"):
            self.assertFalse(AdaptiveTiming().remaining({**v, key: True}, 20, (47, 25), (2, 0), True))
        self.measure(5, 60, 2)
        self.lab.advance(1)
        self.assertFalse(self.control()["review_ticks"])
        self.assertEqual(self.runtime.command("rack5-power_breaker", 1)["status"], "applied")

    def test_breaker_fault_at_source_ends_downstream_wait_and_prioritizes_stop(self):
        self.plume()
        self.set_device(4, "power_breaker", 1, 0, fault=True)
        self.lab.advance(1)
        self.assertEqual(self.control(4)["phase"], "isolation_lost")
        self.assertTrue(self.control()["peer_critical"])
        self.assertFalse(self.control()["review_ticks"])
        actions = self.runtime._response_intents()
        self.assertLess(actions.index(("rack4-sprinkler", 0)), actions.index(("rack5-power_breaker", 1)))
        self.assertEqual(self.runtime.command("rack4-sprinkler", 0)["status"], "applied")

    def test_missing_source_never_implies_cooling(self):
        self.plume()
        self.lab.plant.sensors["quality"]["rack4-top-temperature"]["status"] = "missing"
        self.lab.advance(1)
        self.assertFalse(self.control()["sources_cooling"])
        self.assertEqual(self.control()["review_ticks"], 0)
        self.assertEqual(self.control(4), {})

    def test_stale_review_removed_without_changing_cached_decision(self):
        self.plume()
        v = self.runtime.risks[5]
        expired = current_control(v, self.control()["valid_until"])
        self.assertFalse(expired["asset_plan"]["defer_isolation"])
        self.assertTrue(v["asset_plan"]["defer_isolation"])
        self.lab.now += self.runtime.settings.max_age
        self.assertEqual(self.snapshot()["control"], {})
        self.assertFalse(self.snapshot()["asset_plan"]["defer_isolation"])
        self.assertEqual(self.runtime.command("rack5-power_breaker", 1)["status"], "blocked")

    def test_no_evidence_from_a_previous_episode(self):
        self.plume()
        self.lab.plant.episode = "different"
        self.lab.advance(1)
        self.assertEqual(self.control(4)["wet_samples"], 1)
        self.assertFalse(self.control()["review_ticks"])

    def test_command_is_not_delivery_and_repeated_sampling_is_not_progress(self):
        self.measure(5, 110)
        self.set_device(5, "power_breaker", 1, 1)
        self.set_device(5, "sprinkler", 1, 0)
        self.lab.advance(1)
        for _ in range(6):
            self.lab.advance(0)
        self.assertEqual(self.control()["wait_ticks"], 0)
        self.assertEqual(self.control()["phase"], "waiting_effect")
        for _ in range(5):
            self.lab.advance(1)
        self.assertIn("SUPPRESSION_NOT_EFFECTIVE", self.snapshot()["reason_codes"])
        self.assertTrue(self.snapshot()["requires_attention"])
        self.assertNotIn(("rack5-sprinkler", 1), self.runtime._response_intents())
        self.set_device(5, "sprinkler", 1, .5)
        self.lab.advance(1)
        self.assertEqual(self.control()["phase"], "verifying")
        self.assertIsNone(self.control()["escalation"])

    def test_post_water_trend_uses_only_distinct_wet_samples(self):
        self.wet(5)
        for heat in (110, 108, 106):
            self.measure(5, heat)
            self.lab.advance(1)
            self.lab.advance(0)
        self.assertEqual(self.control()["phase"], "cooling")
        self.assertEqual(self.control()["cooling_ticks"], 14)
        self.assertEqual(self.control()["wet_samples"], 3)
        self.lab.advance(2)
        self.assertEqual(self.control()["wet_samples"], 1)
        self.assertIsNone(self.control()["cooling_ticks"])

    def test_insufficient_time_to_cool_escalates_without_forced_release(self):
        self.wet(5)
        for heat, level in ((110, .99), (108, .98), (106, .97)):
            self.measure(5, heat)
            self.set_device(5, "power_breaker", 1, level)
            self.lab.advance(1)
        status = self.control()
        self.assertEqual(status["phase"], "short_window")
        self.assertEqual(status["margin_ticks"], 3 - 14 - 2)
        self.assertIn("COOLING_OUTLASTS_ISOLATION", self.snapshot()["reason_codes"])
        self.assertEqual(self.runtime.command("rack5-sprinkler", 0)["status"], "blocked")
        for name, value in (("gas_pump", 1), ("power_breaker", 0), ("door_lock", 1)):
            self.assertEqual(self.runtime.command("rack5-" + name, value)["status"], "blocked")

    def test_stalled_cooling_escalates_and_is_audited(self):
        self.wet(5)
        self.measure(5, 100)
        for _ in range(3):
            self.lab.advance(1)
        self.assertEqual(self.control()["phase"], "stalled")
        self.runtime.respond_once()
        events = [e for e in self.lab.events if e.get("event") == "automatic_response_state"
                  and e.get("rack_id") == 5]
        self.assertEqual(events[-1]["state"]["control"]["escalation"], "SUPPRESSION_NOT_COOLING")
        self.measure(5, 95)
        self.lab.advance(1)
        self.assertEqual(self.control()["phase"], "cooling")

    def test_residual_heat_reopens_review_without_unsafe_suppression(self):
        self.wet(5)
        self.measure(5, 105)
        self.lab.advance(1)
        self.set_device(5, "sprinkler", 0, 0)
        self.measure(5, 90)
        self.lab.advance(1)
        self.assertEqual(self.control()["phase"], "residual_heat")
        self.assertIn("REHEAT_AFTER_WATER", self.snapshot()["reason_codes"])
        self.set_device(5, "power_breaker", 1, .94)
        self.lab.advance(1)
        self.assertEqual(self.runtime.command("rack5-sprinkler", 1)["status"], "blocked")

    def test_order_and_direction_of_neighbor_links(self):
        self.plume()
        a = deepcopy(self.runtime.risks)
        b = deepcopy(dict(reversed(list(a.items()))))
        mapping = {r: set() for r in a}
        mapping[5] = {4}
        for data in (a, b):
            room = RoomControl(data)
            room.update(data, mapping, self.control()["tick"], self.lab.now)
        self.assertEqual(a[4]["control"]["downstream"], [5])
        self.assertEqual(a[5]["control"]["upstream"], [4])
        self.assertEqual(a[3]["control"]["upstream"], [])
        self.assertEqual(a, b)


class Boundaries(unittest.TestCase):
    def test_c_rechecks_ambiguity_even_if_a_stale_plan_asks_to_wait(self):
        frame = evidence("combined", "confirmed", "boundary", "boundary", "clear", "fresh")
        frame.sensors["readings"]["rack5-bottom-temperature"] = 25
        frame.actuators["details"]["rack5-power_breaker"].update(commanded=0, effective=0)
        view = dict(rack_id=5, asset_plan=dict(defer_isolation=True), control=dict(valid_until=NOW + 1))
        def evaluate():
            return Policy().evaluate("rack5-power_breaker", 1, frame, NOW, assessment=view)
        self.assertEqual(evaluate().code, "ISOLATION_REVIEW")
        view["control"]["valid_until"] = NOW
        self.assertTrue(evaluate().allowed)
        view["control"]["valid_until"] = NOW + 1
        frame.sensors["readings"]["rack5-top-temperature"] = 60
        self.assertTrue(evaluate().allowed)

    def test_results_cannot_mix_the_three_seed_groups(self):
        self.assertEqual([len(x) for x in (JOBS, EXTRA_FIRE_JOBS, HOLDOUT_JOBS)], [24, 8, 8])
        self.assertEqual(len(set(JOBS + EXTRA_FIRE_JOBS + HOLDOUT_JOBS)), 40)
        rows = [dict(scenario=s, seed=n) for s, n in EXTRA_FIRE_JOBS]
        with self.assertRaises(ValueError):
            summary(rows, HOLDOUT_JOBS)
