"""Consume only the three fields emitted by the AEGIS summary adapter."""
import json
import logging
import os
import re

LOG = logging.getLogger(__name__)
CLIENT = None


def parse(body):
    record = json.loads(body)
    if (not isinstance(record, dict) or set(record) != {"event_id", "source", "status"}
            or not isinstance(record["event_id"], str)
            or not re.fullmatch("[0-9a-f]{32}", record["event_id"])
            or record["source"] not in ("agent", "automatic")
            or record["status"] not in ("applied", "blocked", "already_commanded", "delivery_unknown")):
        raise ValueError("Invalid command summary")
    return {key: {"S": value} for key, value in record.items()}


def store(client, table, item):
    try:
        client.put_item(TableName=table, Item=item,
                        ConditionExpression="attribute_not_exists(event_id)",
                        ReturnValuesOnConditionCheckFailure="ALL_OLD")
    except client.exceptions.ConditionalCheckFailedException as conflict:
        # A retry may have a different SQS message ID. Only the original
        # producer event ID plus identical data makes a replay harmless.
        if conflict.response.get("Item") != item:
            raise ValueError("Conflicting event or missing previous item") from None


def consume(event, client, table):
    failures = []
    for message in event["Records"]:
        # Without a valid SQS identifier, fail the batch rather than lose data.
        identifier = message["messageId"]
        if not isinstance(identifier, str) or not identifier:
            raise ValueError("Missing SQS identifier")
        try:
            store(client, table, parse(message["body"]))
        except Exception as exc:
            # Retry isolated failures. Never log the body or vendor error text.
            LOG.warning("Command summary rejected (%s)", type(exc).__name__)
            failures.append({"itemIdentifier": identifier})
    return {"batchItemFailures": failures}


def handler(event, context):
    global CLIENT
    if CLIENT is None:
        import boto3
        CLIENT = boto3.client("dynamodb")
    return consume(event, CLIENT, os.environ["TABLE_NAME"])
