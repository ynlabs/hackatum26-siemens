"""Offline export of Proxy request traces and diagnostics linked to one episode.

No timestamp guessing and no simulator access. An export is a snapshot; even
an 'exported' status does not prove that every command in the episode was logged.
"""

import argparse
import json
import os
from pathlib import Path
import tempfile

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = ROOT / "logs" / "proxy" / "audit.jsonl"
DIAGNOSTIC_EVENT = "automatic_response_state"


def audit_source_path(value=None):
    path = Path(value) if value else DEFAULT_SOURCE
    return path if path.is_absolute() else ROOT / path


def _write_export(output, events):
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent,
                                         prefix=".audit-export-", delete=False) as handle:
            temporary = Path(handle.name)
            for event in events:
                handle.write(json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n")
        temporary.replace(output)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _validate_record(event):
    if (not isinstance(event, dict) or event.get("schema_version") != 1
            or any(not isinstance(event.get(key), str) or not event[key]
                   for key in ("process_id", "event"))):
        raise ValueError("Unsupported audit record.")
    if event["event"] == "proxy_started":
        if (event.get("source") != "system" or "request_id" not in event or event["request_id"] is not None
                or not event.get("event_id") or type(event.get("pending_count")) is not int
                or event["pending_count"] < 0 or "episode_id" in event):
            raise ValueError("Unsupported startup record.")
    elif event["event"] == DIAGNOSTIC_EVENT:
        # This known observation event is not a device request. Validate its
        # own identity before exempting it from request-trace requirements.
        if (type(event["schema_version"]) is not int
                or "request_id" not in event or event["request_id"] is not None
                or event.get("source") != "automatic"
                or any(not isinstance(event.get(key), str) or not event[key]
                       for key in ("event_id", "assessment_id", "episode_id"))):
            raise ValueError("Unsupported diagnostic record.")
    elif not isinstance(event.get("request_id"), str) or not event["request_id"]:
        raise ValueError("Unsupported request record.")


def export_audit(source, output, episode_id):
    """Save request traces and episode diagnostics in source order, with metadata.

    File errors propagate to the caller, which can keep simulation results even
    when an audit export fails. A missing source is an explicit nonfatal status.
    """
    source, output = Path(source), Path(output)
    if source.resolve() == output.resolve():
        raise ValueError("Audit output must differ from the live source.")
    metadata = {"proxy_audit_status": "episode_unknown", "proxy_audit_event_count": 0,
                "proxy_audit_request_count": 0, "proxy_audit_incomplete_request_count": 0,
                "proxy_audit_diagnostic_count": 0,
                "proxy_audit_warnings": [],
                "proxy_audit_note": "Snapshot of explicitly linked requests and diagnostics; full episode coverage is not established."}
    warnings = metadata["proxy_audit_warnings"]
    if not isinstance(episode_id, str) or not episode_id:
        warnings.append("No episode ID is available; no requests were assigned by time.")
        _write_export(output, [])
        return metadata
    try:
        with source.open("rb") as handle:
            # Read only the observed length, even while the Proxy appends.
            size = os.fstat(handle.fileno()).st_size
            data = handle.read(size)
    except FileNotFoundError:
        metadata["proxy_audit_status"] = "missing"
        warnings.append("Proxy audit source is missing; existing Agent logs cannot supply missing evidence.")
        _write_export(output, [])
        return metadata
    if len(data) != size:
        warnings.append("Audit source changed or was truncated during export.")
    lines = data.split(b"\n")
    if lines[-1]:
        warnings.append("Trailing record has no newline and was skipped; export again after it is flushed.")
    lines = lines[:-1]
    records = []
    invalid = 0
    for line in lines:
        if not line.strip():
            continue
        try:
            event = json.loads(line)
            _validate_record(event)
            if event["event"] != "proxy_started":
                records.append(event)
        except (ValueError, UnicodeDecodeError):
            invalid += 1
    if invalid:
        warnings.append(f"Skipped {invalid} malformed or unsupported records.")
    key = lambda event: (event["process_id"], event["request_id"])
    requests = [event for event in records if event["event"] != DIAGNOSTIC_EVENT]
    selected = {key(event) for event in requests if event.get("episode_id") == episode_id}
    events = [event for event in records
              if (event.get("episode_id") == episode_id if event["event"] == DIAGNOSTIC_EVENT
                  else key(event) in selected)]
    diagnostic_count = sum(event["event"] == DIAGNOSTIC_EVENT for event in events)
    incomplete = 0
    for request_key in selected:
        trace = [event for event in requests if key(event) == request_key]
        names = {event["event"] for event in trace}
        if not {"request_received", "proxy_command"} <= names:
            incomplete += 1
        episodes = {event["episode_id"] for event in trace if event.get("episode_id")}
        if len(episodes) > 1:
            warnings.append("A linked request spans multiple episodes; its whole trace was retained.")
    if incomplete:
        warnings.append(f"{incomplete} linked requests lack a request_received or proxy_command record.")
    status = "partial" if warnings else "exported"
    if not selected:
        if diagnostic_count:
            status = "partial" if warnings else "diagnostics_only"
            metadata["proxy_audit_note"] = (
                "Diagnostic observations only; no device requests are explicitly linked to this episode. "
                "This does not prove there were no commands or establish full episode coverage.")
        else:
            status = "no_matching_requests"
            warnings.append("No request explicitly matches this episode; this does not prove there were no commands.")
    metadata.update(proxy_audit_status=status, proxy_audit_event_count=len(events),
                    proxy_audit_request_count=len(selected), proxy_audit_incomplete_request_count=incomplete,
                    proxy_audit_diagnostic_count=diagnostic_count)
    _write_export(output, events)
    return metadata


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--output", type=Path, required=True)
    episode = parser.add_mutually_exclusive_group(required=True)
    episode.add_argument("--episode-id")
    episode.add_argument("--result", type=Path, help="Read episode_id from a saved result.json")
    args = parser.parse_args()
    try:
        episode_id = args.episode_id
        if args.result is not None:
            episode_id = json.loads(args.result.read_text(encoding="utf-8")).get("episode_id")
        metadata = export_audit(args.input, args.output, episode_id)
        args.output.with_suffix(".metadata.json").write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(metadata, ensure_ascii=False, indent=2))
        return 0 if metadata["proxy_audit_status"] in {"exported", "diagnostics_only"} else 2
    except (OSError, ValueError, AttributeError) as exc:
        # Avoid including arbitrary file contents or request data in diagnostics.
        print(f"Audit export failed: {type(exc).__name__}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
