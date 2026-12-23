"""Crash and storage failure drills. Only the test supervisor launches child processes."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts.delivery_lab import Lab
from scripts.recovery_lab import refuse_once
from scripts.restart_lab import exercise
from proxy_app import ProxyRuntime, Settings
from proxy_audit import JsonlAudit
from recovery_store import RecoveryStore


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory())) / "delivery.sqlite3"
        self.url = "http://offline.invalid"
        self.lab = Lab()

    @contextmanager
    def opened(self):
        with RecoveryStore(self.db, self.url) as store, self.lab.open(store=store) as lab:
            yield lab

    def test_child_dies_after_acceptance_before_reply(self):
        report = exercise()
        self.assertEqual((report["posts"], report["recovered"], report["remaining"]), (1, 1, 0))

    def test_second_owner_refused_then_released(self):
        with RecoveryStore(self.db, self.url):
            with self.assertRaisesRegex(RuntimeError, "Another proxy"):
                RecoveryStore(self.db, self.url)
        with RecoveryStore(self.db, self.url) as store:
            self.assertEqual(store.load(1.), (None, {}, {}))

    def test_unrelated_controller_refused_without_overwriting(self):
        with self.opened() as lab:
            lab.propose()
        with RecoveryStore(self.db, "http://different.invalid") as store:
            with self.assertRaisesRegex(ValueError, "Controller"):
                store.load(100.)
        with self.opened() as lab:
            self.assertEqual(lab.runtime.response_snapshot()["recovered_pending"], 1)

    def test_existing_empty_or_broken_database_is_not_reinitialized(self):
        for content in (b"", b"corrupt"):
            self.db.write_bytes(content)
            with self.assertRaises(sqlite3.DatabaseError):
                with RecoveryStore(self.db, self.url):
                    self.fail("Bad database accepted")
            self.assertEqual(self.db.read_bytes(), content)

    def test_missing_row_and_corrupt_state_fail_closed(self):
        with self.opened() as lab:
            lab.propose()
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE checkpoint SET body='{}'")
        db.close()
        with self.assertRaises(ValueError):
            with self.opened():
                self.fail("Bad checkpoint accepted")
        with sqlite3.connect(self.db) as db:
            db.execute("DELETE FROM checkpoint")
        db.close()
        with self.assertRaisesRegex(ValueError, "Missing recovery"):
            RecoveryStore(self.db, self.url)

    def test_wait_for_new_data_then_match_request_and_effect(self):
        with self.opened() as lab:
            first = lab.propose()
        self.assertNotIn(b"lab-agent", self.db.read_bytes())
        with RecoveryStore(self.db, self.url) as store:
            lab.plant.fail_read = "/actuators"
            rt = ProxyRuntime(Settings(controller_url=self.url, token="lab-agent"),
                              transport=lab.plant, store=store, audit=lab.events.append)
            self.assertFalse(rt.sample_once())
            state = rt.response_snapshot()
            self.assertFalse(state["ready"])
            self.assertEqual(state["awaiting_reconciliation"], 1)
            self.assertEqual(rt.command(lab.name, 1)["status"], "blocked")
        lab.plant.fail_read = None
        with self.opened() as lab:
            state = lab.runtime.response_snapshot()
            self.assertEqual(state["recovered_pending"], 1)
            row, = state["deliveries"]
            self.assertEqual(row["request_id"], first["request_id"])
            self.assertTrue(row["recovered"])
            self.assertEqual(row["state"], "pending")
            self.assertEqual(lab.propose()["status"], "already_commanded")
            lab.plant.actuators["details"][lab.name]["effective"] = 1.
            lab.advance(1)
            self.assertFalse(lab.runtime.response_snapshot()["deliveries"])
        with self.opened() as lab:
            self.assertFalse(lab.runtime.store.load(lab.now)[1])
            self.assertEqual(len(lab.plant.writes), 1)

    def test_unknown_target_is_not_replayed_or_forgotten_by_timeout(self):
        with self.opened() as lab, refuse_once(lab.plant, code=504) as posts:
            self.assertEqual(lab.propose()["status"], "delivery_unknown")
            self.assertEqual(len(posts), 1)
        with self.opened() as lab:
            lab.advance(100)
            self.assertEqual(lab.propose()["reason"], "PREVIOUS_DELIVERY_UNRESOLVED")
            self.assertTrue(lab.runtime.response_snapshot()["requires_attention"])
            self.assertEqual(lab.plant.writes, [])
            self.assertEqual(lab.runtime.command("rack2-alarm", 1)["status"], "applied")
            self.assertEqual(len(lab.plant.writes), 1)

    def test_old_target_confirmation_is_not_trusted_after_feedback_loss(self):
        with self.opened() as lab:
            lab.propose()
            self.assertFalse(lab.runtime.pending)
            lab.plant.actuators["details"][lab.name].pop("effective")
            lab.advance(1)
            self.assertIn(lab.name, lab.runtime.pending)
        with self.opened() as lab:
            self.assertEqual(lab.propose()["reason"], "PREVIOUS_DELIVERY_UNRESOLVED")
            self.assertEqual(len(lab.plant.writes), 1)

    def test_different_episode_never_inherits_a_delivery(self):
        with self.opened() as lab, refuse_once(lab.plant, code=504):
            lab.propose()
        lab.plant.episode = "new-episode"
        with self.opened() as lab:
            self.assertEqual(lab.runtime.store.load(lab.now), ("new-episode", {}, {}))
            self.assertFalse(lab.plant.writes)
            self.assertEqual(lab.propose()["status"], "applied")

    def test_cooldown_survives_restart_and_episode_change(self):
        with self.opened() as lab, refuse_once(lab.plant):
            self.assertEqual(lab.propose()["reason"], "CONTROLLER_RATE_LIMITED")
        lab.plant.episode = "new-episode"
        with self.opened() as lab:
            self.assertEqual(lab.propose()["reason"], "CONTROLLER_COOLDOWN")
            self.assertFalse(lab.plant.writes)
            lab.advance(61)
            self.assertEqual(lab.propose()["status"], "applied")

    def test_checkpoint_failed_before_post_stops_both_writers(self):
        with self.opened() as lab:
            with patch.object(lab.runtime.store, "save", side_effect=OSError("disk full")):
                self.assertEqual(lab.propose()["reason"], "RECOVERY_STORE_UNAVAILABLE")
            lab.plant.heat_rack()
            lab.advance(1)
            self.assertFalse(lab.runtime.respond_once())
            self.assertEqual(lab.propose()["reason"], "RECOVERY_STORE_UNAVAILABLE")
            health = lab.client.get("/proxy/health", headers=lab.operator)
            self.assertEqual(health.status_code, 503)
            self.assertEqual(health.get_json()["response_status"], "recovery_store_unavailable")
            self.assertEqual(lab.client.get("/proxy/live").status_code, 200)
            self.assertFalse(lab.plant.writes)

    def test_after_post_save_error_preserves_outcome_and_initial_checkpoint(self):
        with self.opened() as lab:
            save = lab.runtime.store.save

            def fail_after_post(*args):
                if lab.plant.writes:
                    raise OSError("disk full")
                save(*args)

            with patch.object(lab.runtime.store, "save", side_effect=fail_after_post):
                result = lab.propose()
            self.assertEqual(result["status"], "applied")
            self.assertEqual(result["recovery_warning"], "RECOVERY_STORE_UNAVAILABLE")
            self.assertEqual(lab.client.get("/proxy/health", headers=lab.operator).status_code, 503)
        with self.opened() as lab:
            row, = lab.runtime.response_snapshot()["deliveries"]
            self.assertEqual(row["outcome"], "delivery_unknown")
            self.assertEqual(row["request_id"], result["request_id"])
            self.assertEqual(lab.propose()["status"], "already_commanded")
            self.assertEqual(len(lab.plant.writes), 1)

    def test_slow_storage_releases_state_lock_and_expires_permission(self):
        with self.opened() as lab, ThreadPoolExecutor(1) as pool:
            save = lab.runtime.store.save
            concurrent_reads = []

            def slow(*args):
                concurrent_reads.append(pool.submit(lab.runtime.response_snapshot).result(2)["writer_active"])
                lab.now += 3
                save(*args)

            with patch.object(lab.runtime.store, "save", side_effect=slow):
                result = lab.propose()
            self.assertEqual(concurrent_reads, [True, True])
            self.assertEqual(result["reason"], "PRE_SEND_REVIEW_FAILED")
            self.assertFalse(lab.plant.writes)
            self.assertFalse(lab.runtime.store.load(lab.now)[1])

    def test_idle_cannot_erase_the_outstanding_target(self):
        with self.opened() as lab, refuse_once(lab.plant, code=504):
            lab.propose()
            get = lab.runtime._get
            with patch.object(lab.runtime, "_get", side_effect=lambda path:
                              {"status": "idle"} if path == "run/status" else get(path)):
                lab.advance(1)
                self.assertEqual(lab.client.get("/proxy/health", headers=lab.operator).status_code, 503)
                self.assertEqual(lab.propose()["reason"], "AWAITING_RECONCILIATION")
            lab.advance(1)
            self.assertEqual(lab.propose()["reason"], "PREVIOUS_DELIVERY_UNRESOLVED")
        with self.opened() as lab:
            self.assertIn(lab.name, lab.runtime.pending)
            self.assertFalse(lab.plant.writes)

    def test_audit_loss_blocks_both_writers_even_after_new_episode(self):
        with self.opened() as lab:
            with patch.object(lab.runtime, "audit", side_effect=OSError("disk full")):
                self.assertEqual(lab.propose()["reason"], "AUDIT_UNAVAILABLE")
            lab.plant.episode = "other"
            lab.plant.heat_rack()
            lab.advance(1)
            self.assertFalse(lab.runtime.respond_once())
            self.assertEqual(lab.propose()["reason"], "AUDIT_UNAVAILABLE")
            self.assertEqual(lab.client.get("/proxy/live").status_code, 200)
            health = lab.client.get("/proxy/health", headers=lab.operator)
            self.assertEqual(health.status_code, 503)
            self.assertEqual(health.get_json()["response_status"], "audit_unavailable")
            feed = lab.client.get("/aegis/decisions", headers=lab.operator).get_json()
            self.assertEqual(feed["audit_error"], "AUDIT_UNAVAILABLE")
            self.assertFalse(lab.plant.writes)

    def test_automatic_audit_failure_degrades_readiness_and_stops_agent(self):
        with self.opened() as lab:
            lab.plant.heat_rack()
            lab.advance(1)
            with patch.object(lab.runtime, "audit", side_effect=OSError("disk full")):
                self.assertFalse(lab.runtime.respond_once())
            self.assertEqual(lab.client.get("/proxy/health", headers=lab.operator).status_code, 503)
            self.assertEqual(lab.propose()["reason"], "AUDIT_UNAVAILABLE")
            self.assertFalse(lab.plant.writes)

    def test_post_audit_failure_keeps_acceptance_and_blocks_next_action(self):
        def fail_on_result(event):
            if event["event"] == "execution_result":
                raise OSError("disk full")

        with self.opened() as lab:
            lab.runtime.audit = fail_on_result
            result = lab.propose()
            self.assertEqual(result["status"], "applied")
            self.assertEqual(result["audit_warning"], "EXECUTION_AUDIT_WRITE_FAILED")
            self.assertEqual(lab.client.get("/proxy/health", headers=lab.operator).status_code, 503)
            self.assertEqual(lab.runtime.command("rack2-alarm", 1)["reason"], "AUDIT_UNAVAILABLE")
            self.assertEqual(len(lab.plant.writes), 1)

    def test_partial_jsonl_tail_does_not_destroy_next_record(self):
        log = self.db.parent / "audit.jsonl"
        log.write_bytes(b'{"truncated":"')
        audit = JsonlAudit(log)
        try:
            audit({"event": "new"})
        finally:
            audit.close()
        bad, new = log.read_bytes().splitlines()
        self.assertEqual(bad, b'{"truncated":"')
        self.assertEqual(json.loads(new), {"event": "new"})

    def test_missing_database_does_not_silently_reset_pending_state(self):
        with self.opened() as lab:
            self.db.rename(self.db.with_suffix(".backup"))
            self.assertEqual(lab.propose()["reason"], "RECOVERY_STORE_UNAVAILABLE")
            self.assertFalse(lab.plant.writes)
        with self.assertRaisesRegex(ValueError, "disappeared"):
            RecoveryStore(self.db, self.url)
        self.assertFalse(self.db.exists())
