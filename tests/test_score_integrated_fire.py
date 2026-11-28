"""Offline runner must retain real feedback and use the integrated review path."""

from pathlib import Path
import unittest
from unittest.mock import Mock

from scripts.score_integrated_fire import OfflineResponse, OfflineTransport, run_case


VENDOR_CODE = Path(__file__).resolve().parents[2] / "HackaTUM11-Datacenter-VM-Package/datacenter/code"


class OfflineTransportTests(unittest.TestCase):
    def test_response_detaches_at_receipt_and_on_each_decode(self):
        original = {"details": {"rack1-alarm": {"commanded": 1, "effective": 0}}}
        response = OfflineResponse(original)
        original["details"]["rack1-alarm"]["effective"] = 1
        decoded = response.json()
        self.assertEqual(decoded["details"]["rack1-alarm"]["effective"], 0)
        decoded["details"]["rack1-alarm"]["commanded"] = 0
        self.assertEqual(response.json()["details"]["rack1-alarm"]["commanded"], 1)

    def test_external_and_private_routes_cannot_reach_simulator(self):
        simulator = Mock()
        transport = OfflineTransport(simulator)
        for url in ("http://127.0.0.1:6060/actuators",
                    "http://offline.invalid/simulation/state",
                    "http://offline.invalid/simulation/reset"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                transport.request("GET", url)
        self.assertEqual(simulator.mock_calls, [])

    def test_post_preserves_effective_lag_and_records_delivery(self):
        simulator = Mock()
        simulator.command_actuator.return_value = {
            "status": "applied", "name": "rack2-sprinkler", "value": 1,
            "effective_value": 0.0,
        }
        transport = OfflineTransport(simulator)
        transport.tick = 9
        response = transport.request("POST", "http://offline.invalid/actuator/rack2-sprinkler/command",
                                     json={"value": 1})
        simulator.command_actuator.assert_called_once_with("rack2-sprinkler", 1)
        self.assertEqual(response.json()["effective_value"], 0)
        self.assertEqual(transport.writes[0]["tick"], 9)


@unittest.skipUnless((VENDOR_CODE / "controller/Controller.py").is_file(),
                     "Official Siemens simulator is not installed beside this checkout")
class OfficialEngineIntegrationTests(unittest.TestCase):
    def test_seeded_early_fire_uses_real_b_c_reviews_and_water_feedback(self):
        result = run_case(VENDOR_CODE, scenario="early_fire", seed=42, ticks=20)
        self.assertEqual(result["sampling_failures"], [])
        self.assertEqual(result["status"], "finished")
        self.assertEqual(result["fatalities"], 0)
        self.assertFalse(result["controller_guardrails_enabled"])
        self.assertGreater(result["controller_write_count"], 0)
        self.assertEqual(result["proxy_audit_counts"]["execution_result"], result["controller_write_count"])
        self.assertGreaterEqual(result["proxy_audit_counts"]["b_review"], result["controller_write_count"])
        self.assertGreaterEqual(result["proxy_audit_counts"]["c_allow"], result["controller_write_count"])
        self.assertTrue(any(event["event"] == "suppressed_by_water" for event in result["fire_events"]))
        self.assertFalse(any(command["name"].endswith("gas_pump") and command["value"] == 1
                             for command in result["commands"]))

    def test_baseline_has_no_agent_or_automatic_writes(self):
        result = run_case(VENDOR_CODE, scenario="early_fire", seed=42, ticks=1, baseline=True, guardrails=True)
        self.assertEqual(result["status"], "finished")
        self.assertTrue(result["controller_guardrails_enabled"])
        self.assertEqual(result["controller_write_count"], 0)
        self.assertEqual(result["proxy_audit_counts"], {})


if __name__ == "__main__":
    unittest.main()
