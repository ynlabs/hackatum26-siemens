"""Simulated-time feedback and event-driven concurrency tests. No external I/O."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import unittest
from unittest.mock import patch

from proxy_app import Settings
from scripts.delivery_lab import Lab


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.lab = self.enterContext(Lab().open())
        self.runtime = self.lab.runtime
        self.plant = self.lab.plant
        self.device = self.plant.actuators["details"][self.lab.name]

    def rows(self):
        return self.lab.client.get("/proxy/response", headers=self.lab.operator).get_json()["deliveries"]

    def test_wait_escalate_recover_without_second_post(self):
        first = self.lab.propose()
        self.assertEqual((first["status"], first["feedback"]), ("applied", "pending"))
        self.lab.advance(9)
        self.assertFalse(self.rows()[0]["requires_attention"])
        self.assertEqual(self.lab.propose()["status"], "already_commanded")
        self.lab.advance(1)
        row, = self.rows()
        self.assertEqual(row["request_id"], first["request_id"])
        self.assertTrue(row["overdue"])
        health = self.lab.client.get("/proxy/health", headers=self.lab.operator).get_json()
        self.assertTrue(health["ready"])
        self.assertTrue(health["response_attention_required"])
        self.assertEqual(health["response_affected_racks"], [5])
        self.assertNotIn(first["request_id"], str(health))
        self.device["effective"] = .99
        self.lab.advance(1)
        self.assertEqual(self.rows(), [])
        self.assertFalse(self.runtime.response_snapshot()["requires_attention"])
        self.assertEqual(len(self.plant.writes), 1)

    def test_missing_faulted_and_invalid_feedback_never_prove_the_effect(self):
        self.lab.propose()
        for value in (None, True, 2, "1"):
            self.device["effective"] = value
            self.lab.advance(1)
            self.assertEqual(self.rows()[0]["state"], "faulted_or_unknown")
            self.assertTrue(self.rows()[0]["requires_attention"])
        self.device.update(faulted=True, effective=1)
        self.lab.advance(1)
        self.assertTrue(self.rows()[0]["requires_attention"])
        self.device["faulted"] = False
        self.lab.advance(1)
        self.assertEqual(self.rows(), [])

    def test_unknown_outcome_recovers_from_feedback_without_assuming_activation(self):
        self.plant.timeout_write = True
        self.assertEqual(self.lab.propose()["status"], "delivery_unknown")
        self.assertEqual(self.lab.propose()["reason"], "PREVIOUS_DELIVERY_UNRESOLVED")
        self.assertEqual(self.rows()[0]["state"], "delivery_unknown")
        self.device.update(commanded=0, effective=1)
        self.lab.advance(1)
        self.assertIn(self.lab.name, self.runtime.pending)
        self.device.update(commanded=1, effective=0)
        self.lab.advance(1)
        self.assertNotIn(self.lab.name, self.runtime.pending)
        self.assertEqual(self.rows()[0]["state"], "pending")
        self.device["effective"] = 1
        self.lab.advance(1)
        self.assertEqual(self.rows(), [])
        self.assertEqual(len(self.plant.writes), 1)

    def test_invalid_boolean_ack_is_not_the_number_one(self):
        original = self.plant.request
        def malformed(method, url, **kwargs):
            if method == "POST":
                return self.plant.response({"status": "applied", "name": self.lab.name, "value": True})
            return original(method, url, **kwargs)
        with patch.object(self.plant, "request", side_effect=malformed):
            self.assertEqual(self.lab.propose()["status"], "delivery_unknown")
        self.assertIn(self.lab.name, self.runtime.pending)

    def test_expiry_never_reports_a_fresh_pending_result(self):
        self.lab.propose()
        self.lab.now += 3
        self.assertEqual(self.lab.client.get("/proxy/live").status_code, 200)
        self.assertEqual(self.lab.client.get("/proxy/health", headers=self.lab.operator).status_code, 503)
        self.assertEqual(self.rows()[0]["state"], "observation_unavailable")
        self.plant.episode = "next"
        self.lab.advance(1)
        self.assertEqual(self.rows(), [])

    def test_configuration_changes_only_the_escalation_time(self):
        for invalid in (0, -1, True, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                Settings(token="t", delivery_timeout=invalid)
        with Lab().open(delivery_timeout=1, auto_response=False) as lab:
            self.assertEqual(lab.propose()["status"], "applied")
            lab.advance(1)
            self.assertTrue(lab.runtime.response_snapshot()["requires_attention"])
            self.assertEqual(len(lab.plant.writes), 1)

    def test_authoritative_block_does_not_create_an_unknown_write(self):
        original = self.plant.request
        def refuse(method, url, **kwargs):
            if method == "POST":
                return self.plant.response({"status": "blocked"})
            return original(method, url, **kwargs)
        with patch.object(self.plant, "request", side_effect=refuse):
            self.assertEqual(self.lab.propose()["reason"], "CONTROLLER_BLOCKED")
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.lab.propose()["status"], "applied")

    def test_stalled_read_keeps_health_responsive_and_blocks_old_authorization(self):
        entered, release = Event(), Event()
        original = self.plant.request
        def stall(method, url, **kwargs):
            if url.endswith("/sensors/readings"):
                entered.set()
                if not release.wait(5):
                    raise TimeoutError
            return original(method, url, **kwargs)
        with patch.object(self.plant, "request", side_effect=stall), ThreadPoolExecutor(2) as pool:
            sampler = pool.submit(self.runtime.sample_once)
            try:
                self.assertTrue(entered.wait(2))
                query = pool.submit(self.lab.client.get, "/proxy/health")
                self.assertEqual(query.result(timeout=1).status_code, 200)
                self.assertIn("PROXY_BUSY", self.lab.propose()["reason"])
                self.assertEqual(self.plant.writes, [])
            finally:
                release.set()
            self.assertTrue(sampler.result(timeout=2))

    def test_slow_post_permits_sampling_but_no_second_writer_or_early_confirmation(self):
        entered, release = Event(), Event()
        original = self.plant.request
        def stall(method, url, **kwargs):
            response = original(method, url, **kwargs)
            if method == "POST":
                entered.set()
                if not release.wait(5):
                    raise TimeoutError
            return response
        with patch.object(self.plant, "request", side_effect=stall), ThreadPoolExecutor(2) as pool:
            writer = pool.submit(self.runtime.command, self.lab.name, 1)
            try:
                self.assertTrue(entered.wait(2))
                self.device["effective"] = 1
                self.assertTrue(pool.submit(self.runtime.sample_once).result(timeout=1))
                self.assertEqual(self.rows()[0]["state"], "sending")
                self.assertIn("PROXY_BUSY", self.lab.propose()["reason"])
                self.assertEqual(self.runtime.respond_once(), [])
            finally:
                release.set()
            self.assertEqual(writer.result(timeout=2)["feedback"], "effective")
        self.assertEqual(len(self.plant.writes), 1)
        self.assertEqual(self.rows(), [])

    def test_sample_that_straddles_post_completion_is_discarded(self):
        post, get, release_post, release_get = Event(), Event(), Event(), Event()
        original = self.plant.request
        def stall(method, url, **kwargs):
            response = original(method, url, **kwargs)
            if method == "POST":
                post.set()
                release_post.wait(5)
            if url.endswith("/actuators") and post.is_set():
                get.set()
                release_get.wait(5)
            return response
        with patch.object(self.plant, "request", side_effect=stall), ThreadPoolExecutor(2) as pool:
            writer = pool.submit(self.runtime.command, self.lab.name, 1)
            try:
                self.assertTrue(post.wait(2))
                reader = pool.submit(self.runtime.sample_once)
                self.assertTrue(get.wait(2))
                release_post.set()
                self.assertEqual(writer.result(timeout=1)["feedback"], "unconfirmed")
            finally:
                release_post.set()
                release_get.set()
            self.assertFalse(reader.result(timeout=2))
        self.assertFalse(self.runtime.ready)
        self.assertIn(self.lab.name, self.runtime.pending)
        self.lab.advance(1)
        self.assertTrue(self.runtime.ready)
        self.assertNotIn(self.lab.name, self.runtime.pending)
        self.assertEqual(len(self.plant.writes), 1)

    def test_old_post_completion_cannot_update_next_episode(self):
        entered, release = Event(), Event()
        original = self.plant.request
        def stall(method, url, **kwargs):
            response = original(method, url, **kwargs)
            if method == "POST":
                entered.set()
                release.wait(5)
            return response
        with patch.object(self.plant, "request", side_effect=stall), ThreadPoolExecutor(2) as pool:
            writer = pool.submit(self.runtime.command, self.lab.name, 1)
            try:
                self.assertTrue(entered.wait(2))
                self.plant.episode = "different"
                self.assertTrue(pool.submit(self.runtime.sample_once).result(timeout=1))
            finally:
                release.set()
            self.assertEqual(writer.result(timeout=2)["feedback"], "run_changed_unconfirmed")
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.runtime.run_marker, "different")
        event, = [e for e in self.lab.events if e["event"] == "execution_result"]
        self.assertIsNone(event["feedback_observation"])
        self.assertTrue(self.runtime.ready)

    def test_partial_effect_is_visible_only_while_fresh(self):
        self.lab.propose()
        self.device.update(effective=.98, health=.98)
        self.lab.advance(10)
        row, = self.rows()
        self.assertEqual(row["state"], "pending")
        self.assertEqual(row["observed_effective"], .98)
        self.assertEqual(row["observed_health"], .98)
        self.lab.now += 3
        self.assertIsNone(self.rows()[0]["observed_effective"])

    def test_sustained_blindness_escalates_and_recovers_without_writes(self):
        self.plant.fail_read = "/sensors/readings"
        self.assertFalse(self.runtime.sample_once())
        self.assertFalse(self.runtime.response_snapshot()["observation_alert"])
        self.lab.now += 5
        self.assertFalse(self.runtime.sample_once())
        health = self.lab.client.get("/proxy/health", headers=self.lab.operator)
        self.assertEqual(health.status_code, 503)
        self.assertTrue(health.get_json()["observation_alert"])
        self.assertTrue(health.get_json()["response_attention_required"])
        self.assertEqual(self.runtime.respond_once(), [])
        self.plant.fail_read = None
        self.lab.advance(1)
        self.assertFalse(self.runtime.response_snapshot()["observation_alert"])
        self.assertEqual(self.plant.writes, [])

    def test_automatic_write_uses_same_watch_and_does_not_hold_mutex_during_io(self):
        self.plant.heat_rack()
        self.lab.advance(1)
        original = self.plant.request
        checks = []

        def observe_lock():
            acquired = self.runtime.lock.acquire(timeout=.5)
            if acquired:
                self.runtime.lock.release()
            return acquired

        with ThreadPoolExecutor(1) as pool:
            def transport(method, url, **kwargs):
                checks.append((method, pool.submit(observe_lock).result(timeout=1)))
                return original(method, url, **kwargs)

            def audit(event):
                checks.append(("audit", pool.submit(observe_lock).result(timeout=1)))

            self.runtime.audit = audit
            with patch.object(self.plant, "request", side_effect=transport):
                self.runtime.respond_once()
        self.assertEqual({name for name, ok in checks}, {"GET", "POST", "audit"})
        self.assertTrue(all(ok for name, ok in checks))
        outstanding = self.rows()
        self.assertTrue(any(row["name"] == self.lab.name for row in outstanding))
        self.assertTrue(all(row["source"] == "automatic" for row in outstanding))
