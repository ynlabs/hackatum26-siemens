import copy
import json
import unittest

from b_risk.sensor_evidence import SensorEvidence


BASE_VALUES = {"proximity": 0.0, "oxygen": 20.9, "gas_agent": 0.0, "temperature": 30.0,
               "smoke": 0.0, "humidity": 40.0, "pressure": 4.0, "airflow": 1.0, "co2": 440.0}


def snapshot(tick):
    readings = {f"rack3-{side}-{kind}": value for side in ("top", "bottom")
                for kind, value in BASE_VALUES.items()}
    quality = {name: {"status": "good", "sample_tick": tick, "age_seconds": 0}
               for name in readings}
    return {"version": tick, "readings": readings, "quality": quality}


class SensorEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.cache = SensorEvidence(clock=lambda: self.now)

    def publish(self, frame, *, received=None):
        self.cache.observe(3, frame, sensor_received_at=self.now if received is None else received)
        return self.cache.current(3)

    def test_bad_critical_values_remain_unknown_after_an_initial_good_zero(self):
        self.publish(snapshot(7))
        self.now += 1
        frame = snapshot(8)
        for kind in ("proximity", "oxygen", "gas_agent"):
            name = f"rack3-top-{kind}"
            frame["quality"][name]["status"] = "missing"
            # Some official Controller responses still carry a number after failure.
            frame["readings"][name] = 0.0
        before = copy.deepcopy(frame)
        state = self.publish(frame)
        self.assertEqual(frame, before)
        self.assertTrue(state["atmospheric_uncertain"])
        self.assertIn("OXYGEN_UNVERIFIED", state["tags"])
        self.assertIn("GAS_AGENT_UNVERIFIED", state["tags"])
        for kind in ("proximity", "oxygen", "gas_agent"):
            channel = state["channels"][f"rack3-top-{kind}"]
            self.assertNotEqual(channel["state"], "fresh")
            self.assertIsNone(channel["measured_value"])
        top = state["channels"]["rack3-top-proximity"]
        self.assertTrue(top["may_be_occupied"])
        self.assertEqual(top["method"], "assume_occupied")
        self.assertEqual(state["channels"]["rack3-bottom-oxygen"]["state"], "fresh")
        self.assertIsNone(state["channels"]["rack3-top-gas_agent"]["estimated_value"])

    def test_missing_oxygen_reports_historical_minimum_with_no_current_estimate(self):
        name = "rack3-top-oxygen"
        for tick, value in ((1, 20.4), (2, 19.8), (3, 20.6)):
            frame = snapshot(tick)
            frame["readings"][name] = value
            self.publish(frame)
            self.now += 1
        frame = snapshot(4)
        frame["quality"][name]["status"] = "stale"
        channel = self.publish(frame)["channels"][name]
        self.assertEqual(channel["method"], "history_minimum")
        self.assertEqual(channel["history_minimum"], 19.8)
        self.assertIsNone(channel["estimated_value"])
        self.assertIsNone(channel["measured_value"])

    def test_episode_oxygen_minimum_outlives_recent_window_without_becoming_current(self):
        name = "rack3-top-oxygen"
        for tick in range(12):
            frame = snapshot(tick)
            frame["readings"][name] = 19.8 if tick == 0 else 20.9
            self.publish(frame)
            self.now += 1
        missing = snapshot(12)
        missing["quality"][name]["status"] = "missing"
        channel = self.publish(missing)["channels"][name]
        self.assertEqual(channel["history_minimum"], 19.8)
        self.assertEqual(channel["history_minimum_tick"], 0)
        self.assertEqual(channel["recent_minimum"], 20.9)
        self.assertIsNone(channel["measured_value"])

    def test_historical_temperature_can_raise_warning_but_never_repair_missing_observation(self):
        name = "rack3-top-temperature"
        for tick, value in ((4, 49), (5, 55), (6, 61)):
            frame = snapshot(tick)
            frame["readings"][name] = value
            self.publish(frame)
            self.now += 1
        frame = snapshot(7)
        frame["quality"][name]["status"] = "missing"
        frame["readings"][name] = None
        before = copy.deepcopy(frame)
        state = self.publish(frame)
        channel = state["channels"][name]
        self.assertEqual(frame, before)
        self.assertIsNone(channel["measured_value"])
        self.assertEqual(channel["last_good_tick"], 6)
        self.assertEqual(channel["method"], "historical_trend")
        self.assertGreaterEqual(channel["estimated_value"], 61)
        self.assertTrue(state["trend_warning"])
        self.assertIn("TEMPERATURE_TREND_WARNING", state["tags"])
        self.now += 6
        expired = self.cache.current(3)["channels"][name]
        self.assertIsNone(expired["estimated_value"])
        self.assertNotEqual(expired["state"], "fresh")

    def test_auxiliary_fill_decays_from_original_sample_and_cuts_off_at_ten_seconds(self):
        name = "rack3-top-humidity"
        first = snapshot(9)
        self.publish(first)
        self.now += 1
        # HTTP retries do not refresh the timestamp of the underlying observation.
        self.publish(first)
        self.now += 2
        failed = snapshot(10)
        failed["quality"][name]["status"] = "stale"
        failed["readings"][name] = 3.0
        ch = self.publish(failed)["channels"][name]
        self.assertIsNone(ch["measured_value"])
        self.assertEqual(ch["method"], "forward_fill")
        self.assertAlmostEqual(ch["estimated_value"], 40.0)
        self.assertAlmostEqual(ch["confidence"], 0.7)
        self.now += 7
        expired = self.cache.current(3)["channels"][name]
        self.assertIsNone(expired["estimated_value"])
        self.assertNotEqual(expired["state"], "fresh")

    def test_four_good_atmospheric_channels_are_required_and_a_duplicate_eventually_expires(self):
        frame = snapshot(3)
        self.assertFalse(self.publish(frame)["atmospheric_uncertain"])
        self.now += 2.1
        repeated = self.publish(frame)
        self.assertTrue(repeated["atmospheric_uncertain"])
        self.assertIsNone(repeated["channels"]["rack3-bottom-oxygen"]["measured_value"])

    def test_auxiliary_confidence_at_half_hz_uses_wall_age_of_last_good_sample(self):
        self.cache = SensorEvidence(max_age_seconds=4, simulation_tick_hz=0.5, clock=lambda: self.now)
        name = "rack3-bottom-pressure"
        initial = snapshot(10)
        initial["readings"][name] = -10.0
        initial["quality"][name]["age_seconds"] = 1
        self.publish(initial)
        self.now += 2
        missing = snapshot(11)
        missing["quality"][name]["status"] = "missing"
        channel = self.publish(missing)["channels"][name]
        self.assertEqual(channel["estimated_value"], -10.0)
        self.assertAlmostEqual(channel["age_seconds"], 4)
        self.assertAlmostEqual(channel["confidence"], 0.6)

    def test_auxiliary_hard_cutoff_applies_even_when_slow_simulation_has_longer_cache_ttl(self):
        self.now = 0.0
        self.cache = SensorEvidence(max_age_seconds=20.0, simulation_tick_hz=0.1, clock=lambda: self.now)
        self.publish(snapshot(1))
        self.now = 10.1
        channel = self.cache.current(3)["channels"]["rack3-top-airflow"]
        self.assertEqual(channel["confidence"], 0)
        self.assertNotEqual(channel["state"], "fresh")
        self.assertIsNone(channel["measured_value"])
        self.assertIsNone(channel["estimated_value"])

    def test_future_receipt_is_not_sensor_evidence_and_missing_channel_has_no_guess(self):
        state = self.publish(snapshot(8), received=self.now + 2)
        self.assertTrue(state["atmospheric_uncertain"])
        self.assertIsNone(state["channels"]["rack3-top-oxygen"]["measured_value"])
        self.assertIsNone(state["channels"]["rack3-bottom-gas_agent"]["estimated_value"])
        json.dumps(state, allow_nan=False)

    def test_regressed_episode_version_clears_old_oxygen_minimum(self):
        name = "rack3-top-oxygen"
        first = snapshot(20)
        first["readings"][name] = 19.8
        self.publish(first)
        self.now += 1
        restarted = snapshot(1)
        restarted["quality"][name]["status"] = "missing"
        restarted["readings"][name] = None
        state = self.publish(restarted)
        self.assertTrue(state["atmospheric_uncertain"])
        self.assertIsNone(state["channels"][name]["last_good_value"])
        self.assertIsNone(state["channels"][name].get("history_minimum"))

    def test_out_of_order_receipt_never_replaces_the_later_observation(self):
        name = "rack3-bottom-temperature"
        self.publish(snapshot(19))
        self.now += 0.5
        old = snapshot(18)
        old["readings"][name] = 77
        state = self.publish(old, received=self.now - 1)
        ch = state["channels"][name]
        self.assertNotEqual(ch["last_good_value"], 77)
        self.assertNotEqual(ch["measured_value"], 77)

    def test_current_as_of_before_observation_never_exposes_the_newer_sample(self):
        self.publish(snapshot(4))
        earlier = self.cache.current(3, as_of=self.now - 1)
        self.assertTrue(earlier["atmospheric_uncertain"])
        for channel in earlier["channels"].values():
            self.assertIsNone(channel["measured_value"])
            self.assertIsNone(channel["last_good_value"])

    def test_bad_quality_row_and_nonfinite_inputs_produce_json_safe_unknowns(self):
        frame = snapshot(11)
        frame["quality"]["rack3-top-gas_agent"] = "good"
        frame["readings"]["rack3-bottom-oxygen"] = float("nan")
        frame["quality"]["rack3-bottom-temperature"]["sample_tick"] = True
        state = self.publish(frame)
        for name in ("rack3-top-gas_agent", "rack3-bottom-oxygen", "rack3-bottom-temperature"):
            self.assertIsNone(state["channels"][name]["measured_value"])
        self.assertTrue(state["atmospheric_uncertain"])
        json.dumps(state, allow_nan=False)
