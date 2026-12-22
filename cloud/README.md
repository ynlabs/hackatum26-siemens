# Audit summaries for one simulated site

This is a post-hackathon AWS design with a Python handler and [SAM template](template.json). The handler has been exercised locally with simulated queue events and a fake DynamoDB client. The template has local structural checks only. No account, deployment, transport to AWS or managed-service test is part of the demo.

**Question for a customer** — If the site loses internet access for an hour, which work can wait? In this design the site keeps local review and audit. Only reporting can fall behind. There is no cloud-to-device command route.

## Run locally

From the repository root with the usual project dependencies, run the following.

```bash
python -B scripts/telemetry_lab.py
python -B scripts/cloud_lab.py
python -B -m unittest discover -s tests -p test_cloud_audit.py -v
```

The first lab reopens a SQLite outbox after a simulated outage. The second runs the [Lambda handler](consumer/handler.py) with two real proxy decisions against an in-memory Controller, replays one summary and injects one malformed message. The warning about a rejected summary is intentional. Look for two stored items and only `invalid` under `rejected`. These labs are separate. No daemon tails or transmits a real audit log.

To replay a local saved episode, pass `--audit PATH_TO_PROXY_AUDIT_JSONL` to either lab. Only terminal `proxy_command` rows enter the experiment. The second lab projects each row to exactly these fields.

```json
{"event_id":"0123456789abcdef0123456789abcdef","source":"agent","status":"blocked"}
```

The source event ID identifies the business event. An SQS message ID identifies the message that needs another delivery attempt. One proposal may cause several replacement actions. This record counts the proposal's final outcome, and cannot reconstruct every device action or measure time to effect.

## Where failures go

| Failure | Behaviour | Evidence |
|---|---|---|
| Connection drops before acknowledgement | Keep the local record for replay | SQLite experiment |
| Commit succeeds and the reply is lost | Conditional insert protects the original. Compare the old item with the replay and acknowledge identical data | Fake client and timeout test |
| Same ID, different status | Preserve the first item and flag the conflicting message | Mixed-batch test |
| Malformed message or transient write error | Return failed message IDs to SQS. Successful records in the same completed invocation stay acknowledged | Handler tests |
| Repeated failure | Queue redrive policy sets a receive limit of five. A CloudWatch alarm watches the dead-letter queue | Template only, no notification target configured |

The consumer requests only receive, delete and attribute access for its source queue and conditional PutItem for its table in the explicit data-access policy. The site publisher would need its own identity with permission to send summaries to its queue. No publisher credentials or application tokens are in the template. The Lambda timeout is 15 seconds and the queue visibility timeout is 90 seconds. SQS delivery and handler retries still require duplicate handling.

## What must be verified before an AWS demo

1. Validate packaging and the transformed IAM role in a sandbox. Review resource cost, data retention and the permitted data source. Use synthetic summaries only.
2. Connect an authenticated sender outside the control process. Limit disk growth and alert on outbox age. Remove a queued local row only when SQS acknowledges it. Track database persistence separately.
3. Inject a duplicate, a conflicting status, a write failure and a poison message. Check the real batch response, final record, dead-letter arrival, operator notification and replay process.
4. Test disconnect and process restart. The audit outbox cannot restore the proxy's in-flight device decisions. Test those separately. The table currently has no lifecycle policy or time index. Define both from reporting and retention requirements.

**Design references** · [SQS event source mapping](https://docs.aws.amazon.com/lambda/latest/dg/services-sqs-configure.html) · [Partial batch failure handling](https://docs.aws.amazon.com/lambda/latest/dg/services-sqs-errorhandling.html) · [DynamoDB conditional writes](https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_PutItem.html) · [SAM SQS event](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/sam-property-function-sqs.html)
