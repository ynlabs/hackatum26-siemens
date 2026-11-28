"""Clean one collected Controller snapshot for the A-to-B handoff."""

import argparse
import json
import logging
import sys
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from time import monotonic


DEFAULT_MAX_AGE_SECONDS = 2.0  # Matches the default in BAssessment.
# Published ranges from the bundled Controller DeviceCatalog, also usable offline.
SENSOR_RANGES = {
    "temperature": (-20, 1200),
    "smoke": (0, 100),
    "oxygen": (0, 22),
    "proximity": (0, 1),
    "humidity": (0, 100),
    "pressure": (-200, 400),
    "co2": (300, 60000),
    "gas_agent": (0, 60),
    "airflow": (0, 25),
    "power": (0, 30),
}
RACKS = {f"rack{rack_id}" for rack_id in range(1, 11)}
B_SENSOR_TYPES = SENSOR_RANGES.keys()
B_ACTUATOR_TYPES = ("door_lock", "alarm", "evac_light", "gas_pump", "power_breaker",
                    "sprinkler", "hvac", "exhaust_fan")
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SampleEvidence:
    tick: int
    value: int | float
    expires_at: float


def finite_number(value):
    return type(value) is int or (type(value) is float and isfinite(value))


def clean_sensor_snapshot(snapshot, last_ticks=None, *, elapsed=0.0,
                          max_age_seconds=DEFAULT_MAX_AGE_SECONDS,
                          received_at=0.0, sample_evidence=None):
    readings = snapshot["readings"]
    quality = snapshot["quality"]
    cleaned = {}
    cleaned_quality = {}

    for name in dict.fromkeys([*readings, *quality]):
        rack, _, channel = name.partition("-")
        position, _, sensor_type = channel.partition("-")
        if rack not in RACKS or position not in ("top", "bottom") or sensor_type not in SENSOR_RANGES:
            logger.warning("Ignoring unrecognized sensor name: %s", name)
            continue

        metadata = quality.get(name)
        value = readings.get(name)
        cleaned[name] = None
        if isinstance(metadata, dict):
            tick = metadata.get("sample_tick")
            age = metadata.get("age_seconds")
            valid_tick = type(tick) is int and tick >= 0
            valid_age = finite_number(age) and age >= 0
            status = metadata.get("status")
            cleaned_quality[name] = {
                "status": status if isinstance(status, str) else None,
                "sample_tick": tick if valid_tick else None,
                "age_seconds": age if valid_age else None,
            }
        if not isinstance(metadata, dict):
            continue
        if status in ("stale", "missing"):
            if finite_number(value):
                cleaned[name] = value
            continue
        if status != "good":
            continue

        lower, upper = SENSOR_RANGES[sensor_type]
        if not finite_number(value) or not lower <= value <= upper:
            continue

        if not valid_tick or not valid_age:
            continue
        expires_at = received_at + max_age_seconds - age
        if last_ticks is not None:
            previous = last_ticks.get(name, tick)
            if tick < previous:
                logger.warning("Ignoring out-of-order sample for %s: tick %s < %s", name, tick, previous)
                continue
            last_ticks[name] = tick
        if sample_evidence is not None:
            previous = sample_evidence.get(name)
            if previous is not None and tick < previous.tick:
                continue
            if previous is not None and tick == previous.tick:
                if previous.value != value:
                    logger.warning("Conflicting values for %s at tick %s", name, tick)
                    continue
                expires_at = min(expires_at, previous.expires_at)
            sample_evidence[name] = SampleEvidence(tick, value, expires_at)
        if 0 <= elapsed and received_at + elapsed < expires_at:
            cleaned[name] = value

    # The raw integrity hash covers the original response, whose readings changed here.
    return {
        "version": snapshot["version"],
        "readings": cleaned,
        "quality": cleaned_quality,
    }


def clean_capture(capture):
    return {
        **capture,
        "sensor_snapshot": clean_sensor_snapshot(capture["sensor_snapshot"]),
    }


def clean_actuator_details(details, rack_id):
    cleaned = {}
    for device in B_ACTUATOR_TYPES:
        name = f"rack{rack_id}-{device}"
        row = details.get(name)
        if not isinstance(row, dict):
            continue
        commanded = row.get("commanded")
        effective = row.get("effective")
        faulted = row.get("faulted")
        if (
            finite_number(commanded) and commanded in (0, 1)
            and finite_number(effective) and 0 <= effective <= 1
            and type(faulted) is bool
        ):
            cleaned[name] = {"commanded": commanded, "effective": effective, "faulted": faulted}
            # Controller health is optional diagnostic evidence. Keep a valid
            # reported value without inventing a healthy default or making
            # existing commanded/effective feedback depend on this extension.
            health = row.get("health")
            if finite_number(health) and 0 <= health <= 1:
                cleaned[name]["health"] = health
    return cleaned


def rack_snapshots(capture, last_ticks=None, *, frame_at=None,
                   max_age_seconds=DEFAULT_MAX_AGE_SECONDS, sample_evidence=None):
    """Yield the cleaned sensor and actuator snapshots for each rack."""
    sensor_at = capture["sensor_received_at"]
    sensors = clean_sensor_snapshot(
        capture["sensor_snapshot"], last_ticks,
        elapsed=0.0 if frame_at is None else frame_at - sensor_at,
        max_age_seconds=max_age_seconds,
        received_at=sensor_at, sample_evidence=sample_evidence,
    )
    actuator_received_at = capture["actuator_received_at"]
    details = capture["actuator_snapshot"]["details"] if actuator_received_at is not None else {}
    if frame_at is not None and actuator_received_at is not None:
        if not 0 <= frame_at - actuator_received_at < max_age_seconds:
            details = {}

    for rack_id in range(1, 11):
        prefix = f"rack{rack_id}-"
        yield (
            rack_id,
            {
                "version": sensors["version"],
                "readings": {
                    name: value for name, value in sensors["readings"].items()
                    if name.startswith(prefix) and name.rsplit("-", 1)[-1] in B_SENSOR_TYPES
                },
                "quality": {
                    name: metadata for name, metadata in sensors["quality"].items()
                    if name.startswith(prefix) and name.rsplit("-", 1)[-1] in B_SENSOR_TYPES
                },
            },
            {"details": clean_actuator_details(details, rack_id)},
        )


def publish_clean_capture(capture, publish_observation, *, last_ticks=None,
                          max_age_seconds=DEFAULT_MAX_AGE_SECONDS, sample_evidence=None):
    """Publish the same per-rack snapshots to B during live operation."""
    for rack_id, sensors, actuators in rack_snapshots(
        capture, last_ticks, frame_at=monotonic(), max_age_seconds=max_age_seconds,
        sample_evidence=sample_evidence,
    ):
        publish_observation(
            rack_id, sensors, actuators,
            sensor_received_at=capture["sensor_received_at"],
            actuator_received_at=capture["actuator_received_at"],
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path, help="JSON file from collector.py")
    args = parser.parse_args()
    capture = json.loads(args.capture.read_text(encoding="utf-8"))
    json.dump(clean_capture(capture), sys.stdout, indent=2)
    print()


if __name__ == "__main__":
    main()
