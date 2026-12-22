"""Accounting and timing of offline-only observations."""
import unittest
from scripts.asset_diagnostics import AssetTrace, summarize


def score(peak):
    return {"racks": [{"rack_id": 1, "hardware_loss": round(peak, 3)}],
            "asset_score": round(100 * (1 - peak), 2)}


class AssetTraceTests(unittest.TestCase):
    def test_only_the_highest_combined_loss_is_latched(self):
        trace = AssetTrace([1])
        trace.record(1, 120, 0, .1, 0, 0)
        trace.record(1, 120, .5, .3, .5, .99)
        trace.record(1, 180, 0, .25, 0, .95)
        report = trace.finish(score(.3), [], 3)
        self.assertEqual(report["first_tick_heat"], 10)
        self.assertEqual(report["later_heat"], 15)
        self.assertEqual(report["water_increment"], 5)
        rack = report["damaged_racks"][0]
        self.assertEqual((rack["peak_loss_tick"], rack["hottest_tick"]), (1, 2))
        self.assertEqual(rack["loaded_water"], [])
        self.assertEqual(summarize([{"asset_diagnostics": report}])["wet_without_recorded_fire_event"], 1)

    def test_overlapping_water_and_load_and_a_repeat_event(self):
        trace = AssetTrace([1])
        trace.record(1, 90, 0, .225, .5, .97)
        trace.record(1, 100, .501, 1, .6, 0)
        events = [dict(tick=0, rack_id=1, event="suppressed_by_water"),
                  dict(tick=1, rack_id=1, event="fire_smouldering")]
        report = trace.finish(score(1.), events, 2)
        rack = report["damaged_racks"][0]
        self.assertEqual(rack["subsequent_smoulder_tick"], 1)
        self.assertEqual(rack["loaded_water"], [dict(tick=1, power=.501, breaker=0)])
        self.assertEqual(rack["first_water_tick"], 0)
        self.assertEqual(report["water_increment"], 95)

    def test_heat_can_saturate_the_score_before_water(self):
        trace = AssetTrace([1])
        trace.record(1, 550, 4, 1, 0, 0)
        trace.record(1, 90, .1, .225, .9, .98)
        report = trace.finish(score(1.), [], 2)
        self.assertEqual(report["first_tick_heat"], 100)
        self.assertEqual(report["water_increment"], 0)

    def test_bad_evidence_or_score_cannot_silently_change_the_split(self):
        trace = AssetTrace([1])
        with self.assertRaises(ValueError):
            trace.record(1, 20, 0, .3, 0, 0)
        trace.record(1, 20, 0, 0, 0, 0)
        with self.assertRaises(ValueError):
            trace.finish(score(0), [], 2)
        with self.assertRaises(ValueError):
            trace.finish(score(.2), [], 1)
        self.assertEqual(trace.finish(score(0), [], 1)["damaged_racks"], [])


class LowSmokeTrialTests(unittest.TestCase):
    def setUp(self):
        from scripts.low_smoke_trial import with_low_smoke_veto
        self.plan = with_low_smoke_veto(lambda *args: {"defer_water": False})

    def veto(self, tick, *, temp=65, smoke=1, isolated=True, water=0, projected=False, rack=1):
        channels = {f"rack{rack}-{side}-{kind}": {"state": "fresh", "measured_value": value}
                    for kind, value in (("temperature", temp), ("smoke", smoke)) for side in ("top", "bottom")}
        view = dict(rack_id=rack, sensor_evidence=dict(channels=channels),
                    signals=dict(sprinkler=dict(commanded=water, effective=water, faulted=False)),
                    power_isolation_confirmed=isolated, hazard_projected=projected)
        return self.plan(view, {}, [], None, {}, tick)["defer_water"]

    def test_trial_time_is_bounded_and_rack_local(self):
        self.assertTrue(self.veto(5))
        self.assertTrue(self.veto(19))
        self.assertFalse(self.veto(20))
        self.assertTrue(self.veto(20, rack=2))
        self.assertFalse(self.veto(21, temp=54))
        self.assertTrue(self.veto(22))

    def test_trial_does_not_defer_escalation_or_touch_running_water(self):
        for inputs in (dict(temp=75), dict(smoke=2), dict(isolated=False), dict(projected=True),
                       dict(water=1), dict(smoke=None)):
            self.assertFalse(self.veto(4, **inputs))
