"""Offline audit replay. The two SQLite files stand in for edge and remote storage.

Only terminal request summaries cross the simulated boundary. No AWS credentials,
network calls, device operations, or changes to the input audit file.
"""
import argparse
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory


def summary(event):
    if not isinstance(event, dict):
        raise ValueError("Expected an object.")
    if event.get("event") != "proxy_command":
        return None
    outcome = event.get("result")
    if (type(event.get("schema_version")) is not int or event["schema_version"] != 1
            or not isinstance(event.get("event_id"), str)
            or not re.fullmatch("[0-9a-f]{32}", event["event_id"])
            or event.get("source") not in ("agent", "automatic")
            or not isinstance(outcome, dict)
            or outcome.get("status") not in ("applied", "blocked", "already_commanded", "delivery_unknown")):
        raise ValueError("Invalid terminal audit event.")
    return event["event_id"], event["source"], outcome["status"]


def open_store(path):
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, source TEXT, status TEXT)")
    return db


def remember(db, record):
    """Deduplicate exact replays only. A changed payload is an integrity error."""
    with db:
        inserted = db.execute("INSERT INTO events VALUES (?, ?, ?) ON CONFLICT(id) DO NOTHING", record)
        if inserted.rowcount == 0:
            previous = db.execute("SELECT * FROM events WHERE id=?", (record[0],)).fetchone()
            if previous != record:
                raise ValueError("Event ID conflict.")
            return False
    return True


def count(db):
    return db.execute("SELECT count(*) FROM events").fetchone()[0]


def drain(edge, send):
    """Release each local record only after the remote sink acknowledges it."""
    while (row := edge.execute("SELECT * FROM events ORDER BY rowid LIMIT 1").fetchone()):
        send(row)
        with edge:
            edge.execute("DELETE FROM events WHERE id=?", (row[0],))


def exercise(events):
    with TemporaryDirectory(prefix="aegis-replay-") as directory, closing(
            open_store(Path(directory) / "receiver.db")) as receiver:
        path = Path(directory) / "outbox.db"
        with closing(open_store(path)) as edge:
            for event in events:
                record = summary(event)
                if record is not None:
                    remember(edge, record)
            queued = count(edge)
            if not queued:
                raise ValueError("No complete proxy_command events found.")

            def disconnected(row):
                raise ConnectionError("Simulated outage")

            try:
                drain(edge, disconnected)
            except ConnectionError:
                pass
            retained = count(edge)

        # Closing and reopening tests persistence, not power-loss durability.
        with closing(open_store(path)) as edge:
            def lost_ack(row):
                remember(receiver, row)
                raise TimeoutError("Simulated reply lost after commit")

            try:
                drain(edge, lost_ack)
            except TimeoutError:
                pass
            uncertain = count(edge)
            accepted = count(receiver)
            duplicates = 0

            def recovered(row):
                nonlocal duplicates
                if not remember(receiver, row):
                    duplicates += 1

            drain(edge, recovered)
            return dict(queued=queued, offline_retained=retained, ack_lost_local=uncertain,
                        ack_lost_remote=accepted, duplicates=duplicates,
                        unique_remote=count(receiver), remaining=count(edge))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audit", type=Path, help="One saved episode's proxy_audit.jsonl")
    args = parser.parse_args()
    if args.audit:
        with args.audit.open(encoding="utf-8") as handle:
            result = exercise(json.loads(line) for line in handle if line.strip())
    else:
        events = (dict(schema_version=1, event="proxy_command", event_id=f"{i:032x}",
                       source="agent", result={"status": status}) for i, status in enumerate(
                           ("applied", "already_commanded", "blocked"), 1))
        result = exercise(events)
    print(json.dumps(result, indent=2))
    if not (result["queued"] == result["offline_retained"] == result["ack_lost_local"]
            == result["unique_remote"] and result["duplicates"] == result["ack_lost_remote"] == 1
            and result["remaining"] == 0):
        raise SystemExit("Replay invariant failed.")


if __name__ == "__main__":
    main()
