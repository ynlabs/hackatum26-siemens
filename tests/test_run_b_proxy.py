from contextlib import redirect_stderr, redirect_stdout
from importlib.util import find_spec
from io import StringIO
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, call, patch

from b_assessment import BAssessment
from run_b_proxy import BackgroundSampler, SimulatorWarnings, WarningDispatcher, load_proxy_template, main


def official_template_path():
    configured = os.environ.get("SIEMENS_PROXY_TEMPLATE")
    if configured:
        return Path(configured).expanduser().resolve()
    checkout = Path(__file__).resolve().parents[1]
    for parent in checkout.parents:
        candidate = (parent / "Siemens" / "HackaTUM11-README-Package" /
                     "participant_architecture_examples" / "proxy_example.py")
        if candidate.is_file():
            return candidate
    return None


class SamplerTests(unittest.TestCase):
    def setUp(self):
        self.plant = Mock()
        self.sampler = BackgroundSampler(self.plant, 0.5)
        self.sample = self.enterContext(patch("run_b_proxy.template_integration.sample_plant"))
        self.begin = self.enterContext(patch("run_b_proxy.template_integration.begin_run"))
        self.decision = self.enterContext(patch("run_b_proxy.template_integration.evaluate_cached_command",
                                                return_value=(True, "fixture allowed")))

    def test_records_only_real_changes_and_keeps_idle_sampling(self):
        self.plant.get.side_effect = [
            {"status": "idle"}, {"episode_id": "one"}, {"episode_id": "one"}, {"episode_id": "two"},
        ]
        for _ in range(4):
            self.assertTrue(self.sampler.poll())
        self.assertEqual(self.begin.call_args_list, [call("one"), call("two")])
        self.assertEqual(self.sample.call_args_list, [call(self.plant)] * 4)
        self.assertEqual(self.plant.get.call_args_list, [call("run/status")] * 4)
        self.assertEqual(self.sampler.decide("rack1-alarm", 1, self.plant), (True, "fixture allowed"))

    def test_older_controller_uses_only_one_unsuccessful_status_probe(self):
        unavailable = RuntimeError("older Controller")
        unavailable.response = SimpleNamespace(status_code=404)
        self.plant.get.side_effect = unavailable

        self.assertTrue(self.sampler.poll())
        self.assertTrue(self.sampler.poll())
        self.plant.get.assert_called_once_with("run/status")
        self.assertEqual(self.sample.call_count, 2)
        self.begin.assert_not_called()

    def test_sampler_failure_is_quiet_blocks_and_recovers(self):
        self.plant.get.return_value = {"status": "idle"}
        self.sample.side_effect = [None, RuntimeError("private credential"), None]
        stream = StringIO()
        with redirect_stdout(stream), redirect_stderr(stream):
            self.assertTrue(self.sampler.poll())
            self.assertFalse(self.sampler.poll())
            self.assertEqual(self.sampler.decide("rack1-alarm", 1, self.plant),
                             (False, "B_SAMPLER_UNAVAILABLE"))
            self.decision.assert_not_called()
            self.assertTrue(self.sampler.poll())
        self.assertEqual(stream.getvalue(), "")
        self.assertEqual(self.sampler.decide("rack1-alarm", 1, self.plant), (True, "fixture allowed"))

    def test_main_uses_one_loopback_worker_and_default_sample_interval(self):
        template = Mock(PROXY_PORT=8080, CONTROLLER_URL="http://127.0.0.1:6060")
        env = {"SIEMENS_PROXY_TEMPLATE": "proxy_example.py", "CONTROLLER_AUTH_TOKEN": "fixture-configured-token"}
        with (patch.dict(os.environ, env, clear=True), patch("run_b_proxy.logging.basicConfig"),
              patch("run_b_proxy.load_proxy_template", return_value=template),
              patch("run_b_proxy.BackgroundSampler") as sampler,
              patch("run_b_proxy.Thread") as thread):
            main()

        template.Plant.assert_called_once_with("Bearer fixture-configured-token")
        sampler.assert_called_once_with(template.Plant.return_value, 0.5)
        self.assertIs(template.example_command_decision, sampler.return_value.decide)
        self.assertEqual(thread.return_value.start.call_count, 5)
        template.app.run.assert_called_once_with(host="127.0.0.1", port=8080, threaded=True,
                                                  debug=False, use_reloader=False)

    def test_start_to_start_poll_deadlines_skip_overruns(self):
        now = [0.0]
        durations = iter([0.12, 0.68, 0.05])
        starts = []

        def poll():
            starts.append(now[0])
            now[0] += next(durations)

        stop = Mock()
        stop.is_set.side_effect = lambda: len(starts) >= 3
        stop.wait.side_effect = lambda delay: now.__setitem__(0, now[0] + delay)
        with patch("run_b_proxy.monotonic", side_effect=lambda: now[0]), patch.object(self.sampler, "poll", poll):
            self.sampler.run(stop)
        self.assertEqual(starts, [0, 0.5, 1.5])

    def test_failed_status_read_withdraws_pending_automatic_requests(self):
        self.sampler.warnings = Mock()
        self.plant.get.side_effect = [{"episode_id": "one", "status": "running"}, OSError("fixture")]
        self.sample.return_value = {1: {"rack_id": 1}}
        self.assertTrue(self.sampler.poll())
        self.assertFalse(self.sampler.poll())
        self.sampler.warnings.publish.assert_called_with(None, {}, 0)


class AutomaticWarningTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.client = Mock()
        self.client.send.return_value = "accepted"
        self.worker = WarningDispatcher(self.client, clock=lambda: self.now)
        self.off = {"commanded": 0, "effective": 0.0, "faulted": False}

    def view(self, rack, *, fire=False, local_gap=False):
        return {"rack_id": rack, "observation_fresh": True, "hazard_active": fire,
                "command_cache_valid_until": self.now + 0.8,
                "occupancy_risk": {"visibility_fault": {"warning_requested": local_gap}},
                "signals": {"alarm": dict(self.off), "evac_light": dict(self.off)}}

    def publish(self, *views, episode="one"):
        self.worker.publish(episode, {v["rack_id"]: v for v in views}, self.now + 1)

    def test_one_fire_broadcasts_to_all_available_racks_and_skips_pending_feedback(self):
        fire = self.view(3, fire=True)
        fire["signals"]["alarm"]["commanded"] = 1
        blind = self.view(7, local_gap=True)
        blind["signals"]["evac_light"]["faulted"] = True
        self.publish(fire, blind, self.view(1))
        self.assertEqual(set(self.worker.pending), {(3, "evac_light"), (7, "alarm"), (1, "alarm"), (1, "evac_light")})
        while self.worker.pending:
            self.worker.dispatch_one()
        self.publish(fire, blind)
        self.assertEqual(self.worker.pending, [])
        self.now += 2.1
        self.publish(self.view(3, fire=True))
        self.assertEqual(set(self.worker.pending), {(3, "alarm"), (3, "evac_light")})

    def test_require_current_fresh_evidence_and_cancel_for_episode_loss(self):
        self.publish(self.view(2, fire=True))
        self.now += 0.85
        self.worker.dispatch_one()
        self.client.send.assert_not_called()
        self.publish(self.view(2, fire=True))
        self.publish(self.view(2, fire=True), episode=None)
        self.worker.dispatch_one()
        self.client.send.assert_not_called()

    def test_withdraw_before_post_if_evidence_changes_during_status_preflight(self):
        def send(episode, rack, device, still_current, *, value):
            self.publish(self.view(rack), episode="two")
            self.assertFalse(still_current())
            return "withdrawn"

        self.client.send.side_effect = send
        self.publish(self.view(2, fire=True))
        self.worker.dispatch_one()
        self.assertEqual(self.worker.pending, [])

    def test_closing_discards_pending_work_and_prevents_new_posts(self):
        self.publish(self.view(2, fire=True))
        self.worker.close()
        self.publish(self.view(3, fire=True))
        self.worker.dispatch_one()
        self.client.send.assert_not_called()


class SimulatorWarningClientTests(unittest.TestCase):
    def setUp(self):
        self.requests = MagicMock()
        self.session = self.requests.Session.return_value.__enter__.return_value
        self.session.get.return_value.status_code = 200
        self.session.get.return_value.json.return_value = {"status": "running", "episode_id": "one"}
        self.session.post.return_value.status_code = 200
        self.session.post.return_value.json.return_value = {"status": "applied"}
        self.origin = "http://127.0.0.1:6060"
        self.writer = SimulatorWarnings(self.origin, "fixture", self.requests)

    def test_sends_only_fixed_origin_positive_warning_with_service_credential(self):
        self.assertEqual(self.writer.send("one", 4, "alarm", lambda: True), "accepted")
        opts = {"headers": {"Authorization": "Bearer fixture"}, "allow_redirects": False, "timeout": (0.5, 0.5)}
        self.session.get.assert_called_once_with(self.origin + "/run/status", **opts)
        self.session.post.assert_called_once_with(self.origin + "/actuator/rack4-alarm/command", json={"value": 1}, **opts)
        self.assertIs(self.session.trust_env, False)

    def test_rejects_other_targets_episode_change_redirect_and_withdrawal(self):
        for name in ("gas_pump", "hvac", "door_lock", "exhaust_fan"):
            self.assertEqual(self.writer.send("one", 1, name, lambda: True), "invalid_target")
        self.requests.Session.assert_not_called()
        self.assertEqual(self.writer.send("old", 1, "alarm", lambda: True), "episode_changed")
        self.assertEqual(self.writer.send("one", 1, "alarm", lambda: False), "withdrawn")
        self.session.get.return_value.status_code = 302
        self.assertEqual(self.writer.send("one", 1, "evac_light", lambda: True), "episode_unavailable")
        self.session.post.assert_not_called()

    def test_invalid_origin_and_credential_rejected(self):
        for origin in ("ftp://localhost", "https://user@localhost", "http://localhost/other", "http://localhost?q=1"):
            with self.assertRaises(ValueError):
                SimulatorWarnings(origin, "fixture", self.requests)
        with self.assertRaises(ValueError):
            SimulatorWarnings(self.origin, "bad\nkey", self.requests)


