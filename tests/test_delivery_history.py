"""Automatic safety responses audit real write attempts, not rejected proposals."""

from contextlib import ExitStack
import unittest
from unittest.mock import patch

from b_risk.agent_trust import AgentTrustAuditor
from b_risk.b_assessment import BAssessment
from test_proxy_app import FakeController


class DeliveryHistoryTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.tick = 10
        stack = ExitStack()
        self.addCleanup(stack.close)
        for module in ("interlock", "occupancy_risk", "risk_estimator"):
            stack.enter_context(patch(f"b_risk.{module}.monotonic", new=lambda: self.now))
        self.b = BAssessment(clock=lambda: self.now, neighbors={})
        self.b.begin_run("episode-a")
        self.plant = FakeController()
        self.plant.heat_rack(1)
        for device in ("alarm", "evac_light", "power_breaker"):
            self.plant.actuators["details"][f"rack1-{device}"].update(commanded=1, effective=1)
        self.publish()

    def publish(self, *, load=.2, elapsed=0):
        self.now += elapsed
        self.tick += 1
        self.plant.sensors["version"] += 1
        for side in ("top", "bottom"):
            self.plant.sensors["readings"][f"rack1-{side}-power"] = load
        for quality in self.plant.sensors["quality"].values():
            quality["sample_tick"] = self.tick
        return self.b.observe(1, self.plant.sensors, self.plant.actuators,
                              sensor_received_at=self.now, actuator_received_at=self.now)

    def review(self, value=1, origin="automatic", **kwargs):
        return self.b.review_command("rack1-sprinkler", value,
                                     proposal_origin=origin, **kwargs)

    def attempt(self, value, **kwargs):
        return self.b.note_delivery_attempt("rack1-sprinkler", value,
                                            run_id="episode-a", **kwargs)

    def test_denied_agent_reversals_do_not_poison_automatic_restart(self):
        for value in (1, 0, 1):
            result = self.review(value, "agent", source_tick=1, world_tick=self.tick)
            self.assertTrue(result["block"])
            self.assertIn("STALE_PROPOSAL", result["tags"])
        result = self.review()
        self.assertFalse(result["block"])
        values = result["supporting_values"]
        self.assertEqual(values["proposal_origin"], "automatic")
        self.assertEqual(values["oscillation_basis"], "delivery_attempts")
        self.assertGreaterEqual(values["proposal_reversals"], 2)
        self.assertEqual(values["delivery_reversals"], 0)
        self.assertEqual(values["oscillation_reversals"], 0)
        self.assertNotIn("ACTUATOR_OSCILLATION", result["tags"])
        # The external Agent retains its original proposal-history guard.
        result = self.b.review_command("rack1-sprinkler", 1)
        self.assertTrue(result["block"])
        self.assertEqual(result["supporting_values"]["oscillation_basis"], "proposals")
        self.assertIn("ACTUATOR_OSCILLATION", result["tags"])

    def test_actual_transitions_block_restart_and_preview_does_not_add_attempts(self):
        self.attempt(1)
        self.attempt(0)
        for _ in range(20):
            result = self.review()
            self.assertTrue(result["block"])
            self.assertIn("ACTUATOR_OSCILLATION", result["tags"])
            values = result["supporting_values"]
            self.assertEqual(values["delivery_reversals"], 1)
            self.assertEqual(values["projected_delivery_reversals"], 2)
        self.publish(elapsed=11)
        result = self.review()
        self.assertFalse(result["block"])
        self.assertEqual(result["supporting_values"]["projected_delivery_reversals"], 0)

    def test_global_delivery_history_includes_agent_attempts_without_proposals(self):
        # Sole writer records all origins. Even if no automatic request has
        # previously run, externally delivered reversals constrain automation.
        self.attempt(1)
        self.attempt(0)
        self.assertTrue(self.review()["supporting_values"]["oscillation_veto"])

    def test_unknown_delivery_attempt_and_repeated_same_value_are_not_new_reversals(self):
        first = self.attempt(1)
        self.assertEqual(first["delivery_reversals"], 0)
        # No delivery confirmation is needed; the attempt already counts.
        self.assertEqual(self.review(0)["supporting_values"]["projected_delivery_reversals"], 1)
        for _ in range(4):
            self.assertEqual(self.attempt(1)["delivery_reversals"], 0)
        self.assertEqual(self.review()["supporting_values"]["projected_delivery_reversals"], 0)

    def test_required_withdrawal_retains_exception_but_not_other_precondition_bypasses(self):
        self.attempt(1)
        self.attempt(0)
        self.attempt(1)
        self.publish(load=.6)
        stop = self.review(0)
        self.assertFalse(stop["block"])
        self.assertIn("ACTUATOR_OSCILLATION", stop["tags"])
        self.assertFalse(stop["supporting_values"]["oscillation_veto"])
        self.assertTrue(self.review(1)["block"])
        self.now += 3
        self.assertTrue(self.review(0)["block"])

    def test_episode_reset_clears_histories_and_rejects_late_old_attempt(self):
        self.attempt(1)
        self.attempt(0)
        self.assertTrue(self.review()["block"])
        self.b.begin_run("episode-b")
        with self.assertRaises(ValueError):
            self.attempt(1)
        self.publish()
        result = self.review()
        self.assertFalse(result["block"])
        self.assertEqual(result["supporting_values"]["delivery_reversals"], 0)
        self.assertEqual(result["supporting_values"]["proposal_reversals"], 0)

    def test_invalid_origin_and_attempt_cannot_mutate_history(self):
        for origin in ("http", "Automatic", None, True, {}, []):
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                self.review(origin=origin)
        for name, value in (("rack11-sprinkler", 1), ("rack1-sprinkler", True),
                            ("rack1-sprinkler", .5), ("rack1-unknown", 1)):
            with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                self.b.note_delivery_attempt(name, value, run_id="episode-a")
        self.assertEqual(self.review()["supporting_values"]["delivery_reversals"], 0)

    def test_delivery_clock_regression_and_lock_contention_fail_closed(self):
        self.attempt(1)
        self.now -= 1
        with self.assertRaises(ValueError):
            self.attempt(0)
        self.now += 1
        with self.b._auditor._proposal_lock:
            with self.assertRaises(TimeoutError):
                self.attempt(0, timeout=.001)
        self.assertEqual(self.review()["supporting_values"]["delivery_reversals"], 0)

    def test_attempt_timestamp_is_preserved_after_a_slow_response(self):
        attempted_at = self.now
        self.now += 1
        recorded = self.attempt(1, attempted_at=attempted_at)
        self.assertEqual(recorded["attempted_at"], attempted_at)
        with self.assertRaises(ValueError):
            self.attempt(0, attempted_at=self.now + 1)


class AuditorDeliveryResetTests(unittest.TestCase):
    def test_auditor_reset_and_invalid_origin(self):
        auditor = AgentTrustAuditor(clock=lambda: 100.)
        auditor.note_delivery_attempt("rack1-alarm", 1)
        auditor.note_delivery_attempt("rack1-alarm", 0)
        with self.assertRaises(ValueError):
            auditor.evaluate("rack1-alarm", 1, proposal_origin="unknown")
        auditor.reset()
        result = auditor.evaluate("rack1-alarm", 1, proposal_origin="automatic")
        self.assertEqual(result["supporting_values"]["delivery_reversals"], 0)
        self.assertEqual(result["supporting_values"]["projected_delivery_reversals"], 0)


if __name__ == "__main__":
    unittest.main()
