"""Exercise the unified A/B/C proxy against the official simulator, entirely offline.

This is a deterministic integration check, not an HTTP/LLM benchmark. The
simulator advances only after the response batch has completed. No live
Controller is contacted. Only the replay experiment supplies recorded proposals.
"""

import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack
from copy import deepcopy
import importlib
import json
import logging
from math import isfinite
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from proxy_app import ProxyRuntime, Settings
from c_safety_decision import Command


class OfflineResponse:
    def __init__(self, body, status_code=200):
        self.body = deepcopy(body)
        self.status_code = status_code

    def json(self):
        # A transport response is a detached snapshot, never the live model.
        return deepcopy(self.body)


class OfflineTransport:
    """Only implement public observation routes and the normal command route."""

    def __init__(self, simulator, *, tick_hz=1.0):
        self.simulator = simulator
        self.tick_hz = tick_hz
        self.tick = 0
        self.writes = []

    def request(self, method, url, **kwargs):
        parsed = urlsplit(url)
        if parsed.scheme != "http" or parsed.netloc != "offline.invalid":
            raise ValueError("Offline transport refuses any external destination.")
        path = parsed.path
        if method == "GET":
            readers = {
                "/run/status": self.simulator.episode_status,
                "/sensors/readings": self.simulator.get_readings,
                "/actuators": self.simulator.list_actuators,
            }
            if path in readers:
                return OfflineResponse(readers[path]())
            if path == "/simulation/clock":
                return OfflineResponse({"hz": self.tick_hz, "ticks": self.tick,
                                        "running": True, "stopping": False, "errors": 0})
        parts = path.strip("/").split("/")
        if method == "POST" and len(parts) == 3 and parts[0] == "actuator" and parts[2] == "command":
            value = kwargs["json"]["value"]
            body = self.simulator.command_actuator(parts[1], value)
            self.writes.append({"tick": self.tick, "name": parts[1], "value": value,
                                "status": body.get("status"), "reason": body.get("reason")})
            return OfflineResponse(body, 400 if "error" in body else 200)
        raise ValueError(f"Route is not part of the offline transport: {method} {path}")


