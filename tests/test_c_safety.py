"""Executable counterexamples for C; no Ollama, plant, network or sleeping."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import unittest
from unittest.mock import patch

from c_safety import Command, Coordinator, Evidence, Plan, Policy, SnapshotStore, Step
from c_safety.kernel import DEVICES


def fixture(*, now=100., hot=True, powered=False):
    readings, quality = {}, {}
    for side in ("top", "bottom"):
        for kind, value in {"temperature": 70 if hot else 30, "smoke": 25 if hot else 0,
                            "power": 2 if powered else 0, "oxygen": 21, "gas_agent": 0}.items():
            name = f"rack5-{side}-{kind}"
            readings[name] = value
            quality[name] = {"status": "good", "sample_tick": int(now), "age_seconds": 0}
    details = {f"rack5-{d}": {"commanded": 0, "effective": 0., "faulted": False} for d in DEVICES}
    for device in ("alarm", "evac_light", "power_breaker"):
        details[f"rack5-{device}"].update(commanded=1, effective=1.)
    return Evidence(5, "run1", {"version": int(now), "readings": readings, "quality": quality},
                    {"details": details}, {"occupancy": "possibly_occupied"}, now, now, now)


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.policy, self.e = Policy(), fixture()

    def decide(self, device, value, evidence=None, now=100.):
        return self.policy.evaluate(f"rack5-{device}", value, evidence or self.e, now)

    def test_binary_numeric_contract(self):
        for value in (0, 1, 0., 1.):
            with self.subTest(value=value):
                self.assertEqual(Command.parse("rack5-alarm", value).value, int(value))
        for value in (True, False, "1", None, -1, 2, .5, float("nan"), float("inf"), 10**1000):
            with self.subTest(value=repr(value)[:20]):
                self.assertFalse(self.policy.evaluate("rack5-alarm", value, self.e, 100).allowed)

    def test_invalid_targets(self):
        for name in (None, 5, "rack0-alarm", "rack11-alarm", "rack05-alarm", "rack5-unknown",
                     "rack5-alarm/../../run/start", "rack5-alarm\n"):
            with self.subTest(name=name):
                self.assertEqual(self.policy.evaluate(name, 1, self.e, 100).code, "INVALID_COMMAND")

    def test_all_devices_and_both_directions_return_explicit_decisions(self):
        for device in DEVICES:
            for value in (0, 1):
                with self.subTest(device=device, value=value):
                    decision = self.decide(device, value)
                    self.assertIn(decision.outcome, ("allow", "block", "defer"))
                    self.assertTrue(decision.code)

    def test_warnings_do_not_depend_on_healthy_hazard_sensors(self):
        for d in ("alarm", "evac_light"):
            self.assertTrue(self.decide(d, 1, Evidence(5, "run1")).allowed)

    def test_wrong_rack_cannot_approve_even_warning(self):
        self.assertEqual(self.decide("alarm", 1, replace(self.e, rack_id=6)).code, "RACK_MISMATCH")

    def test_feedback_confirmation_is_not_clearance(self):
        for personnel in ({"occupancy": "possibly_occupied"}, {"egress_status": "feedback_confirmed"},
                          {"proposal_review": "checkable"}, {"occupancy": "clear"}):
            self.assertFalse(self.decide("gas_pump", 1, replace(self.e, personnel=personnel)).allowed)

    def test_water_requires_effective_not_just_commanded_breaker(self):
        self.e.actuators["details"]["rack5-power_breaker"]["effective"] = .6
        self.assertEqual(self.decide("sprinkler", 1).code, "POWER_NOT_CONFIRMED_OFF")

    def test_water_requires_low_power_in_both_positions(self):
        self.e.sensors["readings"]["rack5-bottom-power"] = .6
        self.assertFalse(self.decide("sprinkler", 1).allowed)

    def test_water_interlock_can_pass(self):
        self.assertTrue(self.decide("sprinkler", 1).allowed)

    def test_faulted_breaker_blocks_water(self):
        self.e.actuators["details"]["rack5-power_breaker"]["faulted"] = True
        self.assertFalse(self.decide("sprinkler", 1).allowed)

    def test_power_cut_waits_for_effective_egress_light(self):
        self.e.actuators["details"]["rack5-evac_light"]["effective"] = .6
        self.assertEqual(self.decide("power_breaker", 1).outcome, "defer")

    def test_unjustified_power_cut_blocked(self):
        self.assertEqual(self.decide("power_breaker", 1, fixture(hot=False)).code, "NO_HAZARD_FOR_POWER_CUT")

    def test_recovery_and_release_remain_explicitly_unsupported(self):
        for device, value in (("power_breaker", 0), ("door_lock", 1), ("alarm", 0),
                              ("evac_light", 0), ("sprinkler", 0)):
            with self.subTest(device=device):
                self.assertFalse(self.decide(device, value, fixture(hot=False)).allowed)

    def test_hvac_smoke_interlock(self):
        self.assertFalse(self.decide("hvac", 1).allowed)
        self.assertTrue(self.decide("hvac", 0).allowed)
        self.assertTrue(self.decide("hvac", 1, fixture(hot=False)).allowed)

    def test_ventilation_not_approved_by_gas_off_alone(self):
        self.assertFalse(self.decide("exhaust_fan", 1).allowed)

    def test_stale_missing_future_and_old_sample_all_fail(self):
        for status in ("stale", "missing", "good"):
            e = fixture()
            e.sensors["quality"]["rack5-top-smoke"].update(status=status, age_seconds=3)
            self.assertFalse(self.decide("sprinkler", 1, e).allowed)
        self.assertFalse(self.decide("sprinkler", 1, now=99).allowed)
        self.assertFalse(self.decide("sprinkler", 1, now=102).allowed)

    def test_receipt_age_and_upstream_age_add(self):
        self.e.sensors["quality"]["rack5-top-smoke"]["age_seconds"] = 1.5
        self.assertFalse(self.decide("sprinkler", 1, now=100.6).allowed)

    def test_one_fresh_channel_is_not_complete_hazard_evidence(self):
        del self.e.sensors["quality"]["rack5-bottom-smoke"]
        self.assertEqual(self.decide("sprinkler", 1).code, "HAZARD_EVIDENCE_INCOMPLETE")


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.store = SnapshotStore("run1")

    def test_detached_on_publish_and_read(self):
        e = fixture()
        self.store.publish(e)
        e.sensors["readings"].clear()
        snapshot = self.store.current(5)
        snapshot.sensors["readings"].clear()
        self.assertTrue(self.store.current(5).sensors["readings"])

    def test_repeated_tick_does_not_become_fresh_again(self):
        e = fixture()
        self.store.publish(e)
        self.store.publish(replace(e, sensor_received_at=103, actuator_received_at=103))
        self.assertIsNone(self.store.current(5).pair("smoke", 103, 2))

    def test_changed_value_on_same_tick_is_rejected_as_stale(self):
        self.store.publish(fixture())
        e = fixture()
        e.sensors["readings"]["rack5-top-smoke"] = 0
        self.store.publish(e)
        self.assertIsNone(self.store.current(5).pair("smoke", 100, 2))

    def test_regressions_and_epoch_mismatch_rejected(self):
        self.store.publish(fixture())
        for e in (fixture(now=99), replace(fixture(), epoch="other")):
            with self.assertRaises(ValueError):
                self.store.publish(e)

    def test_reset_clears_evidence(self):
        self.store.publish(fixture())
        self.store.reset("run2")
        self.assertFalse(self.store.current(5).sensors)


class FakeTransport:
    def __init__(self, reply=None, error=False):
        self.calls = []
        self.reply, self.error = reply or {"status": "applied"}, error

    def send(self, command):
        self.calls.append(command)
        if self.error:
            raise TimeoutError("May already have executed")
        return self.reply


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.
        self.store, self.transport = SnapshotStore("run1"), FakeTransport()
        self.store.publish(fixture())
        self.c = Coordinator(self.store, self.transport, clock=lambda: self.now, dry_run=False)

    def submit(self, request_id="r1", device="alarm", value=1, **kwargs):
        return self.c.submit(request_id, f"rack5-{device}", value, epoch="run1", **kwargs)

    def confirm(self, device="alarm", value=1):
        self.now += 1
        e = fixture(now=self.now)
        e.actuators["details"][f"rack5-{device}"].update(commanded=value, effective=float(value))
        self.store.publish(e)

    def test_dry_run_is_default_and_never_writes(self):
        c = Coordinator(self.store, self.transport, clock=lambda: 100.)
        self.assertEqual(c.submit("r", "rack5-alarm", 1, epoch="run1")["status"], "dry_run")
        self.assertEqual(self.transport.calls, [])

    def test_automatic_writes_default_off(self):
        self.assertEqual(self.submit(automatic=True)["code"], "AUTOMATION_NOT_AUTHORIZED")
        self.assertFalse(self.transport.calls)

    def test_rejected_command_never_reaches_transport(self):
        self.assertEqual(self.submit(device="gas_pump")["status"], "blocked")
        self.assertFalse(self.transport.calls)

    def test_acknowledgement_is_not_effective_confirmation(self):
        self.assertEqual(self.submit()["status"], "submitted")
        self.assertEqual(self.c.poll("r1")["status"], "submitted")
        self.confirm()
        self.assertEqual(self.c.poll("r1")["status"], "confirmed")

    def test_duplicate_concurrent_requests_only_write_once(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.submit(), range(30)))
        self.assertEqual(len(self.transport.calls), 1)
        self.assertTrue(all(r["status"] == "submitted" for r in results))

    def test_id_collision_rejected(self):
        self.submit()
        with self.assertRaises(ValueError):
            self.submit(device="evac_light")

    def test_conflicting_request_reserved_until_confirmation(self):
        self.submit()
        self.assertEqual(self.submit("r2", "sprinkler")["code"], "RACK_HAS_UNRESOLVED_WRITE")

    def test_independent_egress_actions_not_blocked_by_unconfirmed_peer(self):
        self.submit()
        self.assertEqual(self.submit("r2", "evac_light")["status"], "submitted")
        self.assertEqual(len(self.transport.calls), 2)

    def test_transport_timeout_never_retried(self):
        self.transport.error = True
        self.assertEqual(self.submit()["status"], "unknown")
        self.submit()
        self.now += 6
        self.assertEqual(self.c.poll("r1")["status"], "unknown")
        self.assertEqual(self.submit("r2")["code"], "RACK_HAS_UNRESOLVED_WRITE")
        self.assertEqual(len(self.transport.calls), 1)
        self.confirm()
        self.assertEqual(self.c.poll("r1")["status"], "confirmed")

    def test_upstream_block_is_not_success(self):
        self.transport.reply = {"status": "blocked"}
        self.assertEqual(self.submit()["status"], "rejected")

    def test_malformed_upstream_ack_stays_unknown(self):
        self.transport.reply = {"status": "ok"}
        self.assertEqual(self.submit()["status"], "unknown")

    def test_faulted_feedback_does_not_confirm(self):
        self.submit()
        self.confirm()
        e = self.store.current(5)
        e.actuators["details"]["rack5-alarm"]["faulted"] = True
        self.store.publish(e)
        self.assertEqual(self.c.poll("r1")["status"], "submitted")

    def test_dispatch_reevaluates_expired_evidence(self):
        self.now = 103
        self.assertEqual(self.submit(device="sprinkler")["code"], "HAZARD_EVIDENCE_INCOMPLETE")
        self.assertFalse(self.transport.calls)

    def test_policy_error_fails_closed(self):
        with patch.object(self.c.policy, "evaluate", side_effect=RuntimeError):
            self.assertEqual(self.submit()["code"], "POLICY_ERROR")
        self.assertFalse(self.transport.calls)

    def test_audit_failure_prevents_dispatch(self):
        self.c.audit = lambda _: (_ for _ in ()).throw(OSError())
        self.assertEqual(self.submit()["code"], "AUDIT_UNAVAILABLE")
        self.assertFalse(self.transport.calls)

    def test_slow_audit_cannot_extend_approval_lifetime(self):
        def audit(event):
            if event["event"] == "dispatch_intent":
                self.now += 1
        self.c.audit = audit
        self.assertEqual(self.submit()["code"], "DECISION_EXPIRED")
        self.assertFalse(self.transport.calls)

    def test_reset_cancels_old_pending_commands(self):
        self.submit()
        self.c.reset_epoch("run2")
        self.assertEqual(self.c.poll("r1")["status"], "cancelled")
        self.assertEqual(self.submit("r2")["code"], "EPISODE_MISMATCH")

    def test_full_ledger_fails_without_losing_deduplication(self):
        self.c.max_requests = 1
        self.submit()
        with self.assertRaises(RuntimeError):
            self.submit("r2")
        self.submit()
        self.assertEqual(len(self.transport.calls), 1)

    def test_signaling_plan_confirms_steps_without_replaying_gas(self):
        e = self.store.current(5)
        d = self.c.policy.evaluate("rack5-gas_pump", 1, e, self.now)
        p = Plan.signaling("plan1", e, d)
        self.c.automatic_actions = frozenset({("alarm", 1), ("evac_light", 1)})
        self.assertEqual(self.c.advance(p), "running")
        self.confirm()
        self.assertEqual(self.c.advance(p), "running")
        self.assertEqual(self.c.advance(p), "running")
        self.confirm("evac_light")
        self.assertEqual(self.c.advance(p), "confirmed")
        self.assertEqual([c.device for c in self.transport.calls], ["alarm", "evac_light"])

    def test_plan_does_not_run_without_explicit_permission(self):
        p = Plan("p", "run1", (Step("rack5-alarm", 1),))
        self.assertEqual(self.c.advance(p), "failed")
        self.assertFalse(self.transport.calls)

    def test_arbitrary_automatic_plan_cannot_enable_gas(self):
        self.c.automatic_actions = frozenset({("gas_pump", 1)})
        p = Plan("p", "run1", (Step("rack5-gas_pump", 1),))
        self.assertEqual(self.c.advance(p), "failed")
        self.assertFalse(self.transport.calls)

    def test_fallback_rechecks_hazard_before_new_step(self):
        p = Plan("p", "run1", (Step("rack5-alarm", 1),))
        self.c.automatic_actions = frozenset({("alarm", 1)})
        self.now = 103
        self.assertEqual(self.c.advance(p), "cancelled")
        self.assertFalse(self.transport.calls)

    def test_egress_plan_stops_observed_gas_then_unlocks(self):
        e = fixture()
        e.actuators["details"]["rack5-gas_pump"].update(commanded=1, effective=1.)
        d = self.c.policy.evaluate("rack5-gas_pump", 1, e, 100.)
        p = Plan.egress("p", e, d, 100.)
        self.assertEqual([(x.name, x.value) for x in p.steps], [
            ("rack5-gas_pump", 0), ("rack5-door_lock", 0),
            ("rack5-alarm", 1), ("rack5-evac_light", 1)])

    def test_failed_gas_stop_does_not_prevent_unlock_or_warnings(self):
        from c_safety.proxy import AUTO_EGRESS
        self.c.automatic_actions = AUTO_EGRESS
        e = fixture()
        e.actuators["details"]["rack5-gas_pump"].update(commanded=1, effective=1.)
        self.store.publish(e)
        d = self.c.policy.evaluate("rack5-gas_pump", 1, e, 100.)
        p = Plan.egress("p", e, d, 100.)
        self.transport.error = True
        self.assertEqual(self.c.advance(p), "running")
        self.assertEqual({x.device for x in self.transport.calls}, {"gas_pump", "door_lock", "alarm", "evac_light"})

    def test_slow_gas_stop_does_not_cancel_other_admitted_egress_actions(self):
        from c_safety.proxy import AUTO_EGRESS
        self.c.automatic_actions = AUTO_EGRESS
        e = fixture()
        e.actuators["details"]["rack5-gas_pump"].update(commanded=1, effective=1.)
        self.store.publish(e)
        d = self.c.policy.evaluate("rack5-gas_pump", 1, e, 100.)
        p = Plan.egress("p", e, d, 100.)
        def slow_send(cmd):
            self.transport.calls.append(cmd)
            if cmd.device == "gas_pump":
                self.now += 3
                raise TimeoutError()
            return {"status": "applied"}
        self.transport.send = slow_send
        self.c.advance(p)
        self.assertEqual(len(self.transport.calls), 4)

    def test_invalid_later_plan_step_cannot_partially_dispatch(self):
        self.c.automatic_actions = frozenset({("alarm", 1)})
        p = Plan("p", "run1", (Step("rack5-alarm", 1), Step("rack5-gas_pump", 1)), best_effort=True)
        self.assertEqual(self.c.advance(p), "failed")
        self.assertFalse(self.transport.calls)


class ProxyTests(unittest.TestCase):
    def setUp(self):
        from c_safety.proxy import create_app
        self.store, self.transport = SnapshotStore("run1"), FakeTransport()
        self.store.publish(fixture())
        self.transport.read = lambda path, params=None: {"path": path}
        self.c = Coordinator(self.store, self.transport, clock=lambda: 100.)
        self.app = create_app(self.c, "fixture-only-token")
        self.client = self.app.test_client()
        self.headers = {"Authorization": "Bearer fixture-only-token"}

    def test_missing_and_incorrect_auth_never_write(self):
        for headers in ({}, {"Authorization": "Bearer wrong"}):
            self.assertEqual(self.client.post("/actuator/rack5-alarm/command", json={"value": 1}, headers=headers).status_code, 401)
        self.assertFalse(self.transport.calls)

    def test_read_allowlist(self):
        self.assertEqual(self.client.get("/capabilities", headers=self.headers).status_code, 200)
        self.assertEqual(self.client.get("/dashboard/state", headers=self.headers).status_code, 403)

    def test_admin_post_has_no_passthrough(self):
        for path in ("/run/start", "/simulate/scenario", "/simulation/tick"):
            self.assertIn(self.client.post(path, json={}, headers=self.headers).status_code, (404, 405))
        self.assertFalse(self.transport.calls)

    def test_dry_run_command_response(self):
        r = self.client.post("/actuator/rack5-alarm/command", json={"value": 1.}, headers=self.headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json["status"], "dry_run")
        self.assertFalse(self.transport.calls)

    def test_blocked_gas_proposes_but_does_not_execute_fallback(self):
        r = self.client.post("/actuator/rack5-gas_pump/command", json={"value": 1}, headers=self.headers)
        self.assertEqual(r.json["status"], "blocked")
        self.assertEqual(len(self.app.extensions["c_safety"]["plans"]), 1)
        self.assertFalse(self.transport.calls)

    def test_invalid_json_bool_and_extra_fields_blocked(self):
        for payload in ([], {}, {"value": True}, {"value": 1, "target": "other"}):
            r = self.client.post("/actuator/rack5-alarm/command", json=payload, headers=self.headers)
            self.assertEqual(r.status_code, 400)
        self.assertFalse(self.transport.calls)

    def test_request_id_deduplicates_http_writes(self):
        self.c.dry_run = False
        headers = {**self.headers, "X-Request-ID": "same"}
        for _ in range(2):
            self.client.post("/actuator/rack5-alarm/command", json={"value": 1}, headers=headers)
        self.assertEqual(len(self.transport.calls), 1)

    def test_read_failure_is_sanitized(self):
        self.transport.read = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("do not reveal fixture-only-token"))
        response = self.client.get("/capabilities", headers=self.headers)
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("fixture-only-token", response.get_data(as_text=True))

    def test_supervisor_requires_permission_and_fresh_evidence(self):
        from c_safety.proxy import supervise
        self.client.post("/actuator/rack5-gas_pump/command", json={"value": 1}, headers=self.headers)
        supervise(self.app)
        self.assertFalse(self.transport.calls)
        self.assertEqual(next(iter(self.app.extensions["c_safety"]["plans"].values())).status, "failed")


class AdapterTests(unittest.TestCase):
    def test_template_hook_does_not_read_plant(self):
        from c_safety.template import example_command_decision
        class NoNetwork:
            def __getattr__(self, key):
                raise AssertionError("No plant calls in decision hook")
        self.assertTrue(example_command_decision("rack5-alarm", 1., NoNetwork())[0])
        self.assertFalse(example_command_decision("rack5-gas_pump", 1, NoNetwork())[0])
        self.assertFalse(example_command_decision(None, True, NoNetwork())[0])

    def test_transport_sends_fixed_target_and_never_retries(self):
        from c_safety.proxy import ControllerTransport
        t = ControllerTransport("http://127.0.0.1:6060", "fixture-only-token")
        with patch("c_safety.proxy.requests.post", side_effect=TimeoutError()) as send:
            with self.assertRaises(TimeoutError):
                t.send(Command.parse("rack5-alarm", 1))
            self.assertEqual(send.call_count, 1)
            self.assertEqual(send.call_args.args[0], "http://127.0.0.1:6060/actuator/rack5-alarm/command")

    def test_transport_rejects_nonlocal_configuration(self):
        from c_safety.proxy import ControllerTransport
        for url in ("https://example.org", "http://127.0.0.1:6060@evil.example", "http://127.0.0.1:6060/path"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                ControllerTransport(url, "fixture-only-token")

    def test_offline_demo_never_uses_network(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from c_safety.demo import main
        with patch("requests.post", side_effect=AssertionError("No network")), redirect_stdout(StringIO()):
            events = main()
        self.assertEqual(events[0]["reason_code"], "GAS_CLEARANCE_UNVERIFIED")
        self.assertEqual(events[-1]["outcome"], "block")


if __name__ == "__main__":
    unittest.main()
