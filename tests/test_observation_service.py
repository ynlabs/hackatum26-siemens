import unittest
from threading import Event
from time import monotonic
from unittest.mock import patch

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
            finally:
                self.assertTrue(service.stop())
        frame, assessment_by_rack = results[0]
        self.assertEqual(set(assessment_by_rack), set(range(1, 11)))
        self.assertEqual(len(frame["sensor_snapshot"]["readings"]), 200)
        self.assertEqual(len(frame["actuator_snapshot"]["details"]), 50)
        self.assertNotIn("GAS_AGENT_UNVERIFIED", assessment_by_rack[1]["reason_codes"])
