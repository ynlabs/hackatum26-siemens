import unittest
from copy import deepcopy
from contextlib import redirect_stderr
from io import StringIO
from threading import Event
from time import monotonic
from unittest.mock import patch

from a_continuous_observation.collector import collect
from a_continuous_observation.observation_service import ObservationService
from a_continuous_observation.sensor_cleaning import B_ACTUATOR_TYPES, SENSOR_RANGES
from b_risk import BAssessment


class ObservationServiceTests(unittest.TestCase):
    def test_background_worker_delivers_one_complete_frame_to_b(self):
        assessment = BAssessment()
        delivered = Event()
        results = []

        def collect(*_):
            readings = {
                f"rack{rack}-{position}-{kind}": lower
                for rack in range(1, 11)
                for position in ("top", "bottom")
                for kind, (lower, _) in SENSOR_RANGES.items()
            }
            details = {
                f"rack{rack}-{kind}": {"commanded": 0, "effective": 0, "faulted": False}
                for rack in range(1, 11)
                for kind in B_ACTUATOR_TYPES
            }
            now = monotonic()
            return {
                "sensor_snapshot": {"version": 1, "readings": readings, "quality": {
                    name: {"status": "good", "sample_tick": 10, "age_seconds": 0}
                    for name in readings
                }},
                "actuator_snapshot": {"details": details},
                "sensor_received_at": now,
                "actuator_received_at": now,
            }

        def publish(run_id, **frame):
            assessment.begin_run(run_id)
            results.append((frame, assessment.observe_many(**frame)))
            delivered.set()

        service = ObservationService("http://controller", "fixture", publish_frame=publish)
        with patch("a_continuous_observation.observation_service.collect", side_effect=collect):
            service.start()
            try:
                self.assertTrue(delivered.wait(2))
                with self.assertRaises(RuntimeError):
                    service.reset("cannot-reset-running-worker")
            finally:
                self.assertTrue(service.stop())
        frame, assessment_by_rack = results[0]
        self.assertEqual(set(assessment_by_rack), set(range(1, 11)))
        self.assertEqual(len(frame["sensor_snapshot"]["readings"]), 200)
        self.assertEqual(len(frame["actuator_snapshot"]["details"]), 80)
        for kind in ("sprinkler", "hvac", "exhaust_fan"):
            self.assertIn(f"rack5-{kind}", frame["actuator_snapshot"]["details"])
        self.assertNotIn("GAS_AGENT_UNVERIFIED", assessment_by_rack[1]["reason_codes"])


def capture_fixture(at=100., tick=10, version=1):
    values = {"temperature": 25, "smoke": 0, "oxygen": 21, "proximity": 0,
              "humidity": 40, "pressure": 0, "co2": 430, "gas_agent": 0,
              "airflow": 1, "power": 1}
    readings = {f"rack{rack}-{side}-{kind}": value
                for rack in range(1, 11) for side in ("top", "bottom")
                for kind, value in values.items()}
    return {
        "sensor_snapshot": {"version": version, "timestamp": "fixture-time", "count": len(readings),
                            "readings": readings, "quality": {
                                name: {"status": "good", "sample_tick": tick, "age_seconds": 0}
                                for name in readings}},
        "actuator_snapshot": {"details": {
            f"rack{rack}-{kind}": {"commanded": 0, "effective": 0, "faulted": False}
            for rack in range(1, 11) for kind in B_ACTUATOR_TYPES}},
        "sensor_received_at": at,
        "actuator_received_at": at,
    }


