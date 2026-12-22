"""Contract checks, with no AWS calls or credentials."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from cloud.consumer import handler
from scripts.cloud_lab import MemoryDynamo, message, run
from scripts.delivery_lab import Lab


class ConsumerTests(unittest.TestCase):
    def setUp(self):
        self.db = MemoryDynamo()
        self.event = dict(event="proxy_command", event_id="a"*32, schema_version=1,
                          source="agent", result={"status": "blocked", "reason": "private"},
                          credentials="private")

    def test_real_proxy_outcomes_plus_duplicate_and_malformed_message(self):
        with Lab().open() as lab, self.assertLogs(handler.LOG, level="WARNING"):
            lab.propose()
            lab.propose()
            self.assertEqual(run(lab.events), dict(summaries=2, messages=4, unique_stored=2,
                                                   rejected=[{"itemIdentifier": "invalid"}], simulated=True))
            self.assertEqual(len(lab.plant.writes), 1)

    def test_event_id_replay_is_safe_and_changed_content_fails_only_that_message(self):
        first = message(self.event, "sqs-1")
        self.assertNotIn("private", first["body"])
        self.assertEqual(set(json.loads(first["body"])), {"event_id", "source", "status"})
        records = [first, message(self.event, "sqs-2"),
                   message({**self.event, "result": {"status": "applied"}}, "sqs-3"),
                   message({**self.event, "event_id": "b"*32}, "sqs-4")]
        with self.assertLogs(handler.LOG, level="WARNING") as logs:
            reply = handler.consume({"Records": records}, self.db, "local")
        self.assertEqual(reply, {"batchItemFailures": [{"itemIdentifier": "sqs-3"}]})
        self.assertNotIn("private", str(logs.output))
        self.assertEqual(len(self.db.items), 2)
        self.assertEqual(self.db.items["a"*32]["status"], {"S": "blocked"})

    def test_commit_followed_by_lost_reply_is_deduplicated(self):
        batch = {"Records": [message(self.event, "a")]}
        put = self.db.put_item

        def lost_reply(**kw):
            put(**kw)
            raise TimeoutError("private")

        with patch.object(self.db, "put_item", side_effect=lost_reply), self.assertLogs(handler.LOG) as logs:
            failed = handler.consume(batch, self.db, "local")
        self.assertEqual(failed, {"batchItemFailures": [{"itemIdentifier": "a"}]})
        self.assertNotIn("private", str(logs.output))
        self.assertEqual(handler.consume(batch, self.db, "local"), {"batchItemFailures": []})
        self.assertEqual(len(self.db.items), 1)

    def test_rejects_unexpected_fields_sources_and_values(self):
        data = json.loads(message(self.event, "1")["body"])
        for edit in (dict(token="secret"), dict(source="other"), dict(status="wrong"), dict(event_id=True)):
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                handler.parse(json.dumps({**data, **edit}))
        with self.assertRaises(KeyError):
            handler.consume({"Records": [{"body": "{}"}]}, self.db, "local")

    def test_template_and_consumer_agree_on_batch_contract(self):
        root = Path(__file__).resolve().parents[1] / "cloud"
        resources = json.loads((root / "template.json").read_text())["Resources"]
        consumer = resources["Consumer"]["Properties"]
        source = consumer["Events"]["Batch"]["Properties"]
        queue = resources["Summaries"]["Properties"]
        self.assertEqual(source["FunctionResponseTypes"], ["ReportBatchItemFailures"])
        self.assertEqual(source["Queue"], {"Fn::GetAtt": ["Summaries", "Arn"]})
        self.assertGreaterEqual(queue["VisibilityTimeout"], 6 * consumer["Timeout"])
        self.assertEqual(queue["RedrivePolicy"]["deadLetterTargetArn"],
                         {"Fn::GetAtt": ["FailedSummaries", "Arn"]})
        self.assertTrue((root / consumer["CodeUri"] / "handler.py").is_file())
        self.assertEqual(consumer["Handler"], "handler.handler")
        self.assertEqual(consumer["Environment"]["Variables"]["TABLE_NAME"], {"Ref": "Events"})
        self.assertEqual(resources["Events"]["Properties"]["KeySchema"][0]["AttributeName"], "event_id")
        acl = consumer["Policies"][0]["Statement"]
        self.assertEqual({action for entry in acl for action in entry["Action"]},
                         {"sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes", "dynamodb:PutItem"})
        self.assertTrue(all(entry["Resource"] != "*" for entry in acl))
