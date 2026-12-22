"""Measure proxy processing time from one saved episode's JSONL audit export.

The window runs from request_received to proxy_command. It includes synchronous
controller calls during that request. Agent inference and later device motion
are outside the window. Percentiles use nearest rank over complete requests.

Each process/request pair needs one timestamp at each endpoint and matching
sources. Missing endpoints count as incomplete; duplicates, invalid times and
conflicting sources count as invalid. Counts only cover the supplied export.
"""

import argparse
from collections import defaultdict
from dataclasses import dataclass, field
import json
import math
from pathlib import Path
import sys


SOURCES = ("agent", "automatic")
START, END = "request_received", "proxy_command"


@dataclass
class Trace:
    times: dict = field(default_factory=dict)
    source: str = ""
    invalid: bool = False

    def add_endpoint(self, event):
        name, source = event["event"], event.get("source")
        stamp = event.get("monotonic_at")
        if (name in self.times or source not in SOURCES
                or (self.source and source != self.source)
                or type(stamp) not in (int, float)):
            self.invalid = True
            return
        try:
            stamp = float(stamp)
        except OverflowError:
            self.invalid = True
            return
        if not math.isfinite(stamp):
            self.invalid = True
            return
        self.source = source
        self.times[name] = stamp


def summarize(lines):
    traces = defaultdict(Trace)
    malformed = diagnostics = 0
    for line in lines:
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            malformed += 1
            continue
        if (not isinstance(event, dict) or type(event.get("schema_version")) is not int
                or event["schema_version"] != 1
                or not isinstance(event.get("event"), str) or not event["event"]):
            malformed += 1
            continue
        if event["event"] == "automatic_response_state":
            if "request_id" in event and event["request_id"] is None and event.get("source") == "automatic":
                diagnostics += 1
            else:
                malformed += 1
            continue
        key = (event.get("process_id"), event.get("request_id"))
        if not all(isinstance(part, str) and part for part in key):
            malformed += 1
            continue
        # An intermediate review can be the only surviving record of a request.
        trace = traces[key]
        if event["event"] in (START, END):
            trace.add_endpoint(event)

    samples = {source: [] for source in SOURCES}
    incomplete = invalid = 0
    for trace in traces.values():
        if trace.invalid:
            invalid += 1
        elif START not in trace.times or END not in trace.times:
            incomplete += 1
        else:
            duration_ms = (trace.times[END] - trace.times[START]) * 1000
            if duration_ms < 0 or not math.isfinite(duration_ms):
                invalid += 1
            else:
                samples[trace.source].append(duration_ms)
    return samples, incomplete, invalid, malformed, diagnostics


def nearest_rank(sorted_samples, percent):
    index = math.ceil(len(sorted_samples) * percent / 100) - 1
    return sorted_samples[index]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("audit", type=Path, help="Path to one episode's proxy_audit.jsonl")
    args = parser.parse_args(argv)
    try:
        with args.audit.open("rb") as handle:
            samples, incomplete, invalid, malformed, diagnostics = summarize(handle)
    except OSError as exc:
        print(f"Cannot read {args.audit}: {exc.strerror}", file=sys.stderr)
        return 1

    print("Source     Samples    p50 (ms)    p95 (ms)")
    for source, values in samples.items():
        values.sort()
        p50 = f"{nearest_rank(values, 50):.2f}" if values else "-"
        p95 = f"{nearest_rank(values, 95):.2f}" if values else "-"
        print(f"{source:<10} {len(values):>7} {p50:>11} {p95:>11}")
    print(f"Excluded requests: {incomplete} incomplete, {invalid} invalid")
    print(f"Skipped records: {malformed} malformed, {diagnostics} diagnostic")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