class OfficialProxyTests(unittest.TestCase):
    def test_original_routes_use_the_guard_and_preserve_request_authorization(self):
        if not (find_spec("flask") and find_spec("requests")):
            self.skipTest("Install the official template's Flask and Requests dependencies.")
        path = official_template_path()
        if path is None or not path.is_file():
            self.skipTest("Set SIEMENS_PROXY_TEMPLATE to the supplied proxy_example.py file.")

        template = load_proxy_template(path)
        self.assertEqual(Path(template.__file__).resolve(), path)
        template.CONTROLLER_URL = "http://controller.invalid:6060"
        sampling_header = {"Authorization": "Bearer fixture-sampler-key"}
        agent_header = {"Authorization": "Bearer fixture-agent-key"}
        sampler = BackgroundSampler(template.Plant(sampling_header["Authorization"]), 0.5)
        template.example_command_decision = sampler.decide
        readings = {
            f"rack1-{position}-{kind}": value
            for position in ("top", "bottom")
            for kind, value in {"temperature": 24, "smoke": 0, "oxygen": 21, "proximity": 0, "co2": 450}.items()
        }
        metadata = {name: {"status": "good", "sample_tick": 7, "age_seconds": 0.0} for name in readings}
        feedback = {f"rack1-{name}": {"commanded": value, "effective": value, "faulted": False}
                    for name, value in (("door_lock", 0), ("alarm", 1), ("evac_light", 1))}
        payloads = {"run/status": {"episode_id": "official-fixture-id", "status": "running"},
                    "sensors/readings": {"version": 8, "readings": readings, "quality": metadata},
                    "actuators": {"details": feedback}}

        def get_observation(url, *, headers, params, timeout):
            self.assertEqual(headers, sampling_header)
            self.assertIsNone(params)
            route = url.removeprefix(f"{template.CONTROLLER_URL}/")
            response = Mock()
            response.json.return_value = payloads[route]
            return response

        def fake_response(method, url, headers, params, json, timeout):
            self.assertEqual(headers, agent_header)
            self.assertEqual(timeout, template.TIMEOUT)
            if method == "POST":
                self.assertEqual(url, f"{template.CONTROLLER_URL}/actuator/rack1-alarm/command")
                self.assertEqual(json, {"value": 1})
                return SimpleNamespace(status_code=200, content=b'{"status":"applied"}',
                                       headers={"Content-Type": "application/json"})
            self.assertEqual((method, url), ("GET", f"{template.CONTROLLER_URL}/health"))
            return SimpleNamespace(status_code=200, content=b'{"status":"ok"}',
                                   headers={"Content-Type": "application/json"})

        client = template.app.test_client()
        with (patch("template_integration._assessment", BAssessment()),
              patch.object(template.requests, "get", side_effect=get_observation) as reads,
              patch.object(template.requests, "request", side_effect=fake_response) as forwards,
              redirect_stdout(StringIO())):
            before_sample = client.post("/actuator/rack1-alarm/command", json={"value": 1}, headers=agent_header)
            self.assertEqual(before_sample.get_json()["reason"], "B_SAMPLER_UNAVAILABLE")
            forwards.assert_not_called()
            self.assertTrue(sampler.poll())
            self.assertEqual(reads.call_count, 3)
            accepted = client.post("/actuator/rack1-alarm/command", json={"value": 1}, headers=agent_header)
            blocked = client.post("/actuator/rack1-alarm/command", json={"value": 0}, headers=agent_header)
            health = client.get("/health", headers=agent_header)

        self.assertEqual(accepted.get_json(), {"status": "applied"})
        self.assertEqual(blocked.get_json()["status"], "blocked")
        self.assertEqual(json.loads(health.get_data()), {"status": "ok"})
        self.assertEqual(forwards.call_count, 2)
        self.assertEqual(reads.call_count, 3)


if __name__ == "__main__":
    unittest.main()
