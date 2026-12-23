"""Offline checks for process ownership, heartbeat timeouts and startup sequencing."""
from pathlib import Path
import os
from tempfile import TemporaryDirectory
from threading import Event
from time import sleep
import unittest
from unittest.mock import Mock, patch

import proxy_app
from scripts.delivery_lab import Lab
from scripts.export_proxy_audit import export_audit
from scripts.supervise_proxy import monitor, supervise


def hang_or_finish(sender, directory):
    # The first worker is alive, but only its sampler is healthy.
    path = Path(directory) / "attempts"
    if not path.exists():
        path.write_text("1")
        while True:
            sender.send("sample")
            sleep(.05)
    path.write_text(path.read_text() + "2")


def persistent_fault(sender, directory):
    with (Path(directory) / "faults").open("a") as out:
        out.write("x")
    raise SystemExit(17)


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory()))

    def test_stalled_responder_requires_replacement_even_while_sampling(self):
        self.assertEqual(supervise(hang_or_finish, (self.base,), delay=.01, timeout=2, max_restarts=1), 0)
        self.assertEqual((self.base / "attempts").read_text(), "12")

    def test_repeated_faults_stop_after_budget(self):
        self.assertEqual(supervise(persistent_fault, (self.base,), delay=.01, max_restarts=1), 1)
        self.assertEqual((self.base / "faults").read_text(), "xx")

    def test_monitor_accepts_disabled_responder_and_detects_writer_timeout(self):
        for pulse, expected in (("sample_only", True), ("sample", False), (("writer", 30.), False)):
            with self.subTest(pulse=pulse):
                child, pipe = Mock(exitcode=0), Mock()
                child.is_alive.side_effect = [True, False]
                pipe.recv.return_value = pulse
                with patch("scripts.supervise_proxy.monotonic", return_value=31.) as clock:
                    clock.side_effect = iter([0., 31., 31., 31.])
                    self.assertEqual(monitor(child, pipe, Event(), 30.), expected)

    def test_unavailable_controller_still_produces_both_worker_heartbeats(self):
        with Lab().open(poll_interval=.01) as lab:
            sample, response = Event(), Event()
            lab.plant.fail_read = "/run/status"

            def beat(worker):
                if worker == "sample":
                    sample.set()
                if worker == "response":
                    response.set()

            lab.runtime.start(beat)
            try:
                self.assertTrue(sample.wait(2))
                self.assertTrue(response.wait(2))
                self.assertEqual(lab.client.get("/proxy/health", headers=lab.operator).status_code, 503)
            finally:
                lab.runtime.stop()
            self.assertFalse(lab.plant.writes)

    def test_bind_failure_prevents_sampling_and_does_not_poison_audit_export(self):
        audit = self.base / "audit.jsonl"
        env = dict(CONTROLLER_AUTH_TOKEN="offline", PROXY_AGENT_TOKEN="lab-agent", PROXY_OPERATOR_TOKEN="lab-operator",
                   PROXY_AUDIT_LOG=str(audit), PROXY_RECOVERY_DB=str(self.base / "state.sqlite3"))
        with patch.dict(os.environ, env, clear=True), patch.object(proxy_app, "load_dotenv"), \
                patch.object(proxy_app.logging, "basicConfig"), \
                patch.object(proxy_app, "make_server", side_effect=OSError("busy")), \
                patch.object(proxy_app.ProxyRuntime, "start") as start:
            with self.assertRaisesRegex(OSError, "busy"):
                proxy_app.main()
            start.assert_not_called()
        result = export_audit(audit, self.base / "export.jsonl", "test-episode")
        self.assertEqual(result["proxy_audit_request_count"], 0)
        self.assertNotIn("malformed", str(result["proxy_audit_warnings"]))

    def test_startup_uses_real_store_and_reconciles_on_second_launch(self):
        # Exercise main and real sampler thread. Replace only the server socket and upstream transport.
        from contextlib import nullcontext
        lab = Lab()
        env = dict(CONTROLLER_AUTH_TOKEN="lab-controller", PROXY_AGENT_TOKEN="lab-agent", PROXY_OPERATOR_TOKEN="lab-operator",
                   PROXY_AUDIT_LOG=str(self.base / "audit.jsonl"), PROXY_AUTO_RESPONSE="0",
                   PROXY_POLL_INTERVAL_SECONDS="10", PROXY_RECOVERY_DB=str(self.base / "state.sqlite3"))
        results = []

        def bind(host, port, app, **kwargs):
            def serve():
                self.assertTrue(sampled.wait(3))
                lab.client = app.test_client()
                health = lab.client.get("/proxy/health", headers=lab.operator).get_json()
                self.assertTrue(health["recovery_enabled"])
                self.assertTrue(health["ready"])
                results.append((health["recovered_pending"], lab.propose()["status"]))
            return nullcontext(Mock(serve_forever=serve))

        with patch.dict(os.environ, env, clear=True), patch.object(proxy_app, "load_dotenv"), \
                patch.object(proxy_app.logging, "basicConfig"), patch.object(proxy_app, "make_server", bind), \
                patch.object(proxy_app.requests.Session, "request", side_effect=lab.plant.request):
            for _ in range(2):
                sampled = Event()
                proxy_app.main(heartbeat=lambda worker: sampled.set() if worker == "sample_only" else None)
        self.assertEqual(results, [(0, "applied"), (1, "already_commanded")])
        self.assertEqual(len(lab.plant.writes), 1)
        result = export_audit(self.base / "audit.jsonl", self.base / "export.jsonl", lab.plant.episode)
        self.assertEqual(result["proxy_audit_status"], "exported")
        self.assertEqual(result["proxy_audit_request_count"], 2)