class SynchronousObservationTests(unittest.TestCase):
    def test_optional_actuator_health_survives_cleaning_without_changing_feedback(self):
        for health in (0, .948, 1):
            with self.subTest(health=health):
                service = ObservationService("http://controller", "fixture")
                capture = capture_fixture()
                original = capture["actuator_snapshot"]["details"]["rack5-power_breaker"]
                original.update(commanded=1, effective=.948, health=health)
                service.ingest(capture)
                actual = service.latest_rack(5, now=100.)["actuator_snapshot"]["details"]["rack5-power_breaker"]
                self.assertEqual(actual, {"commanded": 1, "effective": .948,
                                          "faulted": False, "health": health})
                original["health"] = .2
                self.assertEqual(service.latest_rack(5, now=100.)["actuator_snapshot"]
                                 ["details"]["rack5-power_breaker"]["health"], health)

    def test_invalid_or_missing_health_is_not_invented_or_used_to_discard_feedback(self):
        for health in (None, True, False, "0.9", float("nan"), float("inf"), -.1, 1.1):
            with self.subTest(health=health):
                service = ObservationService("http://controller", "fixture")
                capture = capture_fixture()
                capture["actuator_snapshot"]["details"]["rack5-power_breaker"]["health"] = health
                service.ingest(capture)
                actual = service.latest_rack(5, now=100.)["actuator_snapshot"]["details"]["rack5-power_breaker"]
                self.assertEqual(actual, {"commanded": 0, "effective": 0, "faulted": False})
                untouched = service.latest_rack(5, now=100.)["actuator_snapshot"]["details"]["rack5-alarm"]
                self.assertNotIn("health", untouched)

    def test_health_expires_with_its_actuator_snapshot(self):
        service = ObservationService("http://controller", "fixture")
        capture = capture_fixture()
        capture["actuator_snapshot"]["details"]["rack5-power_breaker"]["health"] = .8
        service.ingest(capture)
        self.assertEqual(service.latest_rack(5, now=102.)["actuator_snapshot"]["details"], {})

    def test_synchronous_delivery_uses_external_epoch_without_a_worker(self):
        with patch("a_continuous_observation.observation_service.collect",
                   side_effect=AssertionError("Proxy owns transport")), \
             patch("a_continuous_observation.observation_service.Thread.start",
                   side_effect=AssertionError("Proxy owns scheduling")), \
             patch("a_continuous_observation.observation_service.monotonic", return_value=100.):
            service = ObservationService("http://controller", "fixture")
            service.reset("controller-run:proxy-generation")
            service.ingest(capture_fixture())
            run_id, frame = service.latest_frame()
        self.assertEqual(run_id, "controller-run:proxy-generation")
        self.assertEqual(len(frame["sensor_snapshot"]["readings"]), 200)
        self.assertEqual(len(frame["actuator_snapshot"]["details"]), 80)
        self.assertFalse(service.status()["running"])

    def test_configured_local_age_applies_to_sensor_actuator_and_trend(self):
        service = ObservationService("http://controller", "fixture", max_age_seconds=4)
        service.ingest(capture_fixture(at=99., tick=9))
        second = capture_fixture()
        second["sensor_snapshot"]["readings"]["rack5-top-temperature"] = 26
        service.ingest(second)
        at_three = service.latest_rack(5, now=103.)
        self.assertEqual(at_three["sensor_snapshot"]["readings"]["rack5-top-temperature"], 26)
        self.assertEqual(len(at_three["actuator_snapshot"]["details"]), 8)
        with patch("a_continuous_observation.observation_service.monotonic", return_value=103.):
            self.assertEqual(service.trend("rack5-top-temperature"), 1)
        at_four = service.latest_rack(5, now=104.)
        self.assertIsNone(at_four["sensor_snapshot"]["readings"]["rack5-top-temperature"])
        self.assertEqual(at_four["actuator_snapshot"]["details"], {})
        with patch("a_continuous_observation.observation_service.monotonic", return_value=104.):
            self.assertIsNone(service.trend("rack5-top-temperature"))

    def test_repeated_tick_keeps_original_sample_receipt_and_raw_age(self):
        service = ObservationService("http://controller", "fixture")
        capture = capture_fixture()
        capture["sensor_snapshot"]["quality"]["rack5-top-temperature"]["age_seconds"] = 1
        service.ingest(capture)
        repeated = deepcopy(capture)
        repeated["sensor_received_at"] = 103.
        repeated["actuator_received_at"] = 103.
        service.ingest(repeated)
        frame = service.latest_rack(5, now=103.)
        self.assertIsNone(frame["sensor_snapshot"]["readings"]["rack5-top-temperature"])
        self.assertEqual(frame["sensor_snapshot"]["quality"]["rack5-top-temperature"]["age_seconds"], 1)
        self.assertEqual(service.history("rack5-top-temperature")[0]["received_at"], 100.)

    def test_external_reset_clears_history_and_allows_lower_version_in_new_run(self):
        service = ObservationService("http://controller", "fixture")
        service.reset("run-one")
        service.ingest(capture_fixture(version=20))
        with self.assertRaises(ValueError):
            service.ingest(capture_fixture(version=1))
        self.assertEqual(service.status()["run_id"], "run-one")
        self.assertEqual(service.latest()["sensor_snapshot"]["version"], 20)
        service.reset("run-two")
        self.assertIsNone(service.latest_frame())
        self.assertEqual(service.history("rack5-top-temperature"), [])
        service.ingest(capture_fixture(version=1))
        self.assertEqual(service.status()["run_id"], "run-two")

    def test_capture_and_returned_frames_are_detached_from_service_state(self):
        service = ObservationService("http://controller", "fixture")
        capture = capture_fixture()
        service.ingest(capture)
        capture["sensor_snapshot"]["readings"]["rack5-top-temperature"] = 999
        capture["sensor_snapshot"]["version"] = 99
        first = service.latest_rack(5, now=100.)
        self.assertEqual(first["sensor_snapshot"]["readings"]["rack5-top-temperature"], 25)
        self.assertEqual(first["sensor_snapshot"]["version"], 1)
        first["actuator_snapshot"]["details"].clear()
        self.assertEqual(len(service.latest_rack(5, now=100.)["actuator_snapshot"]["details"]), 8)

    def test_missing_channel_or_quality_remains_unknown_without_crashing(self):
        service = ObservationService("http://controller", "fixture")
        capture = capture_fixture()
        del capture["sensor_snapshot"]["quality"]["rack5-top-temperature"]
        del capture["sensor_snapshot"]["quality"]["rack5-top-oxygen"]
        del capture["sensor_snapshot"]["readings"]["rack5-top-oxygen"]
        service.ingest(capture)
        rack = service.latest_rack(5, now=100.)
        self.assertIsNone(rack["sensor_snapshot"]["readings"]["rack5-top-temperature"])
        self.assertIsNone(rack["sensor_snapshot"]["readings"]["rack5-top-oxygen"])

    def test_invalid_age_configuration_is_rejected(self):
        for age in (0, -1, True, float("nan"), float("inf")):
            with self.subTest(age=age), self.assertRaises(ValueError):
                ObservationService("http://controller", "fixture", max_age_seconds=age)


