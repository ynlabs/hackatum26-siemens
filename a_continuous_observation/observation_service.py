"""Poll Controller observations independently of the Agent and Proxy."""

import argparse
import json
import logging
import os
from collections import deque
from copy import deepcopy
from getpass import getpass
from math import isfinite
from threading import Event, Lock, Thread
from time import monotonic
from urllib.error import HTTPError
from uuid import uuid4

from .collector import DEFAULT_POLL_INTERVAL, collect
from .sensor_cleaning import B_SENSOR_TYPES, DEFAULT_MAX_AGE_SECONDS, rack_snapshots


logger = logging.getLogger(__name__)


class ObservationService:
    """Clean captures synchronously, or collect them with a standalone worker.

    The unified Proxy owns scheduling and calls reset/ingest/latest_frame;
    it does not start this class's optional standalone background worker.
    """

    def __init__(self, controller_url, token, *, publish_observation=None, publish_frame=None,
                 max_age_seconds=DEFAULT_MAX_AGE_SECONDS):
        if (type(max_age_seconds) not in (int, float) or not 0 < max_age_seconds
                or not isfinite(max_age_seconds)):
            raise ValueError("max_age_seconds must be positive and finite.")
        self._url = controller_url
        self._token = token
        self._max_age_seconds = max_age_seconds
        self._lock = Lock()
        self._stop = Event()
        self._thread = None
        self._publish = publish_observation
        self._publish_frame = publish_frame
        self._reset_run()

    def _reset_run(self, run_id=None):
        self._run_id = uuid4().hex if run_id is None else run_id
        self._external_run = run_id is not None
        self._latest = None
        self._racks = {}
        self._history = {}
        self._last_attempt_at = None
        self._last_result = None
        self._last_error = None

    def reset(self, run_id):
        """Clear A history using the same confirmed run ID as B and C.

        Only the external scheduler may use this mode. A still-running
        standalone worker could publish a capture from before the reset.
        """
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("Expected a nonempty run ID.")
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                raise RuntimeError("Stop A's standalone worker before externally resetting it.")
            self._reset_run(run_id)

    def start(self):
        """Start a new collection run. Return False if a worker is still active."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop.clear()
            self._reset_run()
            self._thread = Thread(target=self._run, name="controller-observations", daemon=True)
            self._thread.start()
            return True

    def stop(self, timeout=2.0):
        """Request a stop and report whether the worker has finished."""
        with self._lock:
            self._stop.set()
            thread = self._thread
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    def latest(self):
        """Return a copy of the last successful sensor capture and its receipt times."""
        with self._lock:
            return deepcopy(self._latest)

    def latest_rack(self, rack_id, *, now=None):
        """Return B-shaped observations with receipt times and local expiry applied."""
        with self._lock:
            return self._latest_rack_locked(rack_id, monotonic() if now is None else now)

    def _latest_rack_locked(self, rack_id, now):
        if rack_id not in self._racks:
            return None
        sensors, actuators = deepcopy(self._racks[rack_id])
        sensor_at = self._latest["sensor_received_at"]
        actuator_at = self._latest["actuator_received_at"]
        for name, value in sensors["readings"].items():
            if (value is not None and sensors["quality"][name]["status"] == "good"
                and not 0 <= now - self._history[name][-1]["received_at"] < self._max_age_seconds):
                sensors["readings"][name] = None
        if actuator_at is None or not 0 <= now - actuator_at < self._max_age_seconds:
            actuators["details"].clear()
        return {
            "sensor_snapshot": sensors,
            "actuator_snapshot": actuators,
            "sensor_received_at": sensor_at,
            "actuator_received_at": actuator_at,
        }

    def rack_validity(self, rack_id):
        """Explain which current observations can be used for assessment."""
        observation = self.latest_rack(rack_id)
        if observation is None:
            return None
        sensors = observation["sensor_snapshot"]
        validity = {}
        for name, value in sensors["readings"].items():
            status = sensors["quality"].get(name, {}).get("status")
            usable = status == "good" and value is not None
            reason = None
            if not usable:
                reason = status if status in ("stale", "missing") else "unavailable_or_invalid"
            validity[name] = {"usable": usable, "reason": reason}
        return {"sensors": validity, "actuator_feedback": sorted(observation["actuator_snapshot"]["details"])}

    def history(self, sensor_name):
        """Return up to 30 distinct valid samples with their original ticks."""
        with self._lock:
            return deepcopy(list(self._history.get(sensor_name, ())))

    def trend(self, sensor_name):
        """Return the change across consecutive usable ticks, or None."""
        rack, _, _ = sensor_name.partition("-")
        with self._lock:
            samples = self._history.get(sensor_name)
            if samples is None or len(samples) < 2:
                return None
            previous, current = samples[-2], samples[-1]
            readings = self._racks[int(rack[4:])][0]
            quality = readings["quality"].get(sensor_name, {})
            if (
                quality.get("status") != "good"
                or readings["readings"].get(sensor_name) is None
                or current["sample_tick"] - previous["sample_tick"] != 1
                or not 0 <= monotonic() - current["received_at"] < self._max_age_seconds
            ):
                return None
            return current["value"] - previous["value"]

    def status(self):
        with self._lock:
            running = self._thread is not None and self._thread.is_alive()
            sensor_at = None if self._latest is None else self._latest["sensor_received_at"]
            return {
                "running": running,
                "stopping": running and self._stop.is_set(),
                "run_id": self._run_id,
                "last_attempt_at": self._last_attempt_at,
                "last_result": self._last_result,
                "last_error": self._last_error,
                "sensor_received_at": sensor_at,
                "sensor_response_age_s": None if sensor_at is None else monotonic() - sensor_at,
                "actuator_received_at": None if self._latest is None else self._latest["actuator_received_at"],
            }

    def ingest(self, capture):
        """Update the same observation state for live delivery or replay recording."""
        capture = deepcopy(capture)
        partial = capture["actuator_received_at"] is None
        with self._lock:
            if (self._latest is not None
                and capture["sensor_snapshot"]["version"] < self._latest["sensor_snapshot"]["version"]):
                if self._external_run:
                    raise ValueError("Version regressed; the external scheduler must confirm a new run.")
                attempted_at = self._last_attempt_at
                self._reset_run()
                self._last_attempt_at = attempted_at
            self._update_capture(capture)
            self._last_result = "partial" if partial else "ok"
            self._last_error = "Actuator response unavailable" if partial else None

    def _update_capture(self, capture):
        sensor_at = capture["sensor_received_at"]
        # The bundled Controller's age_seconds is a tick delta. Apply the
        # local seconds limit separately using the first receipt of each tick.
        racks = {}
        for rack_id, sensors, actuators in rack_snapshots(capture, max_age_seconds=float("inf")):
            for position in ("top", "bottom"):
                for sensor_type in sorted(B_SENSOR_TYPES):
                    sensors["readings"].setdefault(f"rack{rack_id}-{position}-{sensor_type}", None)
            for name, value in sensors["readings"].items():
                if value is None or sensors["quality"][name]["status"] != "good":
                    continue
                tick = sensors["quality"][name]["sample_tick"]
                samples = self._history.setdefault(name, deque(maxlen=30))
                if samples:
                    previous = samples[-1]
                    if tick <= previous["sample_tick"]:
                        if tick < previous["sample_tick"] or value != previous["value"]:
                            sensors["readings"][name] = None
                        continue
                samples.append({"sample_tick": tick, "value": value, "received_at": sensor_at})
            racks[rack_id] = (sensors, actuators)
        self._latest = capture
        self._racks = racks

    def latest_frame(self):
        """Return a B-ready full frame and its run ID, evaluated at one instant."""
        with self._lock:
            now = monotonic()
            if self._latest is None:
                return None
            observations = [self._latest_rack_locked(rack, now) for rack in sorted(self._racks)]
            sensors = {"version": self._latest["sensor_snapshot"]["version"],
                       "readings": {}, "quality": {}}
            actuators = {"details": {}}
            for observation in observations:
                sensors["readings"].update(observation["sensor_snapshot"]["readings"])
                sensors["quality"].update(observation["sensor_snapshot"]["quality"])
                actuators["details"].update(observation["actuator_snapshot"]["details"])
            return self._run_id, {
                "rack_ids": tuple(sorted(self._racks)),
                "sensor_snapshot": sensors,
                "actuator_snapshot": actuators,
                "sensor_received_at": self._latest["sensor_received_at"],
                "actuator_received_at": self._latest["actuator_received_at"],
            }

    def _run(self):
        while not self._stop.is_set():
            started_at = monotonic()
            with self._lock:
                self._last_attempt_at = started_at
            try:
                capture = collect(self._url, self._token)
            except (OSError, ValueError) as error:
                with self._lock:
                    self._last_result = "failed"
                    self._last_error = str(error)
                logger.warning("Controller collection failed: %s", error)
                if isinstance(error, HTTPError) and error.code == 401:
                    return
            else:
                partial = capture["actuator_received_at"] is None
                self.ingest(capture)
                logger.info("Controller observation collected (%s)", "partial" if partial else "ok")
                if self._publish_frame is not None:
                    try:
                        run_id, frame = self.latest_frame()
                        self._publish_frame(run_id, **frame)
                    except Exception:
                        logger.exception("Could not publish Controller frame")
                if self._publish is not None:
                    for rack_id in range(1, 11):
                        try:
                            self._publish(rack_id, **self.latest_rack(rack_id))
                        except Exception:
                            logger.exception("Could not publish rack %s", rack_id)

            self._stop.wait(max(0.0, DEFAULT_POLL_INTERVAL - (monotonic() - started_at)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preview-rack", type=int, choices=range(1, 11),
                        help="Print the B callback payload for this rack once per collection")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    url = os.getenv("CONTROLLER_URL", "http://127.0.0.1:6060")
    token = os.getenv("CONTROLLER_AUTH_TOKEN") or os.getenv("AGENT_TOKEN")
    token = token or getpass("Controller API token: ").strip()
    if not token:
        raise SystemExit("Controller API token is required")

    def preview(rack_id, **observation):
        if rack_id == args.preview_rack:
            print(json.dumps({"rack_id": rack_id, **observation}, indent=2), flush=True)

    service = ObservationService(url, token, publish_observation=preview if args.preview_rack else None)
    service.start()
    try:
        while service.status()["running"]:
            service._thread.join(timeout=1.0)
    except KeyboardInterrupt:
        service.stop()
        return 0
    return 1 if service.status()["last_result"] == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
