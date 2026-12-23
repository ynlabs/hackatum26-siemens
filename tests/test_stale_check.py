"""The teaching check must not pass because its write guard hid a regression."""
from contextlib import redirect_stdout
from io import StringIO
import unittest
from unittest.mock import patch

from proxy_app import ProxyRuntime, Settings
from scripts.check_stale_observation import run_check
from test_proxy_app import FakeController


class StaleCheckTests(unittest.TestCase):
    def setUp(self):
        self.plant = FakeController()
        self.settings = Settings(controller_url="http://controller.invalid", token="test-token",
                     agent_token="test-agent", operator_token="test-operator", max_age=.3)

    def test_real_expiry_gate_passes_without_upstream_writes(self):
        with redirect_stdout(StringIO()) as output:
            result = run_check(self.settings, transport=self.plant)
        self.assertEqual(result, 0, output.getvalue())
        self.assertIn("OBSERVATION_EXPIRED", output.getvalue())
        self.assertEqual(self.plant.writes, [])

    def test_read_failure_is_not_reported_as_expiry_success(self):
        self.plant.fail_read = "/sensors/readings"
        with redirect_stdout(StringIO()) as output:
            result = run_check(self.settings, transport=self.plant)
        self.assertEqual(result, 1)
        self.assertNotIn("PASS", output.getvalue())
        self.assertEqual(self.plant.writes, [])

    def test_write_attempt_fails_check_even_if_result_looks_blocked(self):
        def regressed_command(runtime, name, value):
            try:
                runtime._request("POST", f"actuator/{name}/command", json={"value": value})
            except RuntimeError:
                pass
            return {"status": "blocked", "reason": "OBSERVATION_EXPIRED"}
        with patch.object(ProxyRuntime, "command", regressed_command), redirect_stdout(StringIO()) as output:
            result = run_check(self.settings, transport=self.plant)
        self.assertEqual(result, 1)
        self.assertIn("写入尝试次数: 1", output.getvalue())
        self.assertEqual(self.plant.writes, [])
