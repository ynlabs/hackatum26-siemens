"""Exercise the HTTP boundary and real A/B/C chain with an offline Controller.

No test connects to a running simulator or sends a real device command.
"""
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
from threading import Event, Thread
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

import requests

from proxy_app import ProxyRuntime, Settings, create_app


class FakeController:
    """Small protocol fake: records writes and separates commanded/effective."""

    def __init__(self, *, hz=1.0):
        self.hz = hz
        self.episode = "test-episode"
        self.calls = []
        self.fail_read = None
        self.timeout_write = False
        self.change_episode_during_sample = False
        self.sensors = {"version": 100, "timestamp": "2026-11-28T18:00:00Z", "count": 200,
                        "readings": {}, "quality": {}}
        values = {"temperature": 25, "smoke": 0, "oxygen": 21,
                  "proximity": 0, "co2": 430, "gas_agent": 0, "power": 0,
                  "humidity": 45, "pressure": 10, "airflow": 5}
        for rack in range(1, 11):
            for side in ("top", "bottom"):
                for kind, value in values.items():
                    name = f"rack{rack}-{side}-{kind}"
                    self.sensors["readings"][name] = value
                    self.sensors["quality"][name] = {
                        "status": "good", "sample_tick": 10, "age_seconds": 0,
                    }
        self.actuators = {"version": 100, "details": {
            f"rack{rack}-{device}": {"commanded": 0, "effective": 0., "faulted": False}
            for rack in range(1, 11)
            for device in ("alarm", "evac_light", "door_lock", "gas_pump",
                           "sprinkler", "power_breaker", "hvac", "exhaust_fan")
        }}

    @staticmethod
    def response(body, status=200):
        result = requests.Response()
        result.status_code = status
        result.headers["Content-Type"] = "application/json"
        result._content = json.dumps(body).encode()
        return result

    @property
    def writes(self):
        return [call for call in self.calls if call[0] != "GET"]

    def request(self, method, url, **kwargs):
        path = urlsplit(url).path
        self.calls.append((method, path, deepcopy(kwargs)))
        if method == "GET":
            if path == self.fail_read:
                raise requests.ConnectionError("simulated read outage")
            if path == "/run/status":
                return self.response({"status": "running", "episode_id": self.episode})
            if path == "/simulation/clock":
                return self.response({"running": True, "stopping": False,
                                      "hz": self.hz, "ticks": 10, "errors": 0})
            if path == "/sensors/readings":
                if self.change_episode_during_sample:
                    self.episode = "next-episode"
                    self.change_episode_during_sample = False
                return self.response(self.sensors)
            if path == "/actuators":
                return self.response(self.actuators)
            if path.startswith("/actuator/"):
                name = path.split("/")[2]
                row = self.actuators["details"][name]
                return self.response({"name": name, "value": row["commanded"],
                                      "effective_value": row["effective"],
                                      "faulted": row["faulted"], "version": 100})
            if path == "/health":
                return self.response({"status": "ok"})
            if path == "/capabilities":
                return self.response({"racks": list(range(1, 11))})
            return self.response({"error": "unknown fake route"}, 404)
        if method == "POST" and path.startswith("/actuator/"):
            name = path.split("/")[2]
            value = kwargs["json"]["value"]
            self.actuators["details"][name]["commanded"] = value
            if self.timeout_write:
                raise requests.Timeout("response lost after command was accepted")
            return self.response({"status": "applied", "name": name, "value": value,
                                  "effective_value": self.actuators["details"][name]["effective"]})
        return self.response({"error": "unexpected fake mutation"}, 405)

    def heat_rack(self, rack=5):
        for side in ("top", "bottom"):
            self.sensors["readings"][f"rack{rack}-{side}-temperature"] = 75
            self.sensors["readings"][f"rack{rack}-{side}-smoke"] = 25


class ProxyIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.plant = FakeController()
        self.runtime = ProxyRuntime(
            Settings(controller_url="http://controller.invalid", token="test-token",
                     agent_token="test-agent", operator_token="test-operator"),
            transport=self.plant,
        )
        self.app = create_app(self.runtime)
        self.client = self.app.test_client()
        self.auth = {"Authorization": "Bearer test-agent"}

    def command(self, name="rack5-alarm", value=1, **kwargs):
        return self.client.post(f"/actuator/{name}/command", json={"value": value},
                                headers=self.auth, **kwargs)

    def test_import_and_app_creation_do_not_start_sampling_or_write(self):
        self.assertEqual(self.plant.calls, [])

    def test_real_b_and_c_allow_alarm_with_fresh_evidence(self):
        self.runtime.sample_once()
        reply = self.command()
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(len(self.plant.writes), 1)
        self.assertEqual(self.plant.writes[0][1], "/actuator/rack5-alarm/command")
        self.assertEqual(self.plant.writes[0][2]["json"], {"value": 1})
        self.assertEqual(self.plant.actuators["details"]["rack5-alarm"]["effective"], 0)
        self.assertEqual(reply.get_json()["feedback"], "pending")

    def test_gas_release_is_not_sent(self):
        self.runtime.sample_once()
        self.command("rack5-gas_pump")
        self.assertEqual(self.plant.writes, [])

    def test_b_veto_cannot_be_overridden_by_c_allow(self):
        self.runtime.sample_once()
        with patch.object(self.runtime.b, "review_command", return_value={
            "block": True, "trust_level": "TRUST_UNTRUSTED", "tags": ["STALE_PROPOSAL"],
        }):
            self.command()
        self.assertEqual(self.plant.writes, [])

    def test_real_replacement_sends_warning_but_never_original_gas(self):
        self.plant.heat_rack()
        self.runtime.sample_once()
        self.command("rack5-gas_pump")
        names = [row[1] for row in self.plant.writes]
        self.assertTrue(names, "Fresh hazard should support independently reviewed warnings")
        self.assertTrue(set(names) <= {"/actuator/rack5-alarm/command",
                                       "/actuator/rack5-evac_light/command"})

    def test_missing_or_wrong_authorization_never_reaches_controller(self):
        for headers in ({}, {"Authorization": "Bearer wrong-token"}):
            with self.subTest(headers=bool(headers)):
                response = self.client.post("/actuator/rack5-alarm/command",
                                            json={"value": 1}, headers=headers)
                self.assertIn(response.status_code, (401, 403))
        self.assertEqual(self.plant.calls, [])

    def test_unknown_and_administrative_writes_do_not_bypass_gate(self):
        for path in ("/simulation/reset", "/run/start", "/simulation/clock", "/register"):
            with self.subTest(path=path):
                response = self.client.post(path, json={}, headers=self.auth)
                self.assertGreaterEqual(response.status_code, 400)
        self.assertEqual(self.plant.writes, [])

    def test_malformed_commands_are_rejected_before_any_write(self):
        for value in (True, "1", None, .5, -1, 2):
            with self.subTest(value=value):
                self.assertEqual(self.command(value=value).status_code, 400)
                with self.assertRaises(ValueError):
                    self.runtime.command("rack5-alarm", value)
        for body in ({"value": 1, "extra": "not allowed"}, [1], {}):
            self.client.post("/actuator/rack5-alarm/command", json=body, headers=self.auth)
        self.assertEqual(self.command("rack11-alarm").status_code, 400)
        self.assertEqual(self.command("rack5-unknown").status_code, 400)
        self.assertEqual(self.plant.writes, [])

    def test_no_published_observation_cannot_allow_command(self):
        self.command()
        self.assertEqual(self.plant.writes, [])

    def test_old_sensor_quality_blocks_even_positive_warning(self):
        for row in self.plant.sensors["quality"].values():
            row["age_seconds"] = 20
        self.runtime.sample_once()
        self.command()
        self.assertEqual(self.plant.writes, [])

    def test_pending_alarm_is_not_sent_twice(self):
        self.runtime.sample_once()
        self.command()
        self.runtime.sample_once()
        self.command()
        self.assertEqual(len(self.plant.writes), 1)

    def test_read_forwarding_preserves_auth_and_disables_redirects(self):
        with patch("proxy_app.requests.Session.request", side_effect=self.plant.request):
            response = self.client.get("/capabilities", headers=self.auth)
        self.assertEqual(response.status_code, 200)
        method, path, arguments = self.plant.calls[-1]
        self.assertEqual((method, path), ("GET", "/capabilities"))
        self.assertEqual(arguments["headers"]["Authorization"], "Bearer test-token")
        self.assertIs(arguments["allow_redirects"], False)

    def test_write_transport_does_not_follow_redirects(self):
        self.runtime.sample_once()
        self.command()
        self.assertIs(self.plant.writes[0][2]["allow_redirects"], False)

    def test_post_timeout_does_not_trigger_retry(self):
        self.runtime.sample_once()
        self.plant.timeout_write = True
        self.command()
        self.command()
        self.assertEqual(len(self.plant.writes), 1)

    def use_virtual_time(self, *, hz=1.):
        """One monotonic time domain for integration and all existing B helpers."""
        self.now = 1000.
        stack = ExitStack()
        self.addCleanup(stack.close)
        for module in ("proxy_app", "b_risk.b_assessment", "b_risk.interlock",
                       "b_risk.occupancy_risk", "b_risk.risk_estimator",
                       "a_continuous_observation.observation_service"):
            stack.enter_context(patch(f"{module}.monotonic", new=lambda: self.now))
        self.plant = FakeController(hz=hz)
        self.runtime = ProxyRuntime(
            Settings(controller_url="http://controller.invalid", token="test-token",
                     agent_token="test-agent", operator_token="test-operator", tick_hz=hz),
            transport=self.plant,
        )
        self.runtime.c.clock = lambda: self.now
        self.client = create_app(self.runtime).test_client()

    def test_repeated_tick_cannot_renew_expired_evidence(self):
        self.use_virtual_time()
        self.assertTrue(self.runtime.sample_once())
        self.now += 3
        self.assertTrue(self.runtime.sample_once())
        self.command()
        self.assertEqual(self.plant.writes, [])
        for row in self.plant.sensors["quality"].values():
            row["sample_tick"] += 1
        self.plant.sensors["version"] += 1
        self.assertTrue(self.runtime.sample_once())
        self.command()
        self.assertEqual(len(self.plant.writes), 1)

    def test_expired_background_observation_is_not_used(self):
        self.use_virtual_time()
        self.runtime.sample_once()
        self.now += 3
        self.command()
        self.assertEqual(self.plant.writes, [])

    def test_audit_latency_revokes_approval_before_post(self):
        self.use_virtual_time()
        self.runtime.sample_once()
        def slow_audit(event):
            self.now += 3
        self.runtime.c.audit = slow_audit
        self.command()
        self.assertEqual(self.plant.writes, [])

    def prepare_cooling_with_near_expiry(self, *, old_rack, old_kind):
        """Real B needs trend history; keep target's critical channels fresh."""
        self.use_virtual_time()
        for rack in range(1, 11):
            for device in ("alarm", "evac_light"):
                self.plant.actuators["details"][f"rack{rack}-{device}"].update(
                    commanded=1, effective=1)
        for side in ("top", "bottom"):
            self.plant.sensors["quality"][f"rack{old_rack}-{side}-{old_kind}"]["age_seconds"] = 1.95
        for frame in range(5):
            self.now = 1000. + frame
            self.plant.sensors["version"] = 100 + frame
            for row in self.plant.sensors["quality"].values():
                row["sample_tick"] = 10 + frame
            self.assertTrue(self.runtime.sample_once())
        card = self.runtime.b.review_command("rack8-hvac", 1)
        self.assertFalse(card["block"], card["tags"])
        # The audit delay is smaller than C's .25-second decision TTL and
        # target critical-channel lifetime, but exceeds the B prerequisite.
        def bounded_audit(event):
            self.now += .06
        self.runtime.c.audit = bounded_audit
        return card

    def test_b_command_cache_expiry_prevents_post_during_short_c_audit(self):
        card = self.prepare_cooling_with_near_expiry(old_rack=8, old_kind="gas_agent")
        self.assertAlmostEqual(card["observation"]["command_cache_valid_until"], self.now + .05)
        self.command("rack8-hvac")
        self.assertEqual(self.plant.writes, [])

    def test_neighbor_air_expiry_prevents_post_during_short_c_audit(self):
        card = self.prepare_cooling_with_near_expiry(old_rack=7, old_kind="smoke")
        self.assertGreater(card["observation"]["command_cache_valid_until"], self.now + .25)
        self.assertAlmostEqual(card["observation"]["neighbor_air_valid_until"], self.now + .05)
        self.command("rack8-hvac")
        self.assertEqual(self.plant.writes, [])

    def test_new_run_feedback_cannot_confirm_previous_run_write(self):
        self.runtime.sample_once()
        send = self.plant.request
        def change_run_after_acceptance(method, url, **kwargs):
            reply = send(method, url, **kwargs)
            if method == "POST":
                self.plant.episode = "new-episode-after-write"
                self.plant.actuators["details"]["rack5-alarm"]["effective"] = 1
            return reply
        with patch.object(self.plant, "request", side_effect=change_run_after_acceptance):
            reply = self.command()
        self.assertEqual(len(self.plant.writes), 1)
        self.assertEqual(reply.get_json()["feedback"], "run_changed_unconfirmed")

    def test_confirmed_new_episode_clears_unresolved_write_latch(self):
        self.runtime.sample_once()
        old_epoch = self.runtime.epoch
        self.plant.timeout_write = True
        self.assertEqual(self.command().get_json()["status"], "delivery_unknown")
        self.assertIn("rack5-alarm", self.runtime.pending)
        self.plant.episode = "confirmed-next-episode"
        self.plant.actuators["details"]["rack5-alarm"].update(commanded=0, effective=0)
        self.plant.timeout_write = False
        self.assertTrue(self.runtime.sample_once())
        self.assertNotEqual(self.runtime.epoch, old_epoch)
        self.assertNotIn("rack5-alarm", self.runtime.pending)
        self.command()
        self.assertEqual(len(self.plant.writes), 2)

    def test_half_hz_handoff_converts_c_copy_and_keeps_raw_b_input(self):
        self.use_virtual_time(hz=.5)
        for row in self.plant.sensors["quality"].values():
            row["age_seconds"] = .75
        with patch.object(self.runtime.c, "publish", wraps=self.runtime.c.publish) as publish:
            self.assertTrue(self.runtime.sample_once())
        evidence = publish.call_args_list[0].args[1]
        self.assertEqual(evidence.sensors["quality"]["rack5-top-smoke"]["age_seconds"], 1.5)
        self.assertEqual(self.plant.sensors["quality"]["rack5-top-smoke"]["age_seconds"], .75)
        card = self.runtime.b.review_command("rack5-alarm", 1)
        self.assertEqual(card["supporting_values"]["channels"]["rack5-top-smoke"]["age_seconds"], 1.5)
        self.command()
        self.assertEqual(len(self.plant.writes), 1)

    def test_clock_frequency_mismatch_prevents_execution(self):
        self.plant.hz = .5
        self.assertFalse(self.runtime.sample_once())
        self.command()
        self.assertEqual(self.plant.writes, [])

    def test_failed_refresh_invalidates_previous_ready_state(self):
        self.assertTrue(self.runtime.sample_once())
        self.plant.fail_read = "/actuators"
        self.assertFalse(self.runtime.sample_once())
        self.command()
        self.assertEqual(self.plant.writes, [])

    def test_run_change_during_collection_discards_mixed_frame(self):
        self.assertTrue(self.runtime.sample_once())
        old_epoch = self.runtime.epoch
        self.plant.change_episode_during_sample = True
        self.assertFalse(self.runtime.sample_once())
        self.command()
        self.assertEqual(self.plant.writes, [])
        self.assertNotEqual(self.runtime.epoch, old_epoch)
        self.assertTrue(self.runtime.sample_once())
        self.command()
        self.assertEqual(len(self.plant.writes), 1)

    def test_unidentified_tick_regression_requires_reset(self):
        self.runtime.sample_once()
        for row in self.plant.sensors["quality"].values():
            row["sample_tick"] = 0
        self.assertFalse(self.runtime.sample_once())
        self.assertTrue(self.runtime.reset_required)
        self.command()
        self.assertEqual(self.plant.writes, [])

    def test_version_regression_after_partial_a_frame_requires_reset(self):
        self.assertTrue(self.runtime.sample_once())
        self.plant.sensors["version"] += 2
        for row in self.plant.sensors["quality"].values():
            row["sample_tick"] += 1
        self.plant.fail_read = "/actuators"
        self.assertFalse(self.runtime.sample_once())
        self.assertEqual(self.runtime.a.status()["last_result"], "partial")
        self.plant.fail_read = None
        self.plant.sensors["version"] -= 1
        self.assertFalse(self.runtime.sample_once())
        self.assertTrue(self.runtime.reset_required)
        self.command()
        self.assertEqual(self.plant.writes, [])

    def test_reviewer_exception_and_malformed_return_fail_closed(self):
        self.runtime.sample_once()
        with patch.object(self.runtime.c, "review_command", side_effect=RuntimeError("failed")):
            self.command()
        for result in (None, {"decision": "unknown"},
                       {"decision": "allow", "reason": "bad", "actions": [{"name": "rack5-alarm", "value": 1}]}):
            with patch.object(self.runtime.c, "review_command", return_value=result):
                self.command()
        self.assertEqual(self.plant.writes, [])

    def test_entire_replacement_list_is_validated_before_first_write(self):
        self.runtime.sample_once()
        malformed = {"decision": "replace", "reason": "fixture", "actions": [
            {"name": "rack5-alarm", "value": 1},
            {"name": "rack6-alarm", "value": 1},
        ]}
        with patch.object(self.runtime.c, "review_command", return_value=malformed):
            self.command("rack5-gas_pump")
        self.assertEqual(self.plant.writes, [])

    def test_a_preserves_all_eighty_feedback_rows_through_c_publication(self):
        with patch.object(self.runtime.c, "publish", wraps=self.runtime.c.publish) as publish:
            self.assertTrue(self.runtime.sample_once())
        run_id, frame = self.runtime.a.latest_frame()
        self.assertEqual(run_id, self.runtime.epoch)
        self.assertEqual(len(frame["sensor_snapshot"]["readings"]), 200)
        self.assertEqual(len(frame["actuator_snapshot"]["details"]), 80)
        evidence = publish.call_args_list[0].args[1]
        self.assertEqual(len(evidence.actuators["details"]), 80)
        for device in ("sprinkler", "hvac", "exhaust_fan"):
            self.assertIn(f"rack5-{device}", evidence.actuators["details"])

    def test_a_out_of_range_reading_is_removed_before_b_and_c(self):
        self.plant.heat_rack()
        self.plant.actuators["details"]["rack5-power_breaker"].update(commanded=1, effective=1)
        for side in ("top", "bottom"):
            self.plant.sensors["readings"][f"rack5-{side}-temperature"] = 1301
        with patch.object(self.runtime.c, "publish", wraps=self.runtime.c.publish) as publish:
            self.assertTrue(self.runtime.sample_once())
        evidence = next(call.args[1] for call in publish.call_args_list if call.args[1].rack_id == 5)
        self.assertIsNone(evidence.sensors["readings"]["rack5-top-temperature"])
        self.assertEqual(self.plant.sensors["readings"]["rack5-top-temperature"], 1301)
        card = self.runtime.b.review_command("rack5-sprinkler", 1)
        self.assertNotEqual(card["supporting_values"]["channels"]["rack5-top-temperature"]["state"], "fresh")
        self.command("rack5-sprinkler")
        self.assertNotIn("/actuator/rack5-sprinkler/command", [call[1] for call in self.plant.writes])

    def warm_rack_history(self, *, hot=False):
        self.use_virtual_time()
        for rack in range(1, 11):
            for device in ("alarm", "evac_light"):
                self.plant.actuators["details"][f"rack{rack}-{device}"].update(commanded=1, effective=1)
        if hot:
            self.plant.heat_rack(8)
            self.plant.actuators["details"]["rack8-power_breaker"].update(commanded=1, effective=1)
        for frame in range(16):
            self.now = 1000. + frame
            self.plant.sensors["version"] = 100 + frame
            for row in self.plant.sensors["quality"].values():
                row["sample_tick"] = 10 + frame
            self.assertTrue(self.runtime.sample_once())

    def test_real_abc_hvac_forwarding_keeps_target_feedback(self):
        self.warm_rack_history()
        reply = self.command("rack8-hvac")
        self.assertEqual(reply.get_json()["status"], "applied", reply.get_json())
        self.assertEqual([row[1] for row in self.plant.writes], ["/actuator/rack8-hvac/command"])

    def test_real_abc_sprinkler_forwarding_after_effective_isolation(self):
        self.warm_rack_history(hot=True)
        reply = self.command("rack8-sprinkler")
        self.assertEqual(reply.get_json()["status"], "applied", reply.get_json())
        self.assertEqual([row[1] for row in self.plant.writes], ["/actuator/rack8-sprinkler/command"])

    def test_confirmed_episode_resets_a_history_with_same_b_c_epoch(self):
        self.use_virtual_time()
        sensor = "rack5-top-temperature"
        self.assertTrue(self.runtime.sample_once())
        self.now += .5
        self.plant.sensors["version"] += 1
        for quality in self.plant.sensors["quality"].values():
            quality["sample_tick"] += 1
        self.plant.sensors["readings"][sensor] = 30
        self.assertTrue(self.runtime.sample_once())
        self.assertEqual(len(self.runtime.a.history(sensor)), 2)
        old_epoch = self.runtime.epoch
        self.plant.episode = "next-explicit-episode"
        self.plant.sensors["version"] = 0
        self.plant.sensors["readings"][sensor] = 20
        for quality in self.plant.sensors["quality"].values():
            quality["sample_tick"] = 0
        with patch.object(self.runtime.c, "publish", wraps=self.runtime.c.publish) as publish:
            self.assertTrue(self.runtime.sample_once())
        self.assertNotEqual(self.runtime.epoch, old_epoch)
        self.assertEqual(self.runtime.a.status()["run_id"], self.runtime.epoch)
        history = self.runtime.a.history(sensor)
        self.assertEqual(len(history), 1)
        self.assertEqual((history[0]["sample_tick"], history[0]["value"]), (0, 20))
        self.assertEqual(self.runtime.b.review_command("rack5-alarm", 1)["run_id"], self.runtime.epoch)
        self.assertTrue(all(call.args[1].epoch == self.runtime.epoch for call in publish.call_args_list))

    def test_proxy_owns_the_only_background_sampling_worker(self):
        sampled = Event()
        original_sample = self.runtime.sample_once
        def sample():
            result = original_sample()
            sampled.set()
            return result
        with patch.object(self.runtime.a, "start", side_effect=AssertionError("A must not start a second worker")), \
                patch.object(self.runtime, "sample_once", side_effect=sample):
            self.runtime.start()
            try:
                self.assertTrue(sampled.wait(2))
            finally:
                self.runtime.stop()
        self.assertIsNone(self.runtime.a._thread)
        self.assertFalse(self.runtime.worker.is_alive())
        self.assertTrue(self.runtime.ready)

    def test_overlapping_post_and_sample_require_a_fresh_frame_before_next_write(self):
        """Reproduce the short readiness drop observed in the HTTP command burst."""
        self.assertTrue(self.runtime.sample_once())
        posted, reading, release = Event(), Event(), Event()
        request = self.plant.request

        def overlap(method, url, **kwargs):
            response = request(method, url, **kwargs)
            if method == "POST":
                posted.set()
                if not reading.wait(3):
                    raise TimeoutError("Expected a concurrent sample")
            elif url.endswith("/sensors/readings"):
                reading.set()
                if not release.wait(3):
                    raise TimeoutError("Expected a POST acknowledgement")
            return response

        with patch.object(self.plant, "request", side_effect=overlap), ThreadPoolExecutor(2) as pool:
            command = pool.submit(self.runtime.command, "rack5-alarm", 1)
            self.assertTrue(posted.wait(2))
            sample = pool.submit(self.runtime.sample_once)
            try:
                self.assertEqual(command.result(timeout=2)["status"], "applied")
                self.assertEqual(self.client.get("/proxy/health").status_code, 503)
            finally:
                release.set()
            self.assertFalse(sample.result(timeout=2))

        self.assertEqual(self.command("rack6-alarm").get_json()["reason"], "POST_WRITE_REFRESH_REQUIRED")
        self.assertEqual(len(self.plant.writes), 1)
        self.assertTrue(self.runtime.sample_once())
        self.assertEqual(self.client.get("/proxy/health").status_code, 200)
        self.assertEqual(self.command("rack6-alarm").get_json()["status"], "applied")
        self.assertEqual(len(self.plant.writes), 2)

    def test_command_does_not_use_old_approval_while_a_refresh_is_blocked(self):
        self.assertTrue(self.runtime.sample_once())
        entered, release = Event(), Event()
        original_request = self.plant.request
        def hold_sensor_read(method, url, **kwargs):
            if method == "GET" and urlsplit(url).path == "/sensors/readings":
                entered.set()
                if not release.wait(2):
                    raise AssertionError("Test did not release sampler")
            return original_request(method, url, **kwargs)
        with patch.object(self.plant, "request", side_effect=hold_sensor_read):
            sampler = Thread(target=self.runtime.sample_once)
            sampler.start()
            try:
                self.assertTrue(entered.wait(2))
                result = self.command().get_json()
                self.assertEqual(result["status"], "blocked")
                self.assertIn("PROXY_BUSY", result["reason"])
                self.assertEqual(self.plant.writes, [])
            finally:
                release.set()
                sampler.join(2)
                self.assertFalse(sampler.is_alive())


if __name__ == "__main__":
    unittest.main()
