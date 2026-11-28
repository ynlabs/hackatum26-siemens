"""Replay A's recorded sensor evidence through B without contacting a Controller."""

import argparse
import json
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
import sys
from unittest.mock import patch

from .b_assessment import BAssessment
from . import interlock
from . import occupancy_risk
from . import risk_estimator
from .risk_estimator import valid_number
from .proposal_policy import ACTUATORS, DEVICE_NAME


CHANGE_FIELDS = ("p_occ", "occupancy_latched", "egress_status", "proposal_review")


class ReplayInputError(ValueError):
    pass


@dataclass
class ReplayClock:
    offset: float = 0.0

    def __call__(self) -> float:
        return self.offset


def parse_proposal(text: str) -> tuple[str, int]:
    name, separator, value = text.partition("=")
    target = DEVICE_NAME.fullmatch(name)
    if not separator or target is None or target["device"] not in ACTUATORS or value not in {"0", "1"}:
        raise argparse.ArgumentTypeError("Expected a known rack actuator and binary value, such as rack5-alarm=1.")
    return name, int(value)


def _invalid_number(value):
    raise ReplayInputError("JSON includes a non-finite number.")


def _read_frame(line: str) -> dict:
    try:
        frame = json.loads(line, parse_constant=_invalid_number)
    except json.JSONDecodeError as exc:
        raise ReplayInputError(f"Invalid or truncated JSON at column {exc.colno}.") from None
    if not isinstance(frame, dict):
        raise ReplayInputError("Expected a JSON object.")
    if any(not isinstance(frame.get(key), str) or not frame[key].strip() for key in ("run_id", "source")):
        raise ReplayInputError("run_id and source must be non-empty strings.")
    rack_id = frame.get("rack_id")
    if type(rack_id) is not int or rack_id not in range(1, 11):
        raise ReplayInputError("rack_id must be an integer from 1 to 10.")
    offset = frame.get("frame_offset_s")
    if not valid_number(offset, 0):
        raise ReplayInputError("frame_offset_s must be finite and non-negative.")
    if not valid_number(frame.get("sensor_received_offset_s"), 0, offset):
        raise ReplayInputError("sensor_received_offset_s must be between zero and frame_offset_s.")
    if "actuator_received_offset_s" not in frame:
        raise ReplayInputError("actuator_received_offset_s is required and may be null.")
    actuator_received = frame["actuator_received_offset_s"]
    if actuator_received is not None and not valid_number(actuator_received, 0, offset):
        raise ReplayInputError("actuator_received_offset_s must be null or between zero and frame_offset_s.")
    sensors, actuators = frame.get("sensor_snapshot"), frame.get("actuator_snapshot")
    if not isinstance(sensors, dict) or not all(isinstance(sensors.get(key), dict) for key in ("readings", "quality")):
        raise ReplayInputError("sensor_snapshot must contain readings and quality objects.")
    if not isinstance(actuators, dict) or not isinstance(actuators.get("details"), dict):
        raise ReplayInputError("actuator_snapshot must contain a details object.")
    return frame


def replay(lines, *, proposals=(), simulation_tick_hz=1.0):
    """Yield one isolated B assessment per frame, resetting when run_id changes."""
    clock = ReplayClock()
    targeted_proposals = {}
    for name, value in proposals:
        target = DEVICE_NAME.fullmatch(name)
        if target is None or target["device"] not in ACTUATORS or type(value) is not int or value not in (0, 1):
            raise ReplayInputError("Expected a known rack actuator and binary diagnostic value.")
        targeted_proposals.setdefault(int(target["rack"]), []).append((name, value))

    current_run = None
    seen_racks = set()
    previous = {}
    for line_number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            frame = _read_frame(line)
            reset = current_run != frame["run_id"]
            if not reset and frame["frame_offset_s"] < clock.offset:
                raise ReplayInputError("Frame offsets must not regress within one run.")
        except ReplayInputError as exc:
            raise ReplayInputError(f"Line {line_number}: {exc}") from None

        rack_id = frame["rack_id"]
        seen_racks.add(rack_id)
        clock.offset = frame["frame_offset_s"]
        with ExitStack() as stack:
            for module in (interlock, risk_estimator, occupancy_risk):
                stack.enter_context(patch.object(module, "monotonic", clock))
            if reset:
                current_run = frame["run_id"]
                assessor = BAssessment(clock=clock, simulation_tick_hz=simulation_tick_hz)
                assessor.begin_run(current_run)
                previous.clear()
            assessment = assessor.observe(
                rack_id, frame["sensor_snapshot"], frame["actuator_snapshot"],
                sensor_received_at=frame["sensor_received_offset_s"],
                actuator_received_at=frame["actuator_received_offset_s"],
            )
            # Captured readings do not establish when a model saw the world.
            diagnostics = [
                {"source": "diagnostic", "actuator": name, "value": value,
                 **assessor.review_command(name, value, source_tick=None, world_tick=None)}
                for name, value in targeted_proposals.get(rack_id, ())
            ]

        old = previous.get(rack_id, {})
        new = {key: assessment[key] for key in CHANGE_FIELDS}
        changes = {key: {"previous": old.get(key), "current": value}
                   for key, value in new.items() if key not in old or value != old[key]}
        previous[rack_id] = new
        yield {
            "event": "frame_assessment", "line_number": line_number, "run_id": current_run,
            "source": frame["source"], "run_reset": reset, "rack_id": rack_id,
            "frame_offset_s": clock.offset, "sensor_received_offset_s": frame["sensor_received_offset_s"],
            "actuator_received_offset_s": frame["actuator_received_offset_s"],
            "assessment": assessment, "changes": changes, "diagnostic_proposals": diagnostics,
        }

    if current_run is None:
        raise ReplayInputError("No observation frames found.")
    unmatched = targeted_proposals.keys() - seen_racks
    if unmatched:
        racks = ", ".join(str(rack) for rack in sorted(unmatched))
        raise ReplayInputError(f"No observations for diagnostic rack(s): {racks}.")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="A observation JSONL file")
    parser.add_argument("--tick-hz", type=float, default=1.0, help="Controller tick frequency during capture (default 1)")
    parser.add_argument("--proposal", type=parse_proposal, action="append", default=[],
                        help="Assess a diagnostic proposal at each matching rack frame; no commands are sent")
    args = parser.parse_args(argv)
    if not valid_number(args.tick_hz, 0):
        parser.error("--tick-hz must be finite and nonnegative")
    try:
        with args.input.open(encoding="utf-8-sig") as source:
            for result in replay(source, proposals=args.proposal, simulation_tick_hz=args.tick_hz):
                print(json.dumps(result, allow_nan=False))
    except (OSError, UnicodeError, ReplayInputError) as exc:
        print(f"Replay failed: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
