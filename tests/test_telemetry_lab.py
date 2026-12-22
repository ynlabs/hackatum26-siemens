from contextlib import closing
import unittest

from scripts.delivery_lab import Lab
from scripts.telemetry_lab import count, exercise, open_store, remember, summary


class ReplayTests(unittest.TestCase):
    def test_real_proxy_trace_survives_outage_ack_loss_restart_and_replay(self):
        with Lab().open() as lab:
            lab.propose()
            lab.propose()
            result = exercise(lab.events + lab.events)
            self.assertEqual(len(lab.plant.writes), 1)
            self.assertEqual(result, dict(queued=2, offline_retained=2, ack_lost_local=2,
                                          ack_lost_remote=1, duplicates=1, unique_remote=2, remaining=0))

    def test_summary_is_an_allowlist(self):
        self.assertIsNone(summary({"event": "b_review", "observation": "private"}))
        event = dict(event="proxy_command", schema_version=1, source="agent", event_id="a"*32,
                     result={"status": "blocked", "reason": "private"}, token="private")
        self.assertEqual(summary(event), ("a"*32, "agent", "blocked"))
        for change in (dict(event_id="other"), dict(source="private"), dict(result={}), dict(schema_version=True)):
            with self.assertRaises(ValueError):
                summary({**event, **change})

    def test_duplicate_with_changed_status_preserves_original(self):
        with closing(open_store(":memory:")) as db:
            row = ("a"*32, "agent", "applied")
            self.assertTrue(remember(db, row))
            self.assertFalse(remember(db, row))
            with self.assertRaises(ValueError):
                remember(db, (row[0], row[1], "blocked"))
            self.assertEqual(count(db), 1)
            self.assertEqual(db.execute("SELECT * FROM events").fetchone(), row)