class CollectorTransportTests(unittest.TestCase):
    def test_injected_fetch_preserves_full_payloads_and_separate_receipts(self):
        capture = capture_fixture()
        capture["sensor_snapshot"]["quality"]["rack5-top-smoke"]["age_seconds"] = 3
        fetched = []
        def fetch(url, token, path):
            fetched.append((url, token, path))
            return ((capture["sensor_snapshot"], 100.) if path == "sensors/readings"
                    else (capture["actuator_snapshot"], 100.1))
        with patch("a_continuous_observation.collector.urlopen", side_effect=AssertionError("unexpected network")):
            result = collect("http://controller", "fixture", fetch=fetch)
        self.assertEqual([item[2] for item in fetched], ["sensors/readings", "actuators"])
        self.assertEqual(result["sensor_received_at"], 100.)
        self.assertEqual(result["actuator_received_at"], 100.1)
        self.assertEqual(result["sensor_snapshot"], capture["sensor_snapshot"])

    def test_actuator_failure_returns_partial_capture_without_fabricated_receipt(self):
        capture = capture_fixture()
        def fetch(_url, _token, path):
            if path == "actuators":
                raise OSError("offline")
            return capture["sensor_snapshot"], 100.
        with redirect_stderr(StringIO()):
            result = collect("http://controller", "fixture", fetch=fetch)
        self.assertEqual(result["actuator_snapshot"], {"details": {}})
        self.assertIsNone(result["actuator_received_at"])
        service = ObservationService("http://controller", "fixture")
        service.ingest(result)
        self.assertEqual(service.status()["last_result"], "partial")
        self.assertEqual(service.latest_rack(5, now=100.)["actuator_snapshot"], {"details": {}})

    def test_invalid_sensor_envelope_stops_before_actuator_fetch(self):
        capture = capture_fixture()
        capture["sensor_snapshot"]["count"] -= 1
        with patch("a_continuous_observation.collector.fetch_snapshot",
                   return_value=(capture["sensor_snapshot"], 100.)) as fetch:
            with self.assertRaises(ValueError):
                collect("http://controller", "fixture")
        self.assertEqual(fetch.call_count, 1)
