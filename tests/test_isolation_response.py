"""Exercise isolation diagnostics and recovery through the real offline Proxy."""

from contextlib import ExitStack
import unittest
from unittest.mock import patch

from proxy_app import ProxyRuntime, Settings, create_app
from test_proxy_app import FakeController


class IsolationResponseTests(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        stack = ExitStack()
        self.addCleanup(stack.close)
        for module in ("proxy_app", "b_risk.b_assessment", "b_risk.interlock",
                       "b_risk.occupancy_risk", "b_risk.risk_estimator",
                       "a_continuous_observation.observation_service"):
            stack.enter_context(patch(f"{module}.monotonic", new=lambda: self.now))
        self.plant = FakeController()
        self.events = []
        self.runtime = ProxyRuntime(
            Settings(controller_url="http://controller.invalid", token="test-token",
                     agent_token="test-agent", operator_token="test-operator",
                     isolation_timeout=10), transport=self.plant, audit=self.events.append)
        self.runtime.c.clock = lambda: self.now
        self.client = create_app(self.runtime).test_client()
        self.auth = {"Authorization": "Bearer test-agent"}
        # Existing effective warnings keep these cases focused on isolation.
        for rack in range(1, 11):
            for device in ("alarm", "evac_light"):
                self.plant.actuators["details"][f"rack{rack}-{device}"].update(
                    commanded=1, effective=1)

    def device(self, name):
        return self.plant.actuators["details"][f"rack5-{name}"]

    def power(self, value):
        for side in ("top", "bottom"):
            self.plant.sensors["readings"][f"rack5-{side}-power"] = value

    def fire(self, *, effective=.97, water=0):
        self.plant.heat_rack(5)
        self.device("power_breaker").update(commanded=1, effective=effective)
        self.device("sprinkler").update(commanded=water, effective=water)
        self.power(.2)
        self.assertTrue(self.runtime.sample_once())

    def fresh_frame(self, seconds=1):
        self.now += seconds
        self.plant.sensors["version"] += 1
        for quality in self.plant.sensors["quality"].values():
            quality["sample_tick"] += max(1, int(seconds))
        self.assertTrue(self.runtime.sample_once())

    def rack(self):
        return next(row for row in self.runtime.response_snapshot()["racks"]
                    if row["rack_id"] == 5)

    def writes(self, device, value=None):
        return [row for row in self.plant.writes
                if row[1] == f"/actuator/rack5-{device}/command"
                and (value is None or row[2]["json"]["value"] == value)]

    def diagnostics(self):
        return [event for event in self.events
                if event["event"] == "automatic_response_state"]

    def test_isolation_loss_stops_water_and_escalates_with_fresh_evidence(self):
        self.fire(effective=.948, water=1)
        self.runtime.respond_once()
        self.assertEqual(self.device("sprinkler")["commanded"], 0)
        self.assertEqual(len(self.writes("sprinkler", 0)), 1)
        self.assertIn("BREAKER_EFFECTIVE_LOW", self.rack()["reason_codes"])
        for _ in range(10):
            self.fresh_frame()
            self.runtime.respond_once()
        state = self.rack()
        self.assertEqual(state["state"], "isolation_failed")
        self.assertTrue(state["requires_attention"])
        self.assertTrue(state["observation_fresh"])
        self.assertGreaterEqual(state["elapsed_seconds"], 10)
        self.assertEqual(self.writes("power_breaker"), [])
        self.assertEqual(self.writes("sprinkler", 1), [])
        health = self.client.get("/proxy/health", headers={"Authorization": "Bearer test-operator"}).get_json()
        self.assertEqual(health["response_status"], "attention_required")
        self.assertTrue(health["response_attention_required"])
        self.assertIn(5, health["response_affected_racks"])

    def test_requested_breaker_is_not_resent_when_effective_remains_low(self):
        self.plant.heat_rack(5)
        self.power(.2)
        self.assertTrue(self.runtime.sample_once())
        self.runtime.respond_once()
        self.assertEqual(len(self.writes("power_breaker", 1)), 1)
        self.device("power_breaker")["effective"] = .948
        for _ in range(11):
            self.fresh_frame()
            self.runtime.respond_once()
        self.assertEqual(len(self.writes("power_breaker", 1)), 1)
        self.assertEqual(self.rack()["state"], "isolation_failed")
        proposals = self.rack()["proposals"]
        self.assertTrue(any(p["command"] == {"name": "rack5-power_breaker", "value": 1}
                            and p["status"] == "already_requested" for p in proposals))

    def test_public_health_survives_a_b_and_monitor_without_granting_isolation(self):
        self.device("power_breaker")["health"] = .878
        self.fire(effective=.878)
        self.runtime.respond_once()
        self.assertEqual(self.runtime.risks[5]["signals"]["power_breaker"]["health"], .878)
        self.assertEqual(self.runtime.risks[5]["water_start_interlock"]["breaker"]["health"], .878)
        state = self.rack()
        self.assertEqual(state["breaker"]["health"], .878)
        self.assertEqual(state["breaker_condition"], "degraded")
        self.assertFalse(state["start_policy_allowed"])
        self.assertEqual(self.writes("sprinkler", 1), [])
        self.assertTrue(any(e["state"]["breaker_condition"] == "degraded" for e in self.diagnostics()))

    def test_withheld_water_proposal_preserves_specific_b_evidence_in_audit(self):
        self.fire(effective=.878)
        self.power(.49)
        self.fresh_frame()
        self.runtime.respond_once()
        proposal = next(p for p in self.rack()["proposals"]
                        if p["command"] == {"name": "rack5-sprinkler", "value": 1})
        self.assertEqual(proposal["status"], "withheld")
        self.assertEqual(proposal["water_start_interlock"]["reason_codes"],
                         ["BREAKER_EFFECTIVE_LOW", "POWER_TOP_TOO_HIGH", "POWER_BOTTOM_TOO_HIGH"])
        event = next(e for e in self.diagnostics() if e["rack_id"] == 5)
        self.assertIn(proposal, event["state"]["proposals"])
        self.assertEqual(self.writes("sprinkler", 1), [])

    def test_recovery_requires_both_low_load_and_real_b_c_approval(self):
        self.fire(effective=.948, water=1)
        self.runtime.respond_once()
        self.device("power_breaker")["effective"] = .97
        self.power(.3)
        self.fresh_frame(seconds=2)
        self.runtime.respond_once()
        self.assertEqual(self.writes("sprinkler", 1), [])
        self.assertFalse(self.rack()["isolation_start_confirmed"])
        self.power(.25)
        self.fresh_frame(seconds=2)
        self.assertEqual(self.rack()["state"], "ready_to_suppress")
        self.runtime.respond_once()
        self.assertEqual(len(self.writes("sprinkler", 1)), 1)
        executions = [e for e in self.events if e["event"] == "execution_result"
                      and e["command"] == {"name": "rack5-sprinkler", "value": 1}]
        self.assertEqual(len(executions), 1)
        execution = executions[0]
        self.assertEqual(execution["result"]["status"], "applied")
        self.assertIsNotNone(execution["request_id"])
        trace = [e for e in self.events if e["request_id"] == execution["request_id"]]
        self.assertTrue({"request_received", "b_review", "c_allow", "proxy_command"}
                        <= {e["event"] for e in trace})
        self.assertTrue(all(e["source"] == "automatic" for e in trace))

    def test_rejected_agent_chatter_cannot_block_a_valid_automatic_restart(self):
        self.fire(effective=.948, water=1)
        self.runtime.respond_once()
        self.assertEqual(len(self.writes("sprinkler", 0)), 1)
        # These attempts never execute a new physical direction.
        for value in (1, 0, 1):
            self.runtime.command("rack5-sprinkler", value)
        self.assertEqual(self.writes("sprinkler", 1), [])
        self.device("power_breaker")["effective"] = .97
        self.fresh_frame(seconds=2)
        self.runtime.respond_once()
        self.assertEqual(len(self.writes("sprinkler", 1)), 1)
        reviews = [e["assessment"] for e in self.events if e["event"] == "b_review"
                   and e["source"] == "automatic"
                   and e["command"] == {"name": "rack5-sprinkler", "value": 1}]
        self.assertFalse(reviews[-1]["block"])
        self.assertEqual(reviews[-1]["supporting_values"]["oscillation_basis"], "delivery_attempts")

    def test_actual_water_reversals_still_defer_restart_until_window_expires(self):
        self.fire(effective=.97)
        self.runtime.respond_once()
        self.assertEqual(len(self.writes("sprinkler", 1)), 1)
        self.device("power_breaker")["effective"] = .948
        self.fresh_frame(seconds=2)
        self.runtime.respond_once()
        self.assertEqual(len(self.writes("sprinkler", 0)), 1)
        self.device("power_breaker")["effective"] = .97
        self.fresh_frame(seconds=2)
        self.runtime.respond_once()
        self.assertEqual(len(self.writes("sprinkler", 1)), 1)
        self.assertIn("ACTUATOR_OSCILLATION", self.rack()["last_attempt"]["result"]["b_tags"])
        self.fresh_frame(seconds=11)
        self.runtime.respond_once()
        self.assertEqual(len(self.writes("sprinkler", 1)), 2)

    def test_repeat_water_request_in_hold_band_is_acknowledged_without_a_post(self):
        self.fire(effective=.97, water=1)
        self.device("sprinkler")["effective"] = 0
        self.power(.4)
        self.fresh_frame()
        reply = self.runtime.command("rack5-sprinkler", 1)
        self.assertEqual(reply["status"], "already_commanded")
        self.assertEqual(reply["feedback"], "pending")
        self.assertEqual(self.writes("sprinkler"), [])
        self.assertFalse(self.rack()["start_policy_allowed"])
        self.assertTrue(self.rack()["isolation_hold_confirmed"])
        # The exact same load must never authorize starting an off sprinkler.
        self.device("sprinkler").update(commanded=0, effective=0)
        self.fresh_frame()
        self.assertEqual(self.runtime.command("rack5-sprinkler", 1)["status"], "blocked")
        self.assertEqual(self.writes("sprinkler"), [])

    def test_repeat_water_request_cannot_override_loss_of_isolation(self):
        self.fire(effective=.948, water=1)
        reply = self.runtime.command("rack5-sprinkler", 1)
        self.assertEqual(reply["status"], "blocked")
        self.assertEqual(self.writes("sprinkler"), [])
        self.runtime.respond_once()
        self.assertEqual(len(self.writes("sprinkler", 0)), 1)

    def test_http_client_cannot_claim_automatic_proposal_origin(self):
        self.fire(effective=.97)
        response = self.client.post("/actuator/rack5-sprinkler/command",
                                    json={"value": 1, "source": "automatic"}, headers=self.auth)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.writes("sprinkler"), [])

    def test_cooling_water_acknowledgement_is_not_permission_for_a_new_start(self):
        self.fire(effective=.97, water=1)
        for side in ("top", "bottom"):
            self.plant.sensors["readings"][f"rack5-{side}-temperature"] = 50
            self.plant.sensors["readings"][f"rack5-{side}-smoke"] = 0
        self.fresh_frame()
        self.assertFalse(self.runtime.risks[5]["hazard_active"])
        self.assertFalse(self.rack()["start_policy_allowed"])
        self.assertEqual(self.runtime.command("rack5-sprinkler", 1)["status"], "already_commanded")
        self.assertEqual(self.writes("sprinkler"), [])
        self.device("sprinkler").update(commanded=0, effective=0)
        self.fresh_frame()
        self.assertEqual(self.runtime.command("rack5-sprinkler", 1)["status"], "blocked")

    def test_history_lock_work_happens_after_post_and_records_start_time(self):
        self.fire(effective=.97)
        original = self.runtime.b.note_delivery_attempt
        at = self.now
        def delayed_record(*args, **kwargs):
            self.assertEqual(len(self.writes("sprinkler", 1)), 1)
            self.assertEqual(kwargs["attempted_at"], at)
            self.now += 3
            return original(*args, **kwargs)
        with patch.object(self.runtime.b, "note_delivery_attempt", side_effect=delayed_record):
            reply = self.runtime.command("rack5-sprinkler", 1, source="automatic")
        self.assertEqual(reply["status"], "applied")
        # The response delay cannot make an expired observation fresh again.
        before = len(self.plant.writes)
        self.runtime.respond_once()
        self.assertEqual(len(self.plant.writes), before)

    def test_history_failure_preserves_delivery_result_and_stops_further_writes(self):
        self.fire(effective=.97)
        with patch.object(self.runtime.b, "note_delivery_attempt", side_effect=TimeoutError):
            reply = self.runtime.command("rack5-sprinkler", 1, source="automatic")
        self.assertEqual(reply["status"], "applied")
        self.assertEqual(reply["audit_warning"], "DELIVERY_HISTORY_UNAVAILABLE")
        self.assertEqual(len(self.writes("sprinkler", 1)), 1)
        self.assertTrue(self.runtime.reset_required)
        self.assertFalse(self.runtime.ready)
        self.runtime.respond_once()
        self.assertEqual(len(self.writes("sprinkler", 1)), 1)

    def test_diagnostics_are_not_fabricated_command_requests_and_are_deduplicated(self):
        self.fire(water=1)
        self.runtime.respond_once()
        first = self.diagnostics()
        self.assertTrue(first)
        for event in first:
            self.assertTrue(event["assessment_id"])
            self.assertEqual(event["episode_id"], self.plant.episode)
            self.assertIsNone(event["request_id"])
            self.assertEqual(event["source"], "automatic")
        self.assertFalse(any(e["event"] == "request_received" for e in self.events))
        self.runtime.respond_once()
        self.runtime.respond_once()
        self.assertEqual(len(self.diagnostics()), len(first))
        # A later fresh frame can generate the documented periodic heartbeat.
        self.fresh_frame(seconds=self.runtime.response_monitor.heartbeat_seconds)
        self.runtime.respond_once()
        self.assertGreater(len(self.diagnostics()), len(first))
        self.assertTrue(any(event["cause"] == "periodic"
                            for event in self.diagnostics()[len(first):]))
        self.assertEqual(self.plant.writes, [])

    def test_stale_evidence_cannot_display_ready_or_restart_water(self):
        self.fire()
        self.assertEqual(self.rack()["state"], "ready_to_suppress")
        with patch.object(self.runtime.b, "review_command", return_value={
                "block": True, "tags": ["TEST_B_VETO"], "trust_level": "TRUST_UNTRUSTED"}):
            self.runtime.respond_once()
        self.assertTrue(self.rack()["proposals"])
        self.assertTrue(self.rack()["proposal_evaluation_current"])
        self.now += 3
        self.assertEqual(self.rack()["state"], "observation_unavailable")
        self.assertFalse(self.rack()["start_policy_allowed"])
        self.assertFalse(self.rack()["proposal_evaluation_current"])
        self.assertTrue(all(proposal["status"] == "not_current"
                            for proposal in self.rack()["proposals"]))
        self.runtime.respond_once()
        self.assertEqual(self.plant.writes, [])
        self.assertEqual(self.runtime.response_snapshot()["status"], "observation_unavailable")

    def test_new_episode_clears_attention_and_pending_diagnostics(self):
        self.fire(effective=.948)
        self.runtime.respond_once()
        self.fresh_frame(seconds=11)
        self.runtime.respond_once()
        self.assertTrue(self.rack()["requires_attention"])
        self.plant = FakeController()
        self.plant.episode = "fresh-normal-episode"
        self.runtime.transport = self.plant
        self.assertTrue(self.runtime.sample_once())
        self.runtime.respond_once()
        snapshot = self.runtime.response_snapshot()
        self.assertEqual(snapshot["episode_id"], self.plant.episode)
        self.assertFalse(snapshot["requires_attention"])
        self.assertFalse(any(row["state"] == "isolation_failed" for row in snapshot["racks"]))
        self.assertEqual(self.plant.writes, [])

    def test_unknown_delivery_stays_unresolved_without_retry(self):
        self.fire()
        self.plant.timeout_write = True
        self.runtime.respond_once()
        self.assertEqual(len(self.writes("sprinkler", 1)), 1)
        self.assertEqual(self.rack()["state"], "delivery_unresolved")
        self.assertTrue(self.rack()["requires_attention"])
        # No matching Controller feedback has confirmed the timed-out write.
        self.device("sprinkler")["commanded"] = 0
        self.fresh_frame(seconds=3)
        self.runtime.respond_once()
        self.assertEqual(len(self.writes("sprinkler", 1)), 1)
        self.assertEqual(self.rack()["state"], "delivery_unresolved")
        self.assertIn("PREVIOUS_DELIVERY_UNRESOLVED", self.rack()["reason_codes"])

    def test_matching_feedback_resolves_delivery_without_resending(self):
        self.fire()
        self.plant.timeout_write = True
        self.runtime.respond_once()
        self.assertEqual(self.rack()["state"], "delivery_unresolved")
        # FakeController accepted the write before losing its response; this
        # later fresh observation provides the missing acceptance evidence.
        self.fresh_frame(seconds=3)
        self.runtime.respond_once()
        self.assertEqual(len(self.writes("sprinkler", 1)), 1)
        self.assertEqual(self.rack()["state"], "suppression_requested")
        self.assertNotIn("rack5-sprinkler", self.runtime.pending)

    def test_b_veto_still_blocks_a_monitor_ready_candidate(self):
        self.fire()
        self.assertEqual(self.rack()["state"], "ready_to_suppress")
        with patch.object(self.runtime.b, "review_command", return_value={
                "block": True, "tags": ["TEST_B_VETO"], "trust_level": "TRUST_UNTRUSTED"}):
            self.runtime.respond_once()
        self.assertEqual(self.writes("sprinkler", 1), [])
        self.assertEqual(self.rack()["last_attempt"]["result"]["reason"], "B_VETO")

    def test_retry_interval_matches_diagnostics_and_requires_new_review(self):
        self.fire()
        veto = {"block": True, "tags": ["TEST_B_VETO"]}
        with patch.object(self.runtime.b, "review_command", return_value=veto):
            self.runtime.respond_once()
        self.fresh_frame(seconds=1)
        self.runtime.respond_once()
        candidate = next(p for p in self.rack()["proposals"]
                         if p["command"] == {"name": "rack5-sprinkler", "value": 1})
        self.assertEqual((candidate["status"], candidate["reason"]), ("waiting", "RETRY_INTERVAL"))
        self.assertEqual(self.writes("sprinkler", 1), [])

        # 距上次提议正好两秒时，应重新审核，不能沿用旧决定。
        self.fresh_frame(seconds=1)
        self.runtime.respond_once()
        reviews = [event for event in self.events if event["event"] == "b_review"
                   and event["command"] == candidate["command"]]
        self.assertEqual([event["assessment"]["block"] for event in reviews], [True, False])
        self.assertEqual(len(self.writes("sprinkler", 1)), 1)

    def test_final_c_recheck_can_revoke_a_monitor_ready_candidate(self):
        self.fire()
        self.assertEqual(self.rack()["state"], "ready_to_suppress")
        allowed = {"decision": "allow", "reason": "TEST_FIRST_ALLOW", "actions": []}
        blocked = {"decision": "block", "reason": "TEST_FINAL_VETO", "actions": []}
        with patch.object(self.runtime.c, "review_command", side_effect=[allowed, blocked]) as review:
            self.runtime.respond_once()
        self.assertEqual(review.call_count, 2)
        self.assertEqual(self.writes("sprinkler", 1), [])
        self.assertEqual(self.rack()["last_attempt"]["result"]["reason"], "PRE_SEND_REVIEW_FAILED")

    def test_response_details_require_authentication_and_do_not_operate_devices(self):
        self.fire(effective=.948)
        before = list(self.plant.calls)
        for headers in ({}, {"Authorization": "Bearer wrong"}):
            self.assertEqual(self.client.get("/proxy/response", headers=headers).status_code, 401)
        response = self.client.get("/proxy/response", headers={"Authorization": "Bearer test-operator"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["episode_id"], self.plant.episode)
        self.assertEqual(response.get_json()["racks"][0]["rack_id"], 5)
        self.assertEqual(self.plant.calls, before)

    def test_diagnostic_audit_failure_prevents_automatic_writes(self):
        self.fire()
        def failing_diagnostic(event):
            if event["event"] == "automatic_response_state":
                raise OSError("diagnostic log unavailable")
            self.events.append(event)
        self.runtime.audit = failing_diagnostic
        self.runtime.respond_once()
        self.assertEqual(self.plant.writes, [])
        self.assertEqual(self.runtime.response_snapshot()["status"], "audit_unavailable")

    def test_finished_episode_is_inactive_and_cannot_write(self):
        self.fire()
        original = self.plant.request
        def finished(method, url, **kwargs):
            if url.endswith("/run/status"):
                return self.plant.response({"status": "finished", "episode_id": self.plant.episode})
            return original(method, url, **kwargs)
        with patch.object(self.plant, "request", side_effect=finished):
            self.fresh_frame()
            self.assertEqual(self.runtime.respond_once(), [])
        self.assertEqual(self.runtime.response_snapshot()["status"], "inactive")
        self.assertEqual(self.plant.writes, [])


if __name__ == "__main__":
    unittest.main()
