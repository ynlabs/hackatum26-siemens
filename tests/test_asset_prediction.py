"""Public observation forecasts, safety boundaries, and offline lead-time accounting."""
import unittest

from b_risk.asset_prediction import AssetPredictor
from scripts.asset_diagnostics import AssetTrace
from c_safety_decision.kernel import Policy
from scripts.delivery_lab import Lab
from scripts.verify_safety import NOW, evidence
from scripts.prediction_metrics import ForecastLog, summarize_predictions


def observation(tick, *, rack=1, temp=65, smoke=0, breaker=1., wet=0, expires=102.):
    channels = {
        f"rack{rack}-{side}-{kind}": dict(state="fresh", last_good_tick=tick, measured_value=value)
        for side in ("top", "bottom") for kind, value in (("temperature", temp), ("smoke", smoke))
    }
    signals = dict(power_breaker=dict(commanded=1, effective=breaker, faulted=False),
                   sprinkler=dict(commanded=wet, effective=wet, faulted=False))
    return dict(rack_id=rack, sensor_evidence=dict(channels=channels), signals=signals,
                power_isolation_confirmed=True, hazard_projected=False,
                atmosphere_recovered=True, egress_unconfirmed=False,
                hazard_valid_until=expires, feedback_valid_until=expires)


class ForecastTests(unittest.TestCase):
    def setUp(self):
        self.engine = AssetPredictor()

    def frame(self, tick, **options):
        view = observation(tick, **options)
        self.engine.update({1: view}, {1: set()}, tick, 100.)
        return view

    def test_strict_breaker_boundary_and_duplicate_samples(self):
        for tick, level in enumerate((.99, .98, .97, .96, .95)):
            for _ in range(3):
                result = self.frame(tick, breaker=level)["predictions"]["breaker"]
                self.assertEqual(result["warning"], tick >= 2)
                self.assertEqual(result["ticks_left"], 5 - tick if tick >= 2 else None)
        self.assertEqual(self.frame(5, breaker=.949)["predictions"]["breaker"]["status"], "insufficient")
        self.assertEqual(self.frame(6)["predictions"]["breaker"]["status"], "learning")

    def test_fault_or_invalid_effective_is_not_a_predicted_crossing(self):
        for level in (True, float("inf"), -.1, None):
            forecast = self.frame(1, breaker=level)["predictions"]["breaker"]
            self.assertEqual(forecast["status"], "unknown")
        v = observation(2, breaker=0.)
        v["signals"]["power_breaker"]["faulted"] = True
        self.engine.update({1: v}, {1: set()}, 2, 100.)
        self.assertEqual(v["predictions"]["breaker"]["status"], "fault")
        self.assertFalse(v["predictions"]["alerts"])

    def test_repeated_frame_gap_expiry_and_restart(self):
        for t in range(3):
            self.frame(t, breaker=1 - t * .01, wet=1, temp=120)
        self.assertTrue(self.frame(2, breaker=.98, wet=1, temp=120)["predictions"]["alerts"])
        self.assertEqual(self.frame(4)["predictions"]["alerts"], [])
        self.assertEqual(self.frame(5, expires=100.)["predictions"], {})
        self.assertEqual(self.frame(6)["predictions"]["breaker"]["status"], "learning")
        self.engine.reset()
        self.assertEqual(self.frame(7)["predictions"]["breaker"]["status"], "learning")
        self.assertEqual(self.frame(True)["predictions"], {})

    def test_cooling_is_compared_to_isolation_and_residual_heat_persists(self):
        for t in range(3):
            v = self.frame(t, temp=100 - 5*t, wet=1)
        self.assertEqual(v["predictions"]["reignition"]["cooling_ticks"], 3)
        self.assertFalse(v["predictions"]["reignition"]["warning"])
        v = self.frame(3, temp=70, wet=0)
        self.assertIn("reignition", v["predictions"]["alerts"])
        self.assertGreater(v["predictions"]["reignition"]["heat_memory"], 80)
        for t in range(4, 64):
            v = self.frame(t, temp=100)
        self.assertEqual(v["predictions"]["reignition"]["status"], "no_recent_water")

    def test_rebound_and_cooling_window_shorter_than_needed(self):
        for t in range(3):
            v = self.frame(t, temp=105 - 2*t, wet=1, breaker=.99 - .01*t)
        p = v["predictions"]
        self.assertGreater(p["reignition"]["cooling_ticks"], p["breaker"]["ticks_left"])
        self.assertEqual(p["alerts"], ["breaker", "reignition"])
        self.assertEqual(self.frame(3, temp=120, wet=1)["predictions"]["reignition"]["status"], "reheating")

    def test_same_frame_directed_neighbors_and_order_independence(self):
        for order in ((1, 2, 3), (3, 2, 1)):
            self.engine.reset()
            for tick in range(3):
                views = {r: observation(tick, rack=r, temp=130 if r == 1 else 45 + 2*tick)
                         for r in order}
                self.engine.update(views, {1: set(), 2: {1}, 3: {2}}, tick, 100.)
            self.assertEqual(views[2]["predictions"]["spread"]["sources"], [1])
            self.assertTrue(views[2]["predictions"]["spread"]["warning"])
            self.assertFalse(views[3]["predictions"]["spread"]["warning"])
            self.assertFalse(views[1]["predictions"]["spread"]["warning"])

    def test_missing_neighbor_does_not_hide_local_warning(self):
        for tick in range(3):
            views = {1: observation(tick, breaker=.99 - .01*tick),
                     2: observation(tick, rack=2, temp=140, expires=99.)}
            self.engine.update(views, {1: {2}, 2: set()}, tick, 100.)
        p = views[1]["predictions"]
        self.assertEqual(p["alerts"], ["breaker"])
        self.assertGreater(p["valid_until"], 100.)
        self.assertEqual(p["spread"]["status"], "unknown")

    def test_mixed_ticks_and_bad_channels_produce_no_thermal_estimate(self):
        for change in (dict(last_good_tick=1), dict(measured_value=float("nan")), dict(state="stale")):
            v = observation(2, temp=105, wet=1)
            v["sensor_evidence"]["channels"]["rack1-bottom-temperature"].update(change)
            self.engine.update({1: v}, {1: set()}, 2, 100.)
            for key in ("reignition", "spread"):
                self.assertEqual(v["predictions"][key]["status"], "unknown")


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.lab = self.enterContext(Lab().open())
        self.runtime = self.lab.runtime
        for device in ("power_breaker", "alarm", "evac_light"):
            self.device(device).update(commanded=1, effective=1)

    def device(self, device):
        return self.lab.plant.actuators["details"][f"rack5-{device}"]

    def measured(self, kind, value, rack=5):
        for side in ("top", "bottom"):
            self.lab.plant.sensors["readings"][f"rack{rack}-{side}-{kind}"] = value

    def snapshot(self):
        return next(r for r in self.runtime.response_snapshot()["racks"] if r["rack_id"] == 5)

    def test_new_episode_removes_forecasts_and_no_unsafe_permissions_are_added(self):
        for level in (.99, .98, .97):
            self.device("power_breaker")["effective"] = level
            self.lab.advance(1)
        self.assertIn("breaker", self.snapshot()["predictions"]["alerts"])
        for name, value in (("door_lock", 1), ("gas_pump", 1), ("power_breaker", 0), ("sprinkler", 1)):
            self.assertEqual(self.runtime.command(f"rack5-{name}", value)["status"], "blocked")
        self.lab.plant.episode = "new-episode"
        self.lab.advance(1)
        self.assertEqual(self.runtime.risks[5]["predictions"]["breaker"]["status"], "learning")
        self.assertFalse(any(row["rack_id"] == 5 for row in self.runtime.response_snapshot()["racks"]))

    def test_forecast_does_not_delay_isolated_water_and_expires(self):
        self.measured("temperature", 65)
        for _ in range(8):
            self.lab.advance(1)
        self.assertTrue(self.snapshot()["predictions"])
        self.assertEqual(self.runtime.command("rack5-sprinkler", 1)["status"], "applied")
        self.lab.now += self.runtime.settings.max_age
        self.assertEqual(self.snapshot()["predictions"], {})

    def test_alert_advances_only_equally_eligible_actions(self):
        for rack in (3, 5):
            self.measured("temperature", 90, rack)
            for device in ("power_breaker", "alarm", "evac_light"):
                self.lab.plant.actuators["details"][f"rack{rack}-{device}"].update(commanded=1, effective=1)
        self.lab.plant.actuators["details"]["rack1-gas_pump"].update(commanded=1, effective=1)
        for level in (.99, .98, .97):
            self.device("power_breaker")["effective"] = level
            self.lab.advance(1)
        actions = self.runtime._response_intents()
        self.assertLess(actions.index(("rack1-gas_pump", 0)), actions.index(("rack5-sprinkler", 1)))
        self.assertLess(actions.index(("rack5-sprinkler", 1)), actions.index(("rack3-sprinkler", 1)))
        self.runtime.risks[5]["predictions"]["valid_until"] = self.lab.now
        actions = self.runtime._response_intents()
        self.assertLess(actions.index(("rack3-sprinkler", 1)), actions.index(("rack5-sprinkler", 1)))

    def test_reheat_holds_new_fan_but_cannot_block_water_shutdown(self):
        self.measured("temperature", 110)
        self.measured("smoke", 8)
        self.device("sprinkler").update(commanded=1, effective=1)
        for _ in range(3):
            self.lab.advance(1)
        state = self.snapshot()
        self.assertIn("reignition", state["predictions"]["alerts"])
        self.assertTrue(state["asset_plan"]["fan_held"])
        self.assertIsNone(state["asset_plan"]["exhaust"])
        self.assertEqual(self.runtime.command("rack5-exhaust_fan", 1, source="automatic")["status"], "blocked")
        self.device("power_breaker").update(effective=0, faulted=True)
        self.lab.advance(1)
        self.assertEqual(self.runtime.command("rack5-sprinkler", 0)["status"], "applied")


