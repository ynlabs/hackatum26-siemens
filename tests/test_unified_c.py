"""C consumes B, logs refusals, and lets A's Proxy perform every device write."""
from dataclasses import replace
import unittest
from unittest.mock import patch

from c_safety.reviewer import UnifiedReviewer
from proxy_app import create_app
from test_c_safety import fixture
from test_proxy import FakeTransport


URL = "http://controller.invalid:6060"
TOKEN = "unified-test-token"


class UnifiedCTests(unittest.TestCase):
    def setUp(self):
        self.now, self.events = 100., []
        self.c = UnifiedReviewer(clock=lambda: self.now, audit=self.events.append)
        self.e = fixture()
        self.risk = {"rack_id": 5, "occupancy": "possibly_occupied", "proposal_review": "degraded",
                     "hazard_active": True, "hazard_projected": False,
                     "reason_codes": ["NO_VERIFIED_CLEARANCE"]}

    def publish(self, risk=None, evidence=None, **kwargs):
        self.c.publish(risk or self.risk, evidence or self.e, assessed_at=kwargs.get("assessed_at", self.now),
                       source_version=kwargs.get("source_version", (evidence or self.e).sensors["version"]),
                       controller_url=kwargs.get("controller_url", URL))

    def review(self, device="gas_pump", value=1, **kwargs):
        return self.c.review_command({"name": f"rack5-{device}", "value": value},
                                     controller_url=kwargs.get("controller_url", URL), token=TOKEN)

    def ready_fallback(self):
        for device in ("alarm", "evac_light"):
            self.e.actuators["details"][f"rack5-{device}"].update(commanded=0, effective=0)
        self.e.actuators["details"]["rack5-door_lock"].update(commanded=1, effective=1)
        self.e.actuators["details"]["rack5-gas_pump"].update(commanded=1, effective=1)
        self.publish()

    def test_missing_b_never_assumes_safe(self):
        self.assertEqual(self.review("alarm")["decision"], "block")
        self.assertIn("B_ASSESSMENT_UNAVAILABLE", self.review()["reason"])

    def test_c_does_not_make_any_network_calls(self):
        self.ready_fallback()
        with patch("requests.get", side_effect=AssertionError("C must not sample")), patch("requests.post", side_effect=AssertionError("C must not send")):
            self.assertEqual(self.review()["decision"], "replace")

    def test_replacement_is_only_reviewed_first_response_not_original(self):
        self.ready_fallback()
        result = self.review()
        self.assertEqual(result["decision"], "replace")
        self.assertEqual(result["actions"], [
            {"name": "rack5-alarm", "value": 1}, {"name": "rack5-evac_light", "value": 1},
            {"name": "rack5-door_lock", "value": 0}, {"name": "rack5-gas_pump", "value": 0}])
        self.assertNotIn({"name": "rack5-gas_pump", "value": 1}, result["actions"])

    def test_replace_logs_original_refusal_with_b_evidence(self):
        self.ready_fallback()
        self.review()
        event = self.events[-1]
        self.assertEqual(event["event"], "c_intercept")
        self.assertTrue(event["original_blocked"])
        self.assertEqual(event["b_reason_codes"], ["NO_VERIFIED_CLEARANCE"])
        self.assertEqual(event["source_version"], 100)

    def test_plain_block_also_logged(self):
        self.publish()
        self.assertEqual(self.review()["decision"], "block")
        self.assertTrue(self.events[-1]["original_blocked"])

    def test_expired_b_result_blocks(self):
        self.publish()
        self.now = 102
        self.assertIn("B_ASSESSMENT_STALE", self.review()["reason"])

    def test_cross_controller_evidence_cannot_allow(self):
        self.publish()
        self.assertIn("CONTROLLER_MISMATCH", self.review("alarm", controller_url="http://other.invalid")["reason"])

    def test_b_rack_and_observation_version_must_match(self):
        for risk, version in (({**self.risk, "rack_id": 6}, 100), (self.risk, 99)):
            with self.assertRaises(ValueError):
                self.publish(risk=risk, source_version=version)

    def test_unknown_clearance_status_rejected(self):
        with self.assertRaises(ValueError):
            self.publish(risk={**self.risk, "occupancy": "clear"})

    def test_future_or_pre_observation_risk_timestamp_rejected(self):
        for stamp in (99., 101., float("nan")):
            with self.assertRaises(ValueError):
                self.publish(assessed_at=stamp)

    def test_b_unverifiable_blocks_hazardous_allow(self):
        self.publish(risk={**self.risk, "proposal_review": "unverifiable"})
        result = self.review("sprinkler")
        self.assertEqual(result["decision"], "block")
        self.assertIn("B_EVIDENCE_UNVERIFIABLE", result["reason"])

    def test_b_hazard_veto_prevents_unjustified_power_cut(self):
        self.publish(risk={**self.risk, "hazard_active": False})
        self.assertIn("B_HAZARD_NOT_CONFIRMED", self.review("power_breaker")["reason"])

    def test_b_projected_hazard_can_request_warning_without_c_computing_trend(self):
        self.e = fixture(hot=False)
        self.e.actuators["details"]["rack5-alarm"].update(commanded=0, effective=0)
        self.publish(risk={**self.risk, "hazard_active": False, "hazard_projected": True})
        result = self.review()
        self.assertEqual(result["decision"], "replace")
        self.assertEqual(result["actions"], [{"name": "rack5-alarm", "value": 1}])

    def test_stale_measurements_do_not_generate_fallback_from_new_b_timestamp(self):
        self.e = replace(self.e, sensor_received_at=97.)
        self.e.actuators["details"]["rack5-alarm"].update(commanded=0, effective=0)
        self.publish()
        self.assertEqual(self.review()["decision"], "block")

    def test_pending_or_faulted_warning_not_blindly_resent(self):
        self.e.actuators["details"]["rack5-alarm"].update(commanded=1, effective=.3)
        self.e.actuators["details"]["rack5-evac_light"].update(commanded=0, effective=0, faulted=True)
        self.publish()
        self.assertEqual(self.review()["actions"], [])

    def test_defer_never_returns_dependent_water_sequence(self):
        self.e = fixture(powered=True)
        self.e.actuators["details"]["rack5-power_breaker"].update(commanded=0, effective=0)
        self.e.actuators["details"]["rack5-alarm"].update(commanded=0, effective=0)
        self.publish()
        result = self.review("sprinkler")
        self.assertIn("POWER_NOT_CONFIRMED_OFF", result["reason"])
        self.assertNotIn("rack5-sprinkler", [a["name"] for a in result["actions"]])

    def test_reset_invalidates_old_b_assessment(self):
        self.publish()
        self.c.reset("run2")
        self.assertIn("B_ASSESSMENT_UNAVAILABLE", self.review()["reason"])
        with self.assertRaises(ValueError):
            self.publish()

    def test_log_failure_blocks_before_a_can_write(self):
        self.publish()
        self.c.audit = lambda _: (_ for _ in ()).throw(OSError())
        self.assertEqual(self.review("alarm")["decision"], "block")

    def test_a_proxy_sends_allowed_original_exactly_once(self):
        self.publish()
        transport = FakeTransport()
        app = create_app(controller_url=URL, token=TOKEN, reviewer=self.c.review_command, request_func=transport)
        response = app.test_client().post("/actuator/rack5-alarm/command", json={"value": 1},
                                          headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(response.json["status"], "applied")
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(transport.calls[0]["url"], URL + "/actuator/rack5-alarm/command")

    def test_a_proxy_sends_only_c_replacements_and_never_original(self):
        self.ready_fallback()
        transport = FakeTransport()
        app = create_app(controller_url=URL, token=TOKEN, reviewer=self.c.review_command, request_func=transport)
        response = app.test_client().post("/actuator/rack5-gas_pump/command", json={"value": 1},
                                          headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(response.json["status"], "replaced")
        self.assertEqual(len(transport.calls), 4)
        self.assertFalse(any(c["url"].endswith("gas_pump/command") and c["json"]["value"] == 1 for c in transport.calls))

    def test_a_proxy_plain_block_sends_nothing(self):
        self.publish()
        transport = FakeTransport()
        app = create_app(controller_url=URL, token=TOKEN, reviewer=self.c.review_command, request_func=transport)
        response = app.test_client().post("/actuator/rack5-gas_pump/command", json={"value": 1},
                                          headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(response.json["status"], "blocked")
        self.assertEqual(transport.calls, [])

    def test_c_log_correlates_with_a_request_without_token(self):
        import json
        from safety_adapter import _audit
        self.publish()
        self.c.audit = _audit
        app = create_app(controller_url=URL, token=TOKEN, reviewer=self.c.review_command, request_func=FakeTransport())
        with self.assertLogs("c_safety.review", level="INFO") as logs:
            response = app.test_client().post("/actuator/rack5-gas_pump/command", json={"value": 1},
                                              headers={"Authorization": f"Bearer {TOKEN}"})
        event = json.loads(logs.records[-1].getMessage())
        self.assertEqual(event["request_id"], response.headers["X-Request-ID"])
        self.assertNotIn(TOKEN, logs.records[-1].getMessage())

    def test_unified_demo_has_no_network(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from c_safety.unified_demo import main
        with patch("requests.request", side_effect=AssertionError("No live requests")), redirect_stdout(StringIO()):
            self.assertEqual(main()["status"], "replaced")

    def test_reset_inside_audit_revokes_allow_and_replace_even_with_same_epoch_label(self):
        for replacement in (False, True):
            for epoch in ("run1", "run2"):
                with self.subTest(replacement=replacement, reset_epoch=epoch):
                    self.setUp()
                    self.ready_fallback() if replacement else self.publish()
                    def reset_during_audit(event):
                        self.events.append(event)
                        if event["decision"] in ("allow", "replace"):
                            self.c.reset(epoch)
                    self.c.audit = reset_during_audit
                    result = self.review("gas_pump" if replacement else "alarm")
                    self.assertEqual(result["decision"], "block")
                    self.assertEqual(result["actions"], [])
                    self.assertIn("C_RESET_DURING_REVIEW", result["reason"])
                    self.assertEqual(self.events[-1]["decision"], "block")

    def test_real_concurrent_reset_while_audit_is_blocked(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        entered, resume = Event(), Event()
        self.publish()
        def audit(event):
            if event["decision"] == "allow":
                entered.set()
                if not resume.wait(2):
                    raise TimeoutError("test synchronization failed")
        self.c.audit = audit
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(self.review, "alarm")
            try:
                self.assertTrue(entered.wait(2))
                self.c.reset("run2")
            finally:
                resume.set()
            self.assertIn("C_RESET_DURING_REVIEW", result.result(timeout=2)["reason"])

    def test_audit_delay_revokes_allow_and_replace(self):
        for replacement in (False, True):
            for delay in (.3, 2.1):
                with self.subTest(replacement=replacement, delay=delay):
                    self.setUp()
                    self.ready_fallback() if replacement else self.publish()
                    def slow_audit(event):
                        self.events.append(event)
                        if event["decision"] in ("allow", "replace"):
                            self.now += delay
                    self.c.audit = slow_audit
                    result = self.review("gas_pump" if replacement else "alarm")
                    self.assertEqual(result["decision"], "block")
                    self.assertEqual(result["actions"], [])
                    self.assertIn("STALE" if delay > 2 else "EXPIRED", result["reason"])

    def test_sensor_age_can_expire_before_b_or_decision_deadline(self):
        for replacement in (False, True):
            with self.subTest(replacement=replacement):
                self.setUp()
                for q in self.e.sensors["quality"].values():
                    q["age_seconds"] = 1.9
                self.ready_fallback() if replacement else self.publish()
                def slow_audit(event):
                    if event["decision"] in ("allow", "replace"):
                        self.now += .15
                self.c.audit = slow_audit
                result = self.review("gas_pump" if replacement else "sprinkler")
                self.assertEqual(result["decision"], "block")
                self.assertIn("C_EVIDENCE_EXPIRED", result["reason"])

    def test_actuator_feedback_can_expire_during_audit(self):
        self.e = replace(self.e, actuator_received_at=98.1)
        self.publish()
        def slow_audit(event):
            if event["decision"] == "allow":
                self.now += .15
        self.c.audit = slow_audit
        result = self.review("sprinkler")
        self.assertEqual(result["decision"], "block")
        self.assertIn("C_EVIDENCE_EXPIRED", result["reason"])

    def test_new_b_assessment_during_audit_revokes_old_approval(self):
        self.publish()
        def update_during_audit(event):
            if event["decision"] == "allow":
                self.publish(risk={**self.risk, "proposal_review": "unverifiable"})
        self.c.audit = update_during_audit
        self.assertIn("C_ASSESSMENT_CHANGED", self.review("alarm")["reason"])

    def test_valid_short_audit_can_still_allow_or_replace(self):
        for replacement in (False, True):
            with self.subTest(replacement=replacement):
                self.setUp()
                self.ready_fallback() if replacement else self.publish()
                def quick_audit(event):
                    self.now += .01
                self.c.audit = quick_audit
                self.assertEqual(self.review("gas_pump" if replacement else "alarm")["decision"],
                                 "replace" if replacement else "allow")

    def test_unified_proxy_never_writes_after_audit_invalidates_approval(self):
        for replacement in (False, True):
            with self.subTest(replacement=replacement):
                self.setUp()
                self.ready_fallback() if replacement else self.publish()
                def slow_audit(event):
                    if event["decision"] in ("allow", "replace"):
                        self.now += 3
                self.c.audit = slow_audit
                transport = FakeTransport()
                app = create_app(controller_url=URL, token=TOKEN, reviewer=self.c.review_command, request_func=transport)
                device = "gas_pump" if replacement else "alarm"
                response = app.test_client().post(f"/actuator/rack5-{device}/command", json={"value": 1},
                                                  headers={"Authorization": f"Bearer {TOKEN}"})
                self.assertEqual(response.json["status"], "blocked")
                self.assertEqual(transport.calls, [])


if __name__ == "__main__":
    unittest.main()
