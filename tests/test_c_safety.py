"""Current C rules and evidence-cache tests; no live Controller required."""
from dataclasses import replace
import unittest

from c_safety_decision import Command, Evidence, Policy, SnapshotStore
from c_safety_decision.kernel import DEVICES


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
                              ("evac_light", 0)):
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

    def test_nested_quality_feedback_and_personnel_cannot_mutate_the_store(self):
        source = fixture()
        source.personnel["regions"] = [{"active": [1]}]
        self.store.publish(source)
        for data in (source, self.store.current(5)):
            data.sensors["quality"]["rack5-top-smoke"].clear()
            data.actuators["details"]["rack5-alarm"].clear()
            data.personnel["regions"][0]["active"].clear()
        stored = self.store.current(5)
        self.assertEqual(stored.sensors["quality"]["rack5-top-smoke"]["status"], "good")
        self.assertIs(stored.actuators["details"]["rack5-alarm"]["faulted"], False)
        self.assertEqual(stored.personnel["regions"], [{"active": [1]}])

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


if __name__ == "__main__":
    unittest.main()
