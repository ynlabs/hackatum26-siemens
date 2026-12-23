"""Failure drills for the local simulated Controller. No sockets or model."""
import os
from threading import Event, Thread
import unittest
from unittest.mock import patch

from scripts.delivery_lab import Lab
from scripts.recovery_lab import exercise, refuse_once
from proxy_app import Settings


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.lab = self.enterContext(Lab().open())
        self.runtime = self.lab.runtime

    def test_refused_before_execution_is_not_lost_after_acceptance(self):
        limited = exercise("limited")
        self.assertEqual([r["accepted"] for r in limited], [0, 0, 0, 1, 1])
        self.assertEqual([r["posts"] for r in limited], [1, 1, 1, 2, 2])
        self.assertEqual([r["detail"] for r in limited],
                         ["CONTROLLER_RATE_LIMITED", "CONTROLLER_COOLDOWN",
                          "CONTROLLER_COOLDOWN", "pending", "effective"])
        lost = exercise("lost")
        self.assertEqual(lost[0]["status"], "delivery_unknown")
        self.assertEqual([r["posts"] for r in lost], [1] * 5)
        self.assertEqual(lost[-1]["detail"], "effective")

    def test_device_timeout_override_changes_only_alerts(self):
        config = {"CONTROLLER_AUTH_TOKEN": "test", "PROXY_AGENT_TOKEN": "agent",
                                    "PROXY_OPERATOR_TOKEN": "ops", "PROXY_DELIVERY_TIMEOUT_BY_TYPE": '{"alarm":3}'}
        with patch.dict(os.environ, config, clear=True):
            settings = Settings.from_env()
        with Lab().open(delivery_timeouts=settings.delivery_timeouts) as lab:
            self.assertEqual(lab.propose()["status"], "applied")
            self.assertEqual(lab.runtime.command("rack5-evac_light", 1)["status"], "applied")
            lab.advance(3)
            alarm, light = lab.runtime.response_snapshot()["deliveries"]
            self.assertEqual((alarm["timeout_seconds"], alarm["overdue"]), (3, True))
            self.assertEqual((light["timeout_seconds"], light["overdue"]), (10, False))
            self.assertEqual(lab.propose()["status"], "already_commanded")
            self.assertEqual(len(lab.plant.writes), 2)

    def test_bad_monitoring_config_fails_at_startup(self):
        for value in ([], {"other": 1}, {"alarm": True}, {"alarm": -1}, {"alarm": float("inf")}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Settings(token="t", delivery_timeouts=value)

    def test_detects_stopped_responder_even_with_fresh_observations(self):
        thread = Thread(target=lambda: None, name="automatic-response")
        thread.start()
        thread.join()
        self.runtime.responder = thread
        self.assertTrue(self.runtime.response_snapshot()["observation_available"])
        health = self.lab.client.get("/proxy/health", headers=self.lab.operator)
        self.assertEqual(health.status_code, 503)
        self.assertEqual(health.get_json()["response_status"], "worker_stopped")
        self.assertEqual(self.lab.client.get("/proxy/live").status_code, 200)

    def test_shutdown_during_last_status_check_blocks_dispatch(self):
        original = self.runtime._get

        def finish(path):
            response = original(path)
            self.runtime.stop()
            return response

        with patch.object(self.runtime, "_get", side_effect=finish):
            self.assertEqual(self.lab.propose()["reason"], "PROXY_STOPPING")
        self.assertEqual(self.lab.plant.writes, [])

    def test_throttle_is_visible_and_scoped_to_one_route(self):
        with refuse_once(self.lab.plant) as posts:
            result = self.lab.propose()
            self.assertEqual(result["status"], "blocked")
            self.assertEqual(result["retry_after_seconds"], 60)
            self.assertEqual(self.runtime.pending, {})
            self.assertEqual(self.runtime.response_snapshot()["deliveries"], [])
            self.lab.advance(1)
            self.assertEqual(self.lab.propose()["retry_after_seconds"], 59)
            status = self.lab.client.get("/proxy/health", headers=self.lab.operator).get_json()
            self.assertTrue(status["ready"])
            self.assertTrue(status["response_attention_required"])
            self.assertEqual(status["response_affected_racks"], [5])
            feed = self.lab.client.get("/aegis/decisions", headers=self.lab.operator).get_json()
            self.assertEqual(feed["write_cooldowns"], [
                {"name": self.lab.name, "rack_id": 5, "retry_after_seconds": 59}])
            self.assertEqual(self.runtime.command("rack6-alarm", 1)["status"], "applied")
            self.assertEqual(len(posts), 2)
            self.assertTrue(any(event.get("event") == "execution_result" and
                                event["result"].get("reason") == "CONTROLLER_RATE_LIMITED"
                                for event in self.lab.events))

    def test_timeout_without_confirming_readback_does_not_expire_like_a_throttle(self):
        with refuse_once(self.lab.plant, body={"error": "upstream timeout"}, code=504) as posts:
            self.assertEqual(self.lab.propose()["status"], "delivery_unknown")
            self.lab.advance(100)
            self.assertEqual(self.lab.propose()["reason"], "PREVIOUS_DELIVERY_UNRESOLVED")
            self.assertEqual(len(posts), 1)
            self.assertEqual(self.lab.plant.writes, [])

    def test_unrecognized_responses_are_ambiguous(self):
        for code, body in ((429, {}), (429, {"error": "Rate limit exceeded", "retry_after_seconds": True}),
                           (429, {"error": "Rate limit exceeded", "retry_after_seconds": 60, "status": "applied"}),
                           (503, {"error": "Rate limit exceeded", "retry_after_seconds": 60})):
            with self.subTest(code=code, body=body), Lab().open() as lab, \
                    refuse_once(lab.plant, body=body, code=code):
                self.assertEqual(lab.propose()["status"], "delivery_unknown")
                self.assertIn(lab.name, lab.runtime.pending)

    def test_deadline_is_not_an_authorization_or_a_queued_action(self):
        with refuse_once(self.lab.plant) as posts:
            self.lab.propose()
            self.lab.now += 60
            self.assertEqual(self.lab.propose()["reason"], "OBSERVATION_EXPIRED")
            self.lab.advance(1)
            self.assertEqual(self.runtime.response_snapshot()["write_cooldowns"], [])
            self.assertFalse(self.runtime.response_snapshot()["requires_attention"])
            self.assertEqual(len(posts), 1)
            with patch.object(self.runtime.b, "review_command", return_value={"block": True, "tags": []}):
                self.assertEqual(self.lab.propose()["reason"], "B_VETO")
            self.assertEqual(len(posts), 1)

    def test_automatic_intents_skip_the_route_then_recompute_from_current_feedback(self):
        with refuse_once(self.lab.plant) as posts:
            self.lab.propose()
            self.lab.plant.heat_rack()
            self.lab.advance(1)
            diagnostics = []
            intents = self.runtime._response_intents(diagnostics)
            self.assertNotIn((self.lab.name, 1), intents)
            self.assertIn(("rack6-alarm", 1), intents)
            self.assertTrue(any(row["reason"] == "CONTROLLER_COOLDOWN" for row in diagnostics))
            self.lab.advance(59)
            self.assertIn((self.lab.name, 1), self.runtime._response_intents())
            self.assertEqual(len(posts), 1)

    def test_slow_automatic_post_does_not_stop_periodic_sampling(self):
        with Lab().open(poll_interval=.025) as lab:
            lab.plant.heat_rack()
            lab.advance(1)
            entered, release, resampled = Event(), Event(), Event()
            request = lab.plant.request
            publish = lab.runtime._publish

            def hold(method, url, **kwargs):
                response = request(method, url, **kwargs)
                if method == "POST":
                    entered.set()
                    if not release.wait(5):
                        raise TimeoutError
                return response

            def record(*args):
                publish(*args)
                if entered.is_set() and not release.is_set():
                    resampled.set()

            with patch.object(lab.plant, "request", side_effect=hold), \
                    patch.object(lab.runtime, "_publish", side_effect=record):
                lab.runtime.start()
                try:
                    self.assertTrue(entered.wait(2))
                    self.assertTrue(resampled.wait(1), "periodic sampling stalled behind automatic POST")
                    self.assertEqual(lab.runtime.response_snapshot()["deliveries"][0]["state"], "sending")
                    self.assertEqual(lab.propose()["reason"], "PROXY_BUSY_RETRY_WITH_NEW_PROPOSAL")
                    self.assertEqual(len(lab.plant.writes), 1)
                finally:
                    lab.runtime.stop_event.set()
                    release.set()
                    lab.runtime.stop()
                self.assertFalse(lab.runtime.worker.is_alive())
                self.assertFalse(lab.runtime.responder.is_alive())
                self.assertEqual(len(lab.plant.writes), 1)
