"""Run the Lambda handler offline. The fake implements only this lab's PutItem contract."""
import argparse
import json
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cloud.consumer import handler
from scripts.telemetry_lab import summary


class MemoryDynamo:
    class exceptions:
        class ConditionalCheckFailedException(Exception):
            def __init__(self, item):
                self.response = {"Item": item}

    def __init__(self):
        self.items = {}

    def put_item(self, *, TableName, Item, ConditionExpression, ReturnValuesOnConditionCheckFailure):
        if (TableName != "local" or ConditionExpression != "attribute_not_exists(event_id)"
                or ReturnValuesOnConditionCheckFailure != "ALL_OLD"):
            raise ValueError("Unexpected conditional write")
        key = Item["event_id"]["S"]
        if key in self.items:
            raise self.exceptions.ConditionalCheckFailedException(self.items[key])
        self.items[key] = Item


def message(event, identifier):
    record = summary(event)
    if record is None:
        return None
    data = dict(zip(("event_id", "source", "status"), record, strict=True))
    return {"messageId": identifier, "body": json.dumps(data)}


def run(events):
    client = MemoryDynamo()
    batch = []
    seen = 0
    failures = []
    with patch.object(handler, "CLIENT", client), patch.dict("os.environ", TABLE_NAME="local"):
        for i, event in enumerate(events):
            record = message(event, str(i))
            if record is None:
                continue
            if not seen:
                batch.append({**record, "messageId": "replayed"})
            batch.append(record)
            seen += 1
            if len(batch) == 10:
                failures.extend(handler.handler({"Records": batch}, None)["batchItemFailures"])
                batch.clear()
        if not seen:
            raise ValueError("No complete terminal event")
        # This message tests partial batch errors without including private data.
        batch.append({"messageId": "invalid", "body": "{}"})
        failures.extend(handler.handler({"Records": batch}, None)["batchItemFailures"])
    if failures != [{"itemIdentifier": "invalid"}]:
        raise RuntimeError("Unexpected batch response")
    return dict(summaries=seen, messages=seen + 2, unique_stored=len(client.items),
                rejected=failures, simulated=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audit", type=Path)
    args = parser.parse_args()
    if args.audit:
        with args.audit.open(encoding="utf-8") as handle:
            report = run(json.loads(line) for line in handle if line.strip())
    else:
        from scripts.delivery_lab import Lab
        with Lab().open() as lab:
            lab.propose()
            lab.propose()
            report = run(lab.events)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
