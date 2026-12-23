"""Role separation and admission control at the Flask boundary."""
import os
import unittest
from unittest.mock import patch

from proxy_app import ProxyRuntime, Settings, create_app
from test_proxy_app import FakeController


class RoleTests(unittest.TestCase):
    def setUp(self):
        self.plant = FakeController()
        self.settings = Settings(token="plant-only", agent_token="agent-only",
                                 operator_token="observe-only", read_limit=1)
        self.runtime = ProxyRuntime(self.settings, transport=self.plant)
        self.client = create_app(self.runtime).test_client()
        self.agent = {"Authorization": "Bearer agent-only"}
        self.ops = {"Authorization": "Bearer observe-only"}

    def test_partial_or_repeated_secrets_fail_startup(self):
        for agent, ops in (("x", ""), ("", "y"), ("t", "y"), ("x", "x"), ("x y", "z")):
            with self.assertRaises(ValueError):
                Settings(token="t", agent_token=agent, operator_token=ops)
        for limit in (0, -1, True, 1.5, 60001):
            with self.assertRaises(ValueError):
                Settings(token="t", read_limit=limit)
        with patch.dict(os.environ, {"CONTROLLER_AUTH_TOKEN": "plant-only", "PROXY_AGENT_TOKEN": "agent-only",
                                    "PROXY_OPERATOR_TOKEN": "observe-only",
                                    "PROXY_FORWARDED_READS_PER_MINUTE": "1"}, clear=True):
            self.assertEqual(Settings.from_env(), self.settings)
            self.assertNotIn("-only", repr(self.settings))

    def test_operator_reads_only_and_agent_cannot_read_dashboard(self):
        for path in ("/proxy/response", "/aegis/decisions"):
            self.assertEqual(self.client.get(path, headers=self.agent).status_code, 401)
            self.assertEqual(self.client.get(path, headers=self.ops).status_code, 200)
        for auth in (self.ops, {"Authorization": "Bearer plant-only"}):
            self.assertEqual(self.client.post("/actuator/rack5-alarm/command",
                                              headers=auth, json={"value": 1}).status_code, 401)
            self.assertEqual(self.client.get("/actuators", headers=auth).status_code, 401)
        self.assertEqual(self.plant.calls, [])
        self.assertTrue(self.runtime.sample_once())
        result = self.client.post("/actuator/rack5-alarm/command", headers=self.agent, json={"value": 1})
        self.assertEqual(result.get_json()["status"], "applied")
        self.assertEqual(len(self.plant.writes), 1)
        self.assertTrue(all(call[2]["headers"] == {"Authorization": "Bearer plant-only"}
                            for call in self.plant.calls))
        dashboard = self.client.get("/aegis/decisions", headers=self.ops)
        self.assertEqual(dashboard.get_json()["deliveries"][0]["request_id"], result.get_json()["request_id"])
        self.assertNotIn("-only", dashboard.get_data(as_text=True))

    def test_unauthorized_requests_do_not_consume_read_budget_and_sampler_keeps_running(self):
        with patch("proxy_app.requests.Session.request", side_effect=self.plant.request):
            self.assertEqual(self.client.get("/health").status_code, 401)
            self.assertEqual(self.client.get("/capabilities", headers=self.ops).status_code, 401)
            with patch("proxy_app.monotonic", return_value=100):
                self.assertEqual(self.client.get("/capabilities", headers=self.agent).status_code, 200)
            with patch("proxy_app.monotonic", return_value=159):
                self.assertEqual(self.client.get("/sensors/readings", headers=self.agent).status_code, 429)
            self.assertEqual(len(self.plant.calls), 1)
            self.assertTrue(self.runtime.sample_once())
            self.assertEqual(self.runtime.response_snapshot()["forwarded_reads_denied"], 1)
            self.assertEqual(self.client.get("/proxy/live").status_code, 200)
            with patch("proxy_app.monotonic", return_value=160):
                self.assertEqual(self.client.get("/sensors/readings", headers=self.agent).status_code, 200)

    def test_http_app_rejects_shared_secret_even_when_constructed_manually(self):
        with self.assertRaises(ValueError):
            create_app(ProxyRuntime(Settings(token="legacy"), transport=self.plant))
        self.assertEqual(self.plant.calls, [])

    def test_public_readiness_excludes_operator_details(self):
        for headers in ({}, self.agent):
            res = self.client.get("/proxy/health", headers=headers)
            self.assertEqual(set(res.get_json()), {"status", "ready"})
            self.assertEqual(res.headers["Cache-Control"], "no-store")
        res = self.client.get("/proxy/health", headers=self.ops)
        self.assertIn("storage_error", res.get_json())

    def test_agent_has_no_grant_to_controller_administration_or_scoring(self):
        for path in ("/run/result", "/simulation/state", "/run/status", "/evaluation/score"):
            self.assertEqual(self.client.get(path, headers=self.agent).status_code, 404)
        self.assertEqual(self.plant.calls, [])

    def test_all_credentials_redacted_from_nested_audit(self):
        events = []
        self.runtime.audit = events.append
        self.runtime._emit({"test": [dict(detail="observe-only agent-only plant-only")]})
        self.assertNotIn("-only", str(events))

    def test_no_environment_proxy_or_credentials_on_forwarded_requests(self):
        with patch("proxy_app.requests.Session.request", autospec=True,
                   return_value=self.plant.response({"ok": True})) as send:
            response = self.client.get("/actuators", headers=self.agent)
            self.assertEqual(response.status_code, 200)
            self.assertFalse(send.call_args.args[0].trust_env)
            self.assertFalse(send.call_args.kwargs["allow_redirects"])
            self.assertEqual(send.call_args.kwargs["headers"], {"Authorization": "Bearer plant-only"})
