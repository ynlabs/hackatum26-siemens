"""Bounded contention before review. No live network, credentials or simulator."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Condition, Event
import unittest
from unittest.mock import patch

from proxy_app import JsonlAudit, ProxyRuntime, Settings
from test_proxy_app import FakeController


class AdmissionTests(unittest.TestCase):
    def setUp(self):
        self.plant = FakeController()
        self.events = []
        self.runtime = ProxyRuntime(Settings(token="test-controller", agent_token="test-agent",
                                             operator_token="test-operator", admission_wait=.2),
                                    transport=self.plant, audit=self.events.append)
        self.assertTrue(self.runtime.sample_once())
        self.pool = ThreadPoolExecutor(max_workers=4)
        self.addCleanup(self.pool.shutdown)

    def waiting(self, name="rack5-alarm"):
        """Synchronize on entry to the condition wait, without sleeping or polling."""
        queued = Event()

        def condition(lock):
            turn = Condition(lock)
            wait = turn.wait

            def signal(timeout):
                queued.set()
                return wait(timeout)

            turn.wait = signal
            return turn

        with patch("proxy_app.Condition", side_effect=condition):
            result = self.pool.submit(self.runtime.command, name, 1)
            self.assertTrue(queued.wait(1))
        return result

    @contextmanager
    def occupied(self):
        with self.runtime._writer_slot() as acquired:
            self.assertTrue(acquired)
            yield

    def test_fifo_rechecks_each_proposal_and_does_not_duplicate_a_write(self):
        with self.occupied():
            first = self.waiting()
            same = self.waiting()
            self.assertEqual(self.runtime.response_snapshot()["waiting_proposals"], 2)
            self.assertFalse(any(row["event"] == "b_review" for row in self.events))
        self.assertEqual(first.result(1)["status"], "applied")
        self.assertEqual(same.result(1)["status"], "already_commanded")
        self.assertEqual(len(self.plant.writes), 1)
        reviews = [row for row in self.events if row["event"] == "b_review"]
        self.assertEqual(len({row["request_id"] for row in reviews}), 2)
        self.assertEqual([row["observation"]["actuators"]["details"]["rack5-alarm"]["commanded"]
                          for row in reviews], [0, 1])
        self.assertEqual(self.runtime.response_snapshot()["waiting_proposals"], 0)

    def test_no_waiter_survives_an_episode_change(self):
        with self.occupied():
            proposal = self.waiting()
            self.plant.episode = "next-episode"
            self.assertTrue(self.runtime._sample(readback=True))
        self.assertEqual(proposal.result(1)["status"], "blocked")
        self.assertFalse(self.plant.writes)

    def test_even_a_recovered_outage_requires_a_new_proposal(self):
        with self.occupied():
            proposal = self.waiting()
            self.plant.fail_read = "/sensors/readings"
            self.assertFalse(self.runtime._sample(readback=True))
            self.plant.fail_read = None
            self.assertTrue(self.runtime._sample(readback=True))
        self.assertEqual(proposal.result(1)["status"], "blocked")
        self.assertFalse(self.plant.writes)
        self.assertEqual(self.runtime.command("rack5-alarm", 1)["status"], "applied")

    def test_waiter_does_not_undo_a_conflicting_target_change(self):
        row = self.plant.actuators["details"]["rack5-alarm"]
        row.update(commanded=1, effective=1)
        self.assertTrue(self.runtime.sample_once())
        with self.occupied():
            proposal = self.waiting()
            row.update(commanded=0, effective=0)
            self.assertTrue(self.runtime._sample(readback=True))
        self.assertEqual(proposal.result(1)["status"], "blocked")
        self.assertFalse(self.plant.writes)

    def test_full_queue_and_stop_cannot_leave_late_writes(self):
        with patch("proxy_app.MAX_WAITERS", 1), self.occupied():
            proposal = self.waiting()
            self.assertIn("BUSY", self.runtime.command("rack4-alarm", 1)["reason"])
            self.runtime.stop()
            self.assertEqual(proposal.result(1)["status"], "blocked")
        self.assertFalse(self.plant.writes)
        self.assertFalse(self.runtime._waiters)

    def test_timeout_removes_ticket_and_expired_frame_cannot_authorize(self):
        with self.occupied():
            proposal = self.waiting()
            self.assertIn("BUSY", proposal.result(1)["reason"])
            self.assertFalse(self.runtime._waiters)
            another = self.waiting()
            with self.runtime.lock:
                self.runtime.sensor_at -= 5
        self.assertEqual(another.result(1)["status"], "blocked")
        self.assertFalse(self.plant.writes)

    def test_automatic_work_gets_priority_without_two_writers(self):
        with self.occupied():
            self.runtime._response_priority = True
            proposal = self.waiting()
            self.assertIn("BUSY", self.runtime.command("rack6-alarm", 1, source="automatic")["reason"])
        try:
            self.assertEqual(self.runtime.command("rack6-alarm", 1, source="automatic")["status"], "applied")
        finally:
            with self.runtime.lock:
                self.runtime._response_priority = False
                self.runtime._wake_next()
        self.assertEqual(proposal.result(1)["status"], "applied")
        self.assertEqual([call[1] for call in self.plant.writes],
                         ["/actuator/rack6-alarm/command", "/actuator/rack5-alarm/command"])

    def test_budget_is_bounded_and_can_be_disabled(self):
        for value in (True, -.01, .201, float("nan")):
            with self.assertRaises(ValueError):
                Settings(token="t", admission_wait=value)
        settings = Settings.from_env(dict(CONTROLLER_AUTH_TOKEN="t", PROXY_AGENT_TOKEN="a",
                                          PROXY_OPERATOR_TOKEN="o", PROXY_ADMISSION_WAIT_SECONDS="0"))
        runtime = ProxyRuntime(settings, transport=self.plant, audit=self.events.append)
        self.assertTrue(runtime.sample_once())
        with runtime._writer_slot(), patch("proxy_app.Condition", side_effect=AssertionError("wait")):
            self.assertIn("BUSY", runtime.command("rack3-alarm", 1)["reason"])

    def test_scheduled_refresh_during_stalled_post_does_not_confirm_or_replay(self):
        original = self.plant.request
        posted, release = Event(), Event()

        def delay(method, url, **kwargs):
            reply = original(method, url, **kwargs)
            if method == "POST":
                posted.set()
                if not release.wait(2):
                    raise TimeoutError("Expected the sampler to proceed")
            return reply

        with patch.object(self.plant, "request", side_effect=delay):
            writer = self.pool.submit(self.runtime.command, "rack5-alarm", 1)
            try:
                self.assertTrue(posted.wait(1))
                before = self.runtime.last_sample
                self.pool.submit(self.runtime._scheduled_sample).result(1)
                self.assertGreater(self.runtime.last_sample, before)
                self.assertEqual(self.runtime.response_snapshot()["deliveries"][0]["state"], "sending")
            finally:
                release.set()
            self.assertEqual(writer.result(1)["status"], "applied")
        self.assertEqual(len(self.plant.writes), 1)

    def test_scheduled_refresh_retries_discarded_frame_only_once(self):
        original = self.runtime.sample_once
        with self.runtime.lock:
            self.runtime._invalidate("POST_WRITE_REFRESH_REQUIRED")
        with patch.object(self.runtime, "sample_once", side_effect=[False, False]) as sample:
            self.runtime._scheduled_sample()
            self.assertEqual(sample.call_count, 2)
        self.assertFalse(self.runtime.ready)
        self.assertTrue(original())
        self.assertFalse(self.plant.writes)

    def test_lost_reply_does_not_let_waiting_duplicate_write_again(self):
        self.plant.timeout_write = True
        with self.occupied():
            first = self.waiting()
            same = self.waiting()
        self.assertEqual(first.result(1)["status"], "delivery_unknown")
        self.assertEqual(same.result(1)["reason"], "PREVIOUS_DELIVERY_UNRESOLVED")
        self.assertEqual(len(self.plant.writes), 1)

    def test_jsonl_keeps_every_review_and_refreshes_on_same_version_readback(self):
        with TemporaryDirectory() as folder:
            target = Path(folder) / "events.jsonl"
            sink = JsonlAudit(target)
            self.runtime.audit = sink
            self.plant.sensors["note"] = "test-agent test-controller test-operator"
            try:
                self.assertTrue(self.runtime.sample_once())
                for _ in range(3):
                    self.runtime.command("rack5-alarm", 1)
            finally:
                sink.close()
            text = target.read_text()
        self.assertFalse(any(t in text for t in self.runtime._secrets))
        rows = [json.loads(line) for line in text.splitlines()]
        frames = [r["observation"] for r in rows if r["event"] == "b_review"]
        self.assertEqual([f["actuators"]["details"]["rack5-alarm"]["commanded"] for f in frames], [0, 1, 1])
        self.assertTrue(all(len(f["sensors"]["readings"]) == 200 for f in frames))