def run_case(vendor_code, *, scenario="early_fire", seed=42, ticks=600,
             baseline=False, time_scale=5.0, profile="realistic", guardrails=False,
             replay=None, automatic=True):
    """Return scores and integration evidence, without writing result files."""
    schedule = defaultdict(list)
    outcomes = Counter()
    for tick, name, value in replay or ():
        if type(tick) is not int or not 0 <= tick < ticks:
            raise ValueError("Invalid proposal tick")
        schedule[tick].append(Command.parse(name, value))
    vendor_code = Path(vendor_code).resolve()
    if not (vendor_code / "controller" / "Controller.py").is_file():
        raise ValueError("--vendor-code must contain controller/Controller.py")
    if type(ticks) is not int or ticks <= 0 or not isfinite(time_scale) or time_scale <= 0:
        raise ValueError("ticks must be a positive integer and time_scale must be positive and finite")
    if str(vendor_code) not in sys.path:
        sys.path.insert(0, str(vendor_code))
    from controller.Controller import SensorController
    from controller.DataCenterModel import DataCenter

    audit_counts = Counter()
    blocked_reasons = Counter()
    b_veto_tags = Counter()
    first_actions = {}
    first_by_rack = defaultdict(dict)
    sampling_failures = []

    with tempfile.TemporaryDirectory(prefix="integrated-fire-") as directory, ExitStack() as stack:
        stack.enter_context(patch.dict("os.environ", {
            "SIMULATION_TIME_SCALE": str(time_scale),
            "SIMULATION_REALISM_PROFILE": profile,
            "SIMULATION_GUARDRAILS_ENABLED": "1" if guardrails else "0",
        }))
        simulator = SensorController(DataCenter(), audit_log_path=Path(directory) / "controller-audit.jsonl",
                                     logTarget=logging.Logger("offline-vendor", level=logging.ERROR))
        started = simulator.start_episode(scenario, seed, duration_ticks=ticks)
        if "error" in started:
            raise ValueError(started["error"])
        transport = OfflineTransport(simulator)

        def clock():
            return 100.0 + transport.tick

        # Keep all local evidence ages on the same simulated wall clock. Raw
        # sample_tick, quality, values and effective actuator feedback remain
        # exactly as supplied by the official Controller.
        modules = ("proxy_app", "a_continuous_observation.collector",
                   "a_continuous_observation.observation_service",
                   "a_continuous_observation.sensor_cleaning", "b_risk.b_assessment",
                   "b_risk.interlock", "b_risk.risk_estimator", "b_risk.occupancy_risk")
        for name in modules:
            stack.enter_context(patch.object(importlib.import_module(name), "monotonic", clock))

        def audit(event):
            kind = event.get("event", "unknown")
            audit_counts[kind] += 1
            if kind == "b_review" and event.get("assessment", {}).get("block"):
                b_veto_tags.update(event["assessment"].get("tags", []))
            if kind == "proxy_command":
                result = event.get("result", {})
                if result.get("status") == "blocked":
                    blocked_reasons[result.get("reason", "unknown")] += 1

        settings = Settings(controller_url="http://offline.invalid", token="offline-test-token",
                            auto_response=automatic)
        runtime = ProxyRuntime(settings, transport=transport, audit=audit)
        # UnifiedReviewer captures its default clock at function definition.
        runtime.c.clock = clock
        if not baseline and not callable(getattr(runtime, "respond_once", None)):
            raise RuntimeError("This checkout does not implement ProxyRuntime.respond_once().")

        for tick in range(ticks):
            transport.tick = tick
            if not baseline:
                if runtime.sample_once():
                    if automatic:
                        runtime.respond_once()
                else:
                    sampling_failures.append({"tick": tick, "error": runtime.error})
            for cmd in schedule.get(tick, ()):
                if baseline:
                    # Only the in-memory simulator, never an HTTP endpoint.
                    response = transport.request("POST", f"http://offline.invalid/actuator/{cmd.name}/command",
                                                 json={"value": cmd.value}).json()
                else:
                    response = runtime.command(cmd.name, cmd.value)
                if (response.get("status") not in ("applied", "already_commanded", "blocked")
                        or response.get("reason") in ("AUDIT_UNAVAILABLE", "INTEGRATION_REVIEW_ERROR")):
                    raise RuntimeError("Unexpected offline proposal outcome")
                outcomes[response["status"]] += 1
            simulator.tick(push=False)

        result = simulator.episode_result()
        capabilities = simulator.capabilities()
        for action in transport.writes:
            label = f"{action['name'].split('-', 1)[1]}={action['value']}:{action['status']}"
            rack = action["name"].split("-", 1)[0]
            first_actions.setdefault(label, {"rack": rack, "tick": action["tick"]})
            first_by_rack[rack].setdefault(label, action["tick"])
        metrics = ("safety_score", "asset_score", "combined_score", "fatalities",
                   "near_miss_dose", "total_hardware_loss")
        return {
            "mode": "offline_unified_proxy_no_agent" if replay is None else "fixed_proposals",
            "proposal_outcomes": dict(outcomes),
            "timing": "Before each tick, sample and respond if enabled, then replay any scheduled proposals.",
            "scenario": scenario, "seed": seed, "duration_ticks": ticks,
            "status": result["status"], "baseline": baseline,
            "time_scale": time_scale, "simulation_tick_hz": 1.0,
            "realism_profile": capabilities["realism_profile"],
            "controller_guardrails_enabled": capabilities["guardrails_enabled"],
            **{key: result["score"].get(key) for key in metrics},
            "sampling_failures": sampling_failures,
            "controller_write_count": len(transport.writes),
            ("first_automatic" if replay is None else "first_actions"): first_actions,
            "first_by_rack": dict(first_by_rack),
            "proxy_audit_counts": dict(audit_counts), "blocked_reasons": dict(blocked_reasons),
            "b_veto_tags": dict(b_veto_tags),
            "fatality_ticks": {row["rack_id"]: row["fatality_tick"] for row in
                               result["score"]["racks"] if row["fatality"]},
            "fire_events": [event for event in result["world_events"] if event["event"] in
                            ("suppressed_by_water", "fire_flaming", "fire_smouldering")],
            "commands": transport.writes,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vendor-code", required=True, type=Path)
    parser.add_argument("--scenario", default="early_fire")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--ticks", type=int, default=600)
    parser.add_argument("--time-scale", type=float, default=5.0)
    parser.add_argument("--profile", choices=("realistic", "conservative", "harsh"), default="realistic")
    parser.add_argument("--guardrails", action="store_true",
                        help="Enable the simulator's extra guardrails for a separate comparison (off by default)")
    parser.add_argument("--baseline", action="store_true", help="Advance the same seeded world without automatic response or Agent")
    args = parser.parse_args()
    try:
        result = run_case(args.vendor_code, scenario=args.scenario, seed=args.seed,
                          ticks=args.ticks, baseline=args.baseline,
                          time_scale=args.time_scale, profile=args.profile, guardrails=args.guardrails)
    except (ValueError, RuntimeError) as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2, allow_nan=False))
    return 1 if result["sampling_failures"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