class FanInterlockTests(unittest.TestCase):
    def test_kernel_veto_is_independent_of_missing_fan_proposal(self):
        frame = evidence("cool", "confirmed", "boundary", "boundary", "clear", "fresh")
        for side in ("top", "bottom"):
            frame.sensors["readings"][f"rack5-{side}-smoke"] = 6
        plan = dict(exhaust=1, fan_evidence=2, valid_until=NOW + 1)
        view = dict(rack_id=5, asset_plan=plan)
        policy = Policy()
        self.assertTrue(policy.evaluate("rack5-exhaust_fan", 1, frame, NOW, assessment=view).allowed)
        plan["fan_held"] = True
        result = policy.evaluate("rack5-exhaust_fan", 1, frame, NOW, assessment=view)
        self.assertFalse(result.allowed)
        self.assertEqual(result.code, "THERMAL_RISK_REVIEW")


class LeadTimeTests(unittest.TestCase):
    def test_sudden_loss_with_water_is_separate_from_predictable_degradation(self):
        trace, log = AssetTrace([1, 2]), ForecastLog()
        for rack in (1, 2):
            trace.record(rack, 70, .2, .2, 1, .99)
            trace.record(rack, 75, .7, 1, 1, 0)
        log.before_response(0, {1: dict(predictions=dict(alerts=["breaker"], valid_until=1),
                                        asset_plan={})}, 0)
        log.before_response(0, {2: dict(predictions=dict(alerts=["breaker"], valid_until=0),
                                        asset_plan={})}, 0)
        result = log.evaluate(trace, [])
        self.assertEqual(summarize_predictions([dict(forecast_evaluation=result)])["loaded_water"],
                         dict(rack_ticks=2, warned_rack_ticks=1))

    def test_only_earlier_warnings_on_the_same_rack_and_inside_the_horizon_count(self):
        trace, log = AssetTrace([1, 2]), ForecastLog()
        for tick in range(13):
            for rack in (1, 2):
                trace.record(rack, 80 if tick == 12 else 50, 0, 0, 0, int(tick < 12))
            for _ in range(2):
                alerts = ["breaker", "spread", "reignition"] if tick in (1, 2, 12) else []
                log.before_response(tick, {1: dict(predictions=dict(alerts=alerts, valid_until=20),
                                                    asset_plan={})}, tick)
        events = [dict(tick=3, rack_id=1, event="suppressed_by_water"),
                  dict(tick=12, rack_id=1, event="fire_smouldering")]
        result = log.evaluate(trace, events)
        self.assertEqual(result["breaker"]["lead_ticks"], [10])
        self.assertEqual(result["breaker"]["alert_rack_ticks"], 3)
        self.assertEqual(result["breaker"]["alert_rack_ticks_followed_by_event"], 1)
        self.assertEqual(result["spread"]["lead_ticks"], [11])
        self.assertEqual(result["spread"]["events"], 2)
        self.assertEqual(result["reignition"]["events"], 1)
        self.assertEqual(result["reignition"]["warned_events"], 0)
        log.before_response(4, {1: dict(predictions=dict(alerts=["reignition"], valid_until=20),
                                       asset_plan={})}, 4)
        self.assertEqual(log.evaluate(trace, events)["reignition"]["lead_ticks"], [8])
        self.assertEqual(summarize_predictions([dict(forecast_evaluation=result)])["breaker"]["mean_lead_ticks"], 10.)
