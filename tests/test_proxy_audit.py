"""Audit evidence and failure semantics with the offline Controller only."""
from contextlib import ExitStack
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from proxy_app import ProxyRuntime, Settings, create_app
from proxy_audit import AuditWriteError, JsonlAudit
from test_proxy_app import FakeController


class ProxyAuditTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.plant = FakeController()
        self.runtime = ProxyRuntime(Settings(controller_url="http://controller.invalid", token="test-token",
                     agent_token="test-agent", operator_token="test-operator"),
                                    transport=self.plant, audit=self.events.append)
        self.client = create_app(self.runtime).test_client()
        self.assertTrue(self.runtime.sample_once())

    def command(self, name="rack5-alarm"):
        return self.client.post(f"/actuator/{name}/command", json={"value": 1},
                                headers={"Authorization": "Bearer test-agent",
                                         "X-Request-ID": "untrusted-client-id"})

    def observe_fire(self):
        self.plant.heat_rack()
        self.plant.sensors["version"] += 1
        for row in self.plant.sensors["quality"].values():
            row["sample_tick"] += 1
        self.assertTrue(self.runtime.sample_once())

    def test_saved_request_links_exact_observation_review_and_pending_result(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "audit.jsonl"
            sink = JsonlAudit(path)
            self.runtime.audit = sink
            try:
                response = self.command()
                # flush makes the records available while Proxy remains alive.
                events = [json.loads(line) for line in path.read_text().splitlines()]
            finally:
                sink.close()
        result = response.get_json()
        request_id = result["request_id"]
        self.assertNotEqual(request_id, "untrusted-client-id")
        self.assertEqual(response.headers["X-Request-ID"], request_id)
        self.assertEqual({event["request_id"] for event in events}, {request_id})
        self.assertEqual(len({event["event_id"] for event in events}), len(events))
        self.assertEqual(events[0]["event"], "request_received")
        self.assertEqual(events[-1]["event"], "proxy_command")
        observation = next(e["observation"] for e in events if e["event"] == "b_review")
        self.assertEqual(observation["sensors"]["version"], 100)
        self.assertIn("sample_tick", observation["sensors"]["quality"]["rack5-top-temperature"])
        c_review = next(e for e in events if e["event"] == "c_allow")
        self.assertEqual(c_review["phase"], "proposal")
        self.assertEqual(c_review["observation_ref"]["sensor_received_monotonic"],
                         observation["sensor_received_monotonic"])
        self.assertEqual(events[-1]["result"]["feedback"], "pending")
        self.assertEqual(events[-1]["result"]["status"], "applied")
        self.assertNotIn("test-token", json.dumps(events))

    def test_alarm_preserves_raw_proposal_and_normalizes_the_single_write(self):
        # 1.0 是合法输入。请求日志保留原值，真正写出去的命令使用整数。
        reply = self.client.post("/actuator/rack5-alarm/command", json={"value": 1.0},
                                 headers={"Authorization": "Bearer test-agent"})
        self.assertEqual(reply.get_json()["status"], "applied")
        self.assertEqual([e["event"] for e in self.events], [
            "request_received", "request_context", "b_review", "c_allow",
            "c_allow", "execution_result", "proxy_command",
        ])
        for event in (self.events[0], self.events[-1]):
            self.assertIs(type(event["command"]["value"]), float)
        write, = self.plant.writes
        self.assertIs(type(write[2]["json"]["value"]), int)
        self.assertEqual(write[2]["json"]["value"], 1)

    def test_feedback_resampling_does_not_overwrite_decision_evidence(self):
        send = self.plant.request
        def advance_after_write(method, url, **kwargs):
            reply = send(method, url, **kwargs)
            if method == "POST":
                self.plant.sensors["version"] += 1
                for row in self.plant.sensors["quality"].values():
                    row["sample_tick"] += 1
            return reply
        with patch.object(self.plant, "request", side_effect=advance_after_write):
            self.command()
        self.assertEqual(self.runtime.sensors["version"], 101)
        for event in self.events:
            if event["event"] == "c_allow":
                self.assertEqual(event["observation_ref"]["source_version"], 100)
            if event["event"] == "b_review":
                self.assertEqual(event["observation"]["source_version"], 100)

    def test_replacement_actions_share_request_and_keep_original_refusal(self):
        self.observe_fire()
        result = self.command("rack5-gas_pump").get_json()
        self.assertTrue(result["original_blocked"])
        self.assertEqual(result["decision"], "replace")
        sent = [e for e in self.events if e["event"] == "execution_result"]
        self.assertTrue(sent)
        self.assertEqual({e["request_id"] for e in self.events}, {result["request_id"]})
        self.assertNotIn("rack5-gas_pump", [e["command"]["name"] for e in sent])
        self.assertEqual(self.events[-1]["result"]["replacement_results"], result["replacement_results"])

    def test_audit_failure_before_execution_never_writes_device(self):
        for fail_event in ("request_received", "b_review", "c_allow"):
            with self.subTest(fail_event=fail_event):
                # Each audit fault latches until startup. Exercise all three failure sites independently.
                seen = []
                def fail(event):
                    seen.append(event["event"])
                    if event["event"] == fail_event:
                        raise OSError("simulated disk failure")
                runtime = ProxyRuntime(self.runtime.settings, transport=self.plant, audit=fail)
                self.assertTrue(runtime.sample_once())
                result = runtime.command("rack5-alarm", 1)
                self.assertIn(fail_event, seen)
                self.assertEqual(result["status"], "blocked")
                self.assertIn("AUDIT", result["reason"])
                self.assertEqual(self.plant.writes, [])

    def test_audit_failure_after_execution_preserves_acceptance_and_never_retries(self):
        def fail_after_write(event):
            if event["event"] in ("execution_result", "proxy_command"):
                raise OSError("simulated disk failure")
        self.runtime.audit = fail_after_write
        result = self.command().get_json()
        self.assertEqual(result["status"], "applied")
        self.assertEqual(result["feedback"], "pending")
        self.assertEqual(result["audit_warning"], "FINAL_AUDIT_WRITE_FAILED")
        self.assertEqual(len(self.plant.writes), 1)

    def test_later_replacement_audit_failure_preserves_earlier_execution(self):
        self.observe_fire()
        def fail_later(event):
            if event["event"] == "b_review" and self.plant.writes:
                raise OSError("disk became full")
            self.events.append(event)
        self.runtime.audit = fail_later
        result = self.command("rack5-gas_pump").get_json()
        self.assertEqual(result["decision"], "replace")
        self.assertEqual(len(self.plant.writes), 1)
        self.assertEqual(result["replacement_results"][0]["status"], "applied")
        self.assertEqual(result["replacement_results"][-1]["reason"], "AUDIT_UNAVAILABLE")

    def test_timeout_is_logged_as_unknown_not_failed_or_effective(self):
        self.plant.timeout_write = True
        result = self.command().get_json()
        self.assertEqual(result["status"], "delivery_unknown")
        self.assertEqual(self.events[-1]["result"]["status"], "delivery_unknown")
        self.assertEqual(len(self.plant.writes), 1)

    def test_slow_b_audit_cannot_extend_evidence_lifetime(self):
        now = [1000.]
        with ExitStack() as stack:
            for module in ("proxy_app", "b_risk.b_assessment", "b_risk.interlock",
                           "b_risk.occupancy_risk", "b_risk.risk_estimator",
                           "a_continuous_observation.observation_service"):
                stack.enter_context(patch(f"{module}.monotonic", new=lambda: now[0]))
            self.runtime = ProxyRuntime(self.runtime.settings, transport=self.plant)
            self.runtime.c.clock = lambda: now[0]
            self.runtime.sample_once()
            def slow(event):
                if event["event"] == "b_review":
                    now[0] += 3
            self.runtime.audit = slow
            result = self.runtime.command("rack5-alarm", 1)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(self.plant.writes, [])

    def test_audit_sink_redacts_token_in_nested_evidence(self):
        self.runtime._emit({"event": "test", "nested": {"reason": "failed: test-token"}})
        self.assertNotIn("test-token", json.dumps(self.events))
        self.assertIn("[redacted]", json.dumps(self.events))

    def test_partial_write_latches_sink_failure(self):
        class BrokenFile:
            def __init__(self):
                self.calls = 0
            def write(self, line):
                self.calls += 1
                raise OSError("partial write")
        with TemporaryDirectory() as directory:
            sink = JsonlAudit(Path(directory) / "audit.jsonl")
            broken = BrokenFile()
            try:
                with patch.object(sink, "_file", broken):
                    for _ in range(2):
                        with self.assertRaises(AuditWriteError):
                            sink({"event": "test"})
                self.assertEqual(broken.calls, 1)
            finally:
                sink.close()


if __name__ == "__main__":
    unittest.main()
