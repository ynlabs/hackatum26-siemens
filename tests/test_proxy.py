"""Integration boundary tests; all Controller HTTP calls use a fake transport."""

import copy
import json
import unittest
from unittest.mock import Mock

import requests

from proxy_app import create_app


CONTROLLER_URL = "http://controller.invalid:6060"
TOKEN = "integration-test-token"
ORIGINAL_NAME = "rack1-gas_pump"
COMMAND_PATH = f"/actuator/{ORIGINAL_NAME}/command"


def response(payload, status_code=200):
    result = requests.Response()
    result.status_code = status_code
    result.headers["Content-Type"] = "application/json"
    result._content = json.dumps(payload).encode("utf-8")
    result.encoding = "utf-8"
    return result


class FakeTransport:
    """Record request arguments and return queued requests.Response objects."""

    def __init__(self, outcomes=None):
        self.outcomes = list(outcomes or [])
        self.calls = []

    def __call__(
        self, method, url, *, headers, params, json, timeout, allow_redirects
    ):
        self.calls.append(
            {
                "method": method.upper(),
                "url": url,
                "headers": copy.deepcopy(headers),
                "params": copy.deepcopy(params),
                "json": copy.deepcopy(json),
                "timeout": timeout,
                "allow_redirects": allow_redirects,
            }
        )
        outcome = self.outcomes.pop(0) if self.outcomes else response({"status": "applied"})
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class ProxyTests(unittest.TestCase):
    def make_client(self, reviewer=None, outcomes=None):
        self.transport = FakeTransport(outcomes)
        app = create_app(
            controller_url=CONTROLLER_URL,
            token=TOKEN,
            reviewer=reviewer,
            request_func=self.transport,
        )
        app.config.update(TESTING=True)
        return app.test_client()

    def command(self, client, payload=None, path=COMMAND_PATH):
        return client.post(
            path,
            json={"value": 1} if payload is None else payload,
            headers={"Authorization": f"Bearer {TOKEN}"},
        )

    def assert_blocked(self, result):
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.get_json()["status"], "blocked")
        self.assertTrue(result.get_json().get("reason"))
        self.assertEqual(self.transport.calls, [])

    def test_default_reviewer_blocks_commands(self):
        client = self.make_client()
        result = self.command(client)
        self.assert_blocked(result)
        self.assertEqual(result.get_json()["name"], ORIGINAL_NAME)
        self.assertEqual(result.get_json()["requested"], 1)

    def test_command_requires_token_before_review_or_upstream_call(self):
        for headers in ({}, {"Authorization": "Bearer wrong-test-token"}):
            with self.subTest(headers=headers):
                reviewer = Mock(return_value={"decision": "allow", "reason": "ok"})
                client = self.make_client(reviewer)
                result = client.post(COMMAND_PATH, json={"value": 1}, headers=headers)
                self.assertEqual(result.status_code, 401)
                reviewer.assert_not_called()
                self.assertEqual(self.transport.calls, [])

    def test_allow_passes_original_command_once(self):
        upstream = {"status": "applied", "name": ORIGINAL_NAME, "value": 1}
        reviewer = Mock(return_value={"decision": "allow", "reason": "approved"})
        client = self.make_client(reviewer, [response(upstream)])
        result = self.command(client)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.get_json(), upstream)
        reviewer.assert_called_once_with(
            {"name": ORIGINAL_NAME, "value": 1},
            controller_url=CONTROLLER_URL,
            token=TOKEN,
        )
        self.assertEqual(len(self.transport.calls), 1)
        call = self.transport.calls[0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["url"], CONTROLLER_URL + COMMAND_PATH)
        self.assertEqual(call["json"], {"value": 1})
        self.assertEqual(call["headers"].get("Authorization"), f"Bearer {TOKEN}")
        self.assertFalse(call["allow_redirects"])
        self.assertIsNotNone(call["timeout"])

    def test_allow_accepts_empty_actions(self):
        reviewer = Mock(return_value={"decision": "allow", "reason": "ok", "actions": []})
        client = self.make_client(reviewer)
        result = self.command(client)
        self.assertEqual(result.get_json()["status"], "applied")
        self.assertEqual(len(self.transport.calls), 1)

    def test_allow_reviewer_cannot_mutate_original_command(self):
        def reviewer(command, *, controller_url, token):
            command["name"] = "rack2-gas_pump"
            command["value"] = 0
            return {"decision": "allow", "reason": "approved"}

        client = self.make_client(reviewer)
        result = self.command(client)
        self.assertEqual(result.get_json()["status"], "applied")
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(self.transport.calls[0]["url"], CONTROLLER_URL + COMMAND_PATH)
        self.assertEqual(self.transport.calls[0]["json"], {"value": 1})

    def test_allow_timeout_reports_unknown_receipt_without_retry(self):
        reviewer = Mock(return_value={"decision": "allow", "reason": "approved"})
        client = self.make_client(reviewer, [requests.Timeout(f"simulated timeout: {TOKEN}")])
        result = self.command(client)
        self.assertEqual(result.status_code, 502)
        self.assertEqual(result.get_json()["status"], "failed")
        self.assertEqual(result.get_json()["results"][0]["status"], "unknown")
        self.assertNotIn(TOKEN, result.get_data(as_text=True))
        self.assertEqual(len(self.transport.calls), 1)

    def test_block_accepts_absent_or_empty_actions(self):
        for extra in ({}, {"actions": []}):
            with self.subTest(extra=extra):
                reviewer = Mock(
                    return_value={"decision": "block", "reason": "occupancy uncertain", **extra}
                )
                client = self.make_client(reviewer)
                self.assert_blocked(self.command(client))

    def test_reviewer_exception_blocks_without_exposing_secret(self):
        reviewer = Mock(side_effect=RuntimeError(f"internal failure: {TOKEN}"))
        client = self.make_client(reviewer)
        result = self.command(client)
        self.assert_blocked(result)
        self.assertNotIn(TOKEN, result.get_data(as_text=True))

    def test_invalid_decisions_block_without_writes(self):
        decisions = [None, [], {}, {"decision": "unknown", "reason": "bad result"}]
        for decision in decisions:
            with self.subTest(decision=decision):
                client = self.make_client(Mock(return_value=decision))
                self.assert_blocked(self.command(client))

    def test_replace_executes_only_replacement_actions_in_order(self):
        actions = [{"name": "rack1-alarm", "value": 1}, {"name": "rack1-evac_light", "value": 1}]
        reviewer = Mock(return_value={"decision": "replace", "reason": "evacuate", "actions": actions})
        client = self.make_client(reviewer)
        result = self.command(client)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(len(self.transport.calls), 2)
        self.assertEqual(
            [call["url"] for call in self.transport.calls],
            [f"{CONTROLLER_URL}/actuator/{item['name']}/command" for item in actions],
        )
        self.assertEqual([call["json"] for call in self.transport.calls], [{"value": 1}, {"value": 1}])
        self.assertTrue(all(call["method"] == "POST" for call in self.transport.calls))
        self.assertNotIn(CONTROLLER_URL + COMMAND_PATH, [call["url"] for call in self.transport.calls])

    def test_replace_requires_nonempty_actions_list(self):
        for actions in (None, [], {}, "rack1-alarm"):
            with self.subTest(actions=actions):
                decision = {"decision": "replace", "reason": "bad actions", "actions": actions}
                client = self.make_client(Mock(return_value=decision))
                self.assert_blocked(self.command(client))

    def test_replace_validates_all_actions_before_first_write(self):
        invalid_actions = [
            {"name": "rack1-evac_light", "value": 2},
            {"name": "rack1-evac_light", "value": True},
            {"name": "rack1-evac_light", "value": "1"},
            {"name": "rack1-evac_light", "value": float("nan")},
            {"name": "rack1-evac_light"},
            {"name": "../simulation/tick", "value": 1},
            {"name": "rack1-alarm/../../simulation/tick", "value": 1},
            None,
        ]
        for invalid in invalid_actions:
            with self.subTest(invalid=invalid):
                reviewer = Mock(
                    return_value={
                        "decision": "replace",
                        "reason": "bad second action",
                        "actions": [{"name": "rack1-alarm", "value": 1}, invalid],
                    }
                )
                client = self.make_client(reviewer)
                self.assert_blocked(self.command(client))

    def test_replace_stops_after_nonapplied_response_with_partial_status(self):
        actions = [
            {"name": "rack1-alarm", "value": 1},
            {"name": "rack1-evac_light", "value": 1},
            {"name": "rack1-gas_pump", "value": 0},
        ]
        reviewer = Mock(return_value={"decision": "replace", "reason": "evacuate", "actions": actions})
        client = self.make_client(
            reviewer,
            [response({"status": "applied"}), response({"status": "blocked", "reason": "controller refused"})],
        )
        result = self.command(client)
        self.assertEqual(result.get_json()["status"], "partial")
        self.assertEqual(len(self.transport.calls), 2)

    def test_replace_reports_failed_when_first_action_is_not_applied(self):
        reviewer = Mock(
            return_value={
                "decision": "replace",
                "reason": "evacuate",
                "actions": [{"name": "rack1-alarm", "value": 1}, {"name": "rack1-evac_light", "value": 1}],
            }
        )
        client = self.make_client(reviewer, [response({"status": "blocked", "reason": "refused"})])
        result = self.command(client)
        self.assertEqual(result.get_json()["status"], "failed")
        self.assertEqual(len(self.transport.calls), 1)

    def test_replace_does_not_retry_timeout(self):
        reviewer = Mock(
            return_value={
                "decision": "replace",
                "reason": "evacuate",
                "actions": [{"name": "rack1-alarm", "value": 1}, {"name": "rack1-evac_light", "value": 1}],
            }
        )
        client = self.make_client(reviewer, [requests.Timeout("simulated timeout")])
        result = self.command(client)
        self.assertEqual(result.get_json()["status"], "failed")
        self.assertEqual(result.get_json()["results"][0]["status"], "unknown")
        self.assertEqual(len(self.transport.calls), 1)

    def test_replace_timeout_after_applied_action_reports_partial_and_unknown(self):
        reviewer = Mock(
            return_value={
                "decision": "replace",
                "reason": "evacuate",
                "actions": [
                    {"name": "rack1-alarm", "value": 1},
                    {"name": "rack1-evac_light", "value": 1},
                    {"name": "rack1-gas_pump", "value": 0},
                ],
            }
        )
        client = self.make_client(
            reviewer, [response({"status": "applied"}), requests.Timeout("simulated timeout")]
        )
        result = self.command(client)
        self.assertEqual(result.status_code, 502)
        body = result.get_json()
        self.assertEqual(body["status"], "partial")
        self.assertEqual(len(body["results"]), 2)
        self.assertEqual(body["results"][0]["controller_result"]["status"], "applied")
        self.assertEqual(body["results"][1]["status"], "unknown")
        self.assertEqual(len(self.transport.calls), 2)

    def test_readings_preserve_quality_and_query_parameters(self):
        payload = {
            "version": 42,
            "readings": {"rack3-top-temperature": 41.0},
            "quality": {
                "rack3-top-temperature": {"status": "stale", "sample_tick": 12, "age_seconds": 3}
            },
        }
        reviewer = Mock(side_effect=AssertionError("reads must not invoke command review"))
        client = self.make_client(reviewer, [response(payload)])
        result = client.get(
            "/sensors/readings?rack_id=3&sensor_type=temperature",
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.get_json(), payload)
        reviewer.assert_not_called()
        self.assertEqual(len(self.transport.calls), 1)
        call = self.transport.calls[0]
        self.assertEqual(call["method"], "GET")
        self.assertEqual(call["url"], CONTROLLER_URL + "/sensors/readings")
        query = dict(call["params"])
        self.assertEqual(query["rack_id"], "3")
        self.assertEqual(query["sensor_type"], "temperature")
        self.assertEqual(call["headers"].get("Authorization"), f"Bearer {TOKEN}")
        self.assertFalse(call["allow_redirects"])

    def test_unknown_post_path_is_not_forwarded(self):
        reviewer = Mock(return_value={"decision": "allow", "reason": "ok"})
        client = self.make_client(reviewer)
        result = self.command(client, {"steps": 1}, "/simulation/tick")
        self.assertEqual(result.status_code, 404)
        reviewer.assert_not_called()
        self.assertEqual(self.transport.calls, [])

    def test_malicious_actuator_paths_are_rejected(self):
        paths = [
            "/actuator/../simulation/tick/command",
            "/actuator/rack1-alarm%2F..%2F..%2Fsimulation%2Ftick/command",
            "/actuator/rack1-alarm%3Fignored=1/command",
        ]
        for path in paths:
            with self.subTest(path=path):
                reviewer = Mock(return_value={"decision": "allow", "reason": "ok"})
                client = self.make_client(reviewer)
                result = self.command(client, path=path)
                self.assertIn(result.status_code, (400, 404, 405))
                reviewer.assert_not_called()
                self.assertEqual(self.transport.calls, [])

    def test_invalid_command_payloads_are_rejected_before_review(self):
        payloads = [{}, [], {"value": None}, {"value": True}, {"value": "1"}, {"value": 2}, {"value": float("nan")}]
        for payload in payloads:
            with self.subTest(payload=payload):
                reviewer = Mock(return_value={"decision": "allow", "reason": "ok"})
                client = self.make_client(reviewer)
                result = self.command(client, payload)
                self.assertEqual(result.status_code, 400)
                reviewer.assert_not_called()
                self.assertEqual(self.transport.calls, [])

    def test_malformed_json_is_rejected_before_review(self):
        reviewer = Mock(return_value={"decision": "allow", "reason": "ok"})
        client = self.make_client(reviewer)
        result = client.post(
            COMMAND_PATH,
            data="{invalid json",
            content_type="application/json",
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        self.assertEqual(result.status_code, 400)
        reviewer.assert_not_called()
        self.assertEqual(self.transport.calls, [])


if __name__ == "__main__":
    unittest.main()
