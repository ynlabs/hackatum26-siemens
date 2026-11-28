"""Write UTF-8 per-rack observations for B's JSONL replay."""

import argparse
import json
import os
import sys
from getpass import getpass
from pathlib import Path
from time import monotonic
from urllib.error import HTTPError
from uuid import uuid4

from .collector import DEFAULT_POLL_INTERVAL, poll_controller
from .observation_service import ObservationService
from .sensor_cleaning import finite_number


def write_frame(output, capture, *, run_id, origin, frame_at, service=None):
    if service is None:
        service = ObservationService("", "")
    previous_run = service.status()["run_id"]
    service.ingest(capture)
    current_run = service.status()["run_id"]
    if previous_run != current_run:
        run_id = current_run
        origin = capture["sensor_received_at"]
    for rack_id in range(1, 11):
        observation = service.latest_rack(rack_id, now=frame_at)
        sensor_at = observation["sensor_received_at"]
        actuator_at = observation["actuator_received_at"]
        record = {
            "run_id": run_id,
            "source": "recorded",
            "rack_id": rack_id,
            "frame_offset_s": frame_at - origin,
            "sensor_received_offset_s": sensor_at - origin,
            "actuator_received_offset_s": None if actuator_at is None else actuator_at - origin,
            "sensor_snapshot": observation["sensor_snapshot"],
            "actuator_snapshot": observation["actuator_snapshot"],
        }
        print(json.dumps(record, ensure_ascii=False, allow_nan=False), file=output)
    output.flush()
    return run_id, origin


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--capture", type=Path, help="Convert one saved collector.py capture")
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--interval", type=float, default=DEFAULT_POLL_INTERVAL, help="Seconds between live samples")
    args = parser.parse_args()
    if not finite_number(args.interval) or args.interval <= 0:
        parser.error("--interval must be a positive finite number")
    run_id = args.run_id or uuid4().hex

    if args.capture:
        capture = json.loads(args.capture.read_text(encoding="utf-8"))
        receipts = [capture["sensor_received_at"]]
        if capture["actuator_received_at"] is not None:
            receipts.append(capture["actuator_received_at"])
        # Legacy captures have receipt times but no run start or delivery time.
        with args.output.open("x", encoding="utf-8") as output:
            write_frame(output, capture, run_id=run_id, origin=min(receipts), frame_at=max(receipts))
        return

    base_url = os.getenv("CONTROLLER_URL", "http://127.0.0.1:6060")
    token = os.getenv("AGENT_TOKEN") or getpass("Controller API token: ").strip()
    with args.output.open("x", encoding="utf-8") as output:
        origin = monotonic()
        service = ObservationService(base_url, token)
        try:
            for capture in poll_controller(base_url, token, interval=args.interval):
                run_id, origin = write_frame(
                    output, capture, run_id=run_id, origin=origin,
                    frame_at=monotonic(), service=service,
                )
        except KeyboardInterrupt:
            pass
        except HTTPError as error:
            print(f"Controller rejected the API token: {error}", file=sys.stderr)
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
