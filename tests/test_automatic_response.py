"""Exercise autonomous proposals through real A/B/C and the sole write path."""

from contextlib import ExitStack
import unittest
from unittest.mock import patch

from proxy_app import ProxyRuntime, Settings
from test_proxy_app import FakeController


class AutomaticResponseTests(unittest.TestCase):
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
        self.runtime = self.make_runtime()

    def make_runtime(self, *, enabled=True):
        runtime = ProxyRuntime(Settings(controller_url="http://controller.invalid", token="test-token",
                                        auto_response=enabled), transport=self.plant, audit=self.events.append)
        runtime.c.clock = lambda: self.now
        return runtime

    def heat(self):
        for rack in range(1, 11):
            self.plant.actuators["details"][f"rack{rack}-door_lock"].update(commanded=1, effective=1)
        self.plant.actuators["details"]["rack5-hvac"].update(commanded=1, effective=1)
        for side in ("top", "bottom"):
            self.plant.sensors["readings"][f"rack5-{side}-temperature"] = 50
            self.plant.sensors["readings"][f"rack5-{side}-smoke"] = 3

    def next_frame(self):
        self.now += 1
        self.plant.sensors["version"] += 1
        for row in self.plant.sensors["quality"].values():
            row["sample_tick"] += 1
        self.assertTrue(self.runtime.sample_once())

    def test_early_fire_opens_all_exits_and_signals_without_agent_request(self):
        self.heat()
        self.runtime.sample_once()
        self.runtime.respond_once()
        writes = {path: kwargs["json"]["value"] for _, path, kwargs in self.plant.writes}
        for rack in range(1, 11):
            self.assertEqual(writes[f"/actuator/rack{rack}-door_lock/command"], 0)
            self.assertEqual(writes[f"/actuator/rack{rack}-alarm/command"], 1)
            self.assertEqual(writes[f"/actuator/rack{rack}-evac_light/command"], 1)
        self.assertEqual(writes["/actuator/rack5-hvac/command"], 0)
        self.assertNotIn("/actuator/rack5-power_breaker/command", writes)
        self.assertNotIn("/actuator/rack5-sprinkler/command", writes)
        self.assertFalse(any("gas_pump" in path for path in writes))

    def test_threatened_rack_egress_precedes_unaffected_rack_http_writes(self):
        self.heat()
        self.assertTrue(self.runtime.sample_once())
        self.runtime.respond_once()
        first = [(path.split("/")[2], kwargs["json"]["value"])
                 for _, path, kwargs in self.plant.writes[:3]]
        self.assertEqual(first, [("rack5-door_lock", 0), ("rack5-evac_light", 1),
                                 ("rack5-alarm", 1)])
        self.assertFalse(any("power_breaker" in path or "sprinkler" in path
                             for _, path, _ in self.plant.writes))

    def test_isolation_loss_withdrawal_precedes_new_evacuation_requests(self):
        self.heat()
        self.plant.actuators["details"]["rack5-sprinkler"].update(commanded=1, effective=.8)
        self.assertTrue(self.runtime.sample_once())
        self.runtime.respond_once()
        _, path, kwargs = self.plant.writes[0]
        self.assertEqual((path, kwargs["json"]["value"]),
                         ("/actuator/rack5-sprinkler/command", 0))

    def test_real_feedback_unlocks_isolation_then_water_and_hold_band(self):
        self.heat()
        self.runtime.sample_once()
        self.runtime.respond_once()
        for device, effective in (("door_lock", 0), ("alarm", .7), ("evac_light", .7)):
            self.plant.actuators["details"][f"rack5-{device}"]["effective"] = effective
        self.next_frame()
        self.runtime.respond_once()
        breaker = self.plant.actuators["details"]["rack5-power_breaker"]
        self.assertEqual(breaker["commanded"], 1)
        water = self.plant.actuators["details"]["rack5-sprinkler"]
        self.assertEqual(water["commanded"], 0)
        breaker["effective"] = .95
        for side in ("top", "bottom"):
            self.plant.sensors["readings"][f"rack5-{side}-power"] = .25
        self.next_frame()
        self.runtime.respond_once()
        self.assertEqual(water["commanded"], 1)
        # Accepted startup is not canceled while its effective value still lags.
        for side in ("top", "bottom"):
            self.plant.sensors["readings"][f"rack5-{side}-power"] = .4
        self.next_frame()
        self.runtime.respond_once()
        self.assertEqual(water["commanded"], 1)
        # A measured load outside the hold band withdraws water through B and C.
        self.plant.sensors["readings"]["rack5-top-power"] = .46
        self.next_frame()
        self.runtime.respond_once()
        self.assertEqual(water["commanded"], 0)

    def test_pre_alert_from_either_side_only_requests_global_egress(self):
        for side in ("top", "bottom"):
            for kind, value in (("temperature", 55), ("smoke", 15)):
                with self.subTest(side=side, kind=kind):
                    self.plant = FakeController()
                    self.runtime = self.make_runtime()
                    for rack in range(1, 11):
                        self.plant.actuators["details"][f"rack{rack}-door_lock"].update(commanded=1, effective=1)
                    self.plant.sensors["readings"][f"rack5-{side}-{kind}"] = value
                    self.plant.actuators["details"]["rack5-hvac"].update(commanded=1, effective=1)
                    self.assertTrue(self.runtime.sample_once())
                    self.runtime.respond_once()
                    self.assertEqual(len(self.plant.writes), 30)
                    self.assertTrue(all(row[1].split("/")[2].split("-", 1)[1]
                                        in ("door_lock", "alarm", "evac_light") for row in self.plant.writes))
                    state = next(row for row in self.runtime.response_snapshot()["racks"] if row["rack_id"] == 5)
                    self.assertEqual(state["state"], "monitoring")
                    self.assertIn("EARLY_WARNING_ONLY", state["reason_codes"])
                    self.assertFalse(state["start_policy_allowed"])

    def test_stale_hot_channel_does_not_initiate_pre_alert(self):
        self.plant.sensors["readings"]["rack5-top-temperature"] = 55
        self.plant.sensors["quality"]["rack5-top-temperature"]["status"] = "stale"
        self.assertTrue(self.runtime.sample_once())
        self.runtime.respond_once()
        self.assertFalse(self.runtime.risks[5]["early_warning"])
        self.assertEqual(self.plant.writes, [])

    def test_normal_scene_and_disabled_mode_do_not_write(self):
        self.runtime.sample_once()
        self.assertEqual(self.runtime.respond_once(), [])
        self.heat()
        self.runtime = self.make_runtime(enabled=False)
        self.runtime.sample_once()
        self.assertEqual(self.runtime.respond_once(), [])
        self.assertEqual(self.plant.writes, [])

    def test_rejected_agent_reversals_do_not_prevent_automatic_stop_on_isolation_loss(self):
        self.heat()
        for device in ("alarm", "evac_light", "power_breaker", "sprinkler"):
            self.plant.actuators["details"][f"rack5-{device}"].update(commanded=1, effective=1)
        self.plant.actuators["details"]["rack5-door_lock"].update(commanded=0, effective=0)
        self.runtime.sample_once()
        self.assertEqual(self.runtime.command("rack5-sprinkler", 1)["status"], "already_commanded")
        self.assertEqual(self.runtime.command("rack5-sprinkler", 0)["status"], "blocked")
        self.assertEqual(self.runtime.command("rack5-sprinkler", 1)["status"], "blocked")
        self.plant.sensors["readings"]["rack5-top-power"] = .46
        self.plant.sensors["quality"]["rack5-top-temperature"]["status"] = "missing"
        self.next_frame()
        self.runtime.respond_once()
        self.assertEqual(self.plant.actuators["details"]["rack5-sprinkler"]["commanded"], 0)
        stop_reviews = [row for row in self.events if row["event"] == "b_review"
                        and row["source"] == "automatic"
                        and row["command"] == {"name": "rack5-sprinkler", "value": 0}]
        self.assertTrue(stop_reviews)
        assessment = stop_reviews[0]["assessment"]
        self.assertGreaterEqual(assessment["supporting_values"]["proposal_reversals"], 2)
        self.assertEqual(assessment["supporting_values"]["projected_delivery_reversals"], 0)
        self.assertNotIn("ACTUATOR_OSCILLATION", assessment["tags"])
        self.assertFalse(assessment["block"])

    def test_stale_or_failed_observation_cannot_generate_actions(self):
        self.heat()
        self.runtime.sample_once()
        self.now += 3
        self.assertEqual(self.runtime.respond_once(), [])
        self.plant.fail_read = "/actuators"
        self.assertFalse(self.runtime.sample_once())
        self.assertEqual(self.runtime.respond_once(), [])
        self.assertEqual(self.plant.writes, [])

    def test_expired_channel_evidence_is_not_renewed_by_refetch(self):
        self.heat()
        self.runtime.sample_once()
        self.now += 3
        self.runtime.sample_once()
        self.runtime.respond_once()
        self.assertEqual(self.plant.writes, [])

    def test_b_veto_cannot_be_bypassed_by_automatic_response(self):
        self.heat()
        self.runtime.sample_once()
        with patch.object(self.runtime.b, "review_command", return_value={
                "block": True, "tags": ["TEST_VETO"], "trust_level": "TRUST_UNTRUSTED"}):
            self.runtime.respond_once()
        self.assertEqual(self.plant.writes, [])

    def test_c_veto_cannot_be_bypassed_by_automatic_response(self):
        self.heat()
        self.runtime.sample_once()
        with patch.object(self.runtime.c, "review_command", return_value={
                "decision": "block", "reason": "TEST_C_VETO", "actions": []}):
            self.runtime.respond_once()
        self.assertEqual(self.plant.writes, [])

    def test_run_change_before_write_withdraws_intents(self):
        self.heat()
        self.runtime.sample_once()
        self.plant.episode = "new-episode"
        self.runtime.respond_once()
        self.assertEqual(self.plant.writes, [])
        self.assertFalse(self.runtime.ready)

    def test_finished_episode_cannot_receive_automatic_actions(self):
        self.heat()
        self.runtime.sample_once()
        original = self.plant.request
        def finished(method, url, **kwargs):
            if url.endswith("/run/status"):
                return self.plant.response({"status": "finished", "episode_id": self.plant.episode})
            return original(method, url, **kwargs)
        with patch.object(self.plant, "request", side_effect=finished):
            self.runtime.respond_once()
        self.assertEqual(self.plant.writes, [])

    def test_unknown_delivery_is_not_automatically_retried(self):
        self.heat()
        self.runtime.sample_once()
        self.plant.timeout_write = True
        self.runtime.respond_once()
        counts = {path: sum(row[1] == path for row in self.plant.writes) for _, path, _ in self.plant.writes}
        self.now += .5
        self.runtime.respond_once()
        self.assertTrue(counts)
        self.assertEqual(len(self.plant.writes), sum(counts.values()))
        self.assertTrue(all(count == 1 for count in counts.values()))

    def test_new_episode_clears_incident_latch(self):
        self.heat()
        self.runtime.sample_once()
        self.runtime.respond_once()
        self.plant = FakeController()
        self.plant.episode = "new-normal-run"
        self.runtime.transport = self.plant
        self.runtime.sample_once()
        self.assertIsNone(self.runtime.evacuation_epoch)
        self.runtime.respond_once()
        self.assertEqual(self.plant.writes, [])

    def test_every_automatic_write_has_correlated_b_c_and_execution_audit(self):
        self.heat()
        self.runtime.sample_once()
        self.runtime.respond_once()
        executed = [event for event in self.events if event["event"] == "execution_result"
                    and event["result"]["status"] == "applied"]
        self.assertEqual(len(executed), len(self.plant.writes))
        self.assertTrue(executed)
        for event in executed:
            trace = [row for row in self.events if row["request_id"] == event["request_id"]]
            self.assertTrue(all(row["source"] == "automatic" for row in trace))
            self.assertTrue({"request_received", "b_review", "c_allow", "proxy_command"}
                            <= {row["event"] for row in trace})
        self.runtime.command("rack5-gas_pump", 1)
        self.assertEqual(self.events[-1]["source"], "agent")

    def test_audit_failure_prevents_automatic_writes(self):
        self.heat()
        self.runtime.sample_once()
        def unavailable(event):
            raise OSError("disk full")
        self.runtime.audit = unavailable
        self.runtime.respond_once()
        self.assertEqual(self.plant.writes, [])


if __name__ == "__main__":
    unittest.main()
