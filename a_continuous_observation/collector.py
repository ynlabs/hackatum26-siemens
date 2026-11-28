"""Collect raw Controller snapshots for A."""

import argparse
import json
import os
import sys
from getpass import getpass
from math import isfinite
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.request import Request, urlopen


DEFAULT_POLL_INTERVAL = 0.5


def fetch_snapshot(base_url, token, path):
    request = Request(
        f"{base_url.rstrip('/')}/{path}",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urlopen(request, timeout=5) as response:
        body = response.read()
        received_at = monotonic()
    return json.loads(body), received_at


def collect(base_url, token, *, fetch=None):
    """Collect one frame; an integration owner may supply its bounded transport.

    ``fetch(base_url, token, path)`` returns the complete JSON response and the
    local monotonic receipt time. Neither this collector nor its caller should
    relabel the supplied simulator's tick-based ages as wall-clock seconds.
    """
    fetch = fetch_snapshot if fetch is None else fetch
    sensors, sensor_received_at = fetch(base_url, token, "sensors/readings")
    if (
        not isinstance(sensors, dict)
        or not isinstance(sensors.get("timestamp"), str)
        or type(sensors.get("version")) is not int
        or sensors["version"] < 0
        or type(sensors.get("count")) is not int
        or not isinstance(sensors.get("readings"), dict)
        or not isinstance(sensors.get("quality"), dict)
        or sensors["count"] != len(sensors["readings"])
    ):
        raise ValueError("Invalid sensor snapshot envelope")

    try:
        actuators, actuator_received_at = fetch(base_url, token, "actuators")
        if not isinstance(actuators, dict) or not isinstance(actuators.get("details"), dict):
            raise ValueError("Invalid actuator snapshot envelope")
    except (OSError, ValueError) as error:
        print(f"Actuator snapshot unavailable: {error}", file=sys.stderr)
        actuators, actuator_received_at = {"details": {}}, None
    return {
        "sensor_snapshot": sensors,
        "actuator_snapshot": actuators,
        "sensor_received_at": sensor_received_at,
        "actuator_received_at": actuator_received_at,
    }


def poll_controller(base_url, token, *, interval=DEFAULT_POLL_INTERVAL):
    """Yield new captures, retrying failed sensor requests on the next poll."""
    while True:
        started_at = monotonic()
        try:
            capture = collect(base_url, token)
        except HTTPError as error:
            if error.code == 401:
                raise
            print(f"Sensor snapshot unavailable: {error}", file=sys.stderr)
        except (OSError, ValueError) as error:
            print(f"Sensor snapshot unavailable: {error}", file=sys.stderr)
        else:
            yield capture
        sleep(max(0, interval - (monotonic() - started_at)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--poll", action="store_true", help="Write one raw JSON line per poll")
    parser.add_argument("--interval", type=float, default=DEFAULT_POLL_INTERVAL)
    args = parser.parse_args()
    if not isfinite(args.interval) or args.interval <= 0:
        parser.error("--interval must be a positive finite number")

    base_url = os.getenv("CONTROLLER_URL", "http://127.0.0.1:6060")
    token = os.getenv("AGENT_TOKEN") or getpass("Controller API token: ").strip()
    try:
        if args.poll:
            for capture in poll_controller(base_url, token, interval=args.interval):
                print(json.dumps(capture), flush=True)
            return 0
        snapshot = collect(base_url, token)
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError) as error:
        print(f"Controller snapshot failed: {error}", file=sys.stderr)
        return 1
    json.dump(snapshot, sys.stdout, indent=2)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
