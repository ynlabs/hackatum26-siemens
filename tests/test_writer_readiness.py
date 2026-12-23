"""Simulated-time writer readiness and recovery. No real network or clock sleeps."""
import os
import unittest
from unittest.mock import patch

from proxy_app import Settings
from scripts.delivery_lab import Lab
from scripts.readiness_lab import exercise


class WriterReadinessTests(unittest.TestCase):
    def test_slow_reply_and_fresh_observations(self):
        rows = exercise()
        self.assertTrue(all(row["fresh"] and row["live"] == 200 for row in rows))
        self.assertEqual([r["health"] for r in rows], [200, 200, 503, 200, 200])
        self.assertEqual([r["writes"] for r in rows], [0, 1, 1, 1, 1])
        self.assertEqual([r["overdue"] for r in rows], [False, False, True, False, False])
        self.assertEqual(rows[2]["status"], "writer_overdue")

    def test_alert_is_configurable_and_does_not_cancel_or_retry(self):
        with patch.dict(os.environ, {"CONTROLLER_AUTH_TOKEN": "test", "PROXY_AGENT_TOKEN": "agent",
                                    "PROXY_OPERATOR_TOKEN": "ops",
                                    "PROXY_WRITER_ALERT_SECONDS": "6"}, clear=True):
            settings = Settings.from_env()
        rows = exercise(writer_alert=settings.writer_alert, auto_response=False)
        self.assertEqual([r["health"] for r in rows], [200] * 5)
        self.assertEqual(rows[-1]["writes"], 1)
        for value in (0, -1, True, float("inf"), float("nan")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Settings(token="t", writer_alert=value)

    def test_expired_slot_survives_competition_and_resets_on_exception(self):
        with Lab().open(writer_alert=1, auto_response=False) as lab:
            with self.assertRaisesRegex(RuntimeError, "test failure"):
                with lab.runtime._writer_slot() as acquired:
                    self.assertTrue(acquired)
                    lab.now += 1
                    self.assertIn("PROXY_BUSY", lab.propose()["reason"])
                    state = lab.runtime.response_snapshot()
                    self.assertTrue(state["requires_attention"])
                    self.assertTrue(state["writer_overdue"])
                    self.assertEqual(state["writer_seconds"], 1)
                    self.assertFalse(state["ready"])
                    raise RuntimeError("test failure")
            self.assertTrue(lab.runtime.response_snapshot()["ready"])
            self.assertEqual(lab.runtime.response_snapshot()["writer_seconds"], 0)
            self.assertEqual(lab.plant.writes, [])
