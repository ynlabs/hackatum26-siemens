import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from decision_dashboard import DecisionFeed
from proxy_app import ProxyRuntime, Settings, create_app
from proxy_audit import JsonlAudit
from test_proxy_app import FakeController


class DashboardTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.log = JsonlAudit(Path(directory) / "audit.jsonl")
        self.addCleanup(self.log.close)
        self.plant = FakeController()
        self.runtime = ProxyRuntime(Settings(controller_url="http://controller.invalid", token="test-token",
                     agent_token="test-agent", operator_token="test-operator"),
                                    audit=self.log, transport=self.plant)
        self.client = create_app(self.runtime).test_client()
        self.auth = {"Authorization": "Bearer test-operator"}

    def feed(self):
        return self.client.get("/aegis/decisions", headers=self.auth).get_json()

    def test_page_public_data_authenticated_and_polling_never_calls_plant(self):
        self.assertEqual(self.client.get("/aegis/ui").status_code, 200)
        self.assertEqual(self.client.get("/aegis/decisions").status_code, 401)
        self.assertEqual(self.feed()["rows"], [])
        self.assertEqual(self.plant.calls, [])

    def test_original_proposal_keeps_its_own_reviews_and_replacement_feedback(self):
        self.plant.heat_rack()
        self.assertTrue(self.runtime.sample_once())
        original = self.runtime.command("rack5-gas_pump", 1)
        self.runtime.command("rack6-alarm", 1, source="automatic")
        calls = len(self.plant.calls)
        rows = self.feed()["rows"]
        self.assertEqual({r["source"] for r in rows}, {"agent", "automatic"})
        row = next(r for r in rows if r["id"] == original["request_id"])
        self.assertEqual(row["name"], "rack5-gas_pump")
        self.assertEqual(row["c"]["decision"], "replace")
        self.assertEqual(row["result"]["decision"], "replace")
        self.assertTrue(row["result"]["replacements"])
        self.assertEqual(row["episode"], self.plant.episode)
        self.assertIsNotNone(row["b"])
        self.assertNotIn("readings", json.dumps(rows))
        self.assertNotIn("test-token", json.dumps(rows))
        self.assertEqual(rows, self.feed()["rows"])
        self.assertEqual(calls, len(self.plant.calls))

    def test_unknown_delivery_stays_unknown_and_early_block_has_no_reviews(self):
        self.runtime.command("rack1-alarm", 1)
        self.runtime.sample_once()
        self.plant.timeout_write = True
        self.runtime.command("rack2-alarm", 1)
        rows = {r["name"]: r for r in self.feed()["rows"]}
        self.assertEqual(rows["rack2-alarm"]["result"]["status"], "delivery_unknown")
        self.assertIsNone(rows["rack1-alarm"]["b"])
        self.assertEqual(rows["rack1-alarm"]["result"]["status"], "blocked")

    def test_partial_line_process_filter_and_per_source_retention(self):
        feed = DecisionFeed(self.log.path, "current")
        feed.limit = 2
        def event(rid, source="agent", process="current"):
            return dict(process_id=process, event="request_received", request_id=rid, source=source,
                        logged_at="2026-11-29T00:00:00Z", command={"name": "rack1-alarm", "value": 1})
        for record in (event("old", process="prior"), event("one"), event("a", "automatic"),
                       event("b", "automatic"), event("c", "automatic")):
            self.log(record)
        with self.log.path.open("ab", buffering=0) as stream:
            stream.write(json.dumps(event("two")).encode())
            self.assertEqual({r["id"] for r in feed.snapshot()["rows"]}, {"one", "b", "c"})
            stream.write(b"\n")
        self.assertEqual({r["id"] for r in feed.snapshot()["rows"]}, {"one", "two", "b", "c"})
