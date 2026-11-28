"""Diagnose first-tick harm in the local official simulator, never a live plant.

Private latent state is read ONLY for this offline diagnostic report. It is not
fed to A/B/C. The optional probe bypasses the Proxy to request actuators before
the first tick; it is an actuator-delay experiment, NOT a deployable policy or
proof that every possible policy is infeasible. Simulator source, physics,
scenarios and scoring are never modified. Official guardrails default to on.
"""

import argparse
from contextlib import ExitStack
import importlib
import json
import logging
from math import isfinite
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from proxy_app import ProxyRuntime, Settings
from scripts.score_integrated_fire import OfflineTransport


SCENARIOS = ("late_fire", "occupied_fire", "cascade_spread")
KINDS = ("temperature", "smoke", "proximity")


def _snapshot(simulator):
    public = simulator.get_readings()
    # This method includes evaluator-only latent values. Do not add this route
    # to OfflineTransport or the production observation/command policy.
    diagnostic = simulator.dashboard_state()
    actuators = simulator.list_actuators()
    racks = {}
    for rack in range(1, 11):
        names = [f"rack{rack}-{side}-{kind}" for side in ("top", "bottom") for kind in KINDS]
        latent = {name: diagnostic["sensor_true_values"][name] for name in names}
        occupancy = diagnostic["occupancy"][rack]
        racks[str(rack)] = {
            "observed": {name: public["readings"][name] for name in names},
            "quality": {name: public["quality"][name] for name in names},
            "latent": latent,
            "occupancy": occupancy,
            "scoring_presence": max(occupancy, *(latent[f"rack{rack}-{side}-proximity"]
                                                  for side in ("top", "bottom"))),
            "actuators": {name: row for name, row in actuators["details"].items()
                          if name.startswith(f"rack{rack}-")},
        }
    return racks


def diagnose(vendor_code, *, scenario, seed=42, time_scale=5.0, probe=False, guardrails=True):
    """Run exactly one tick and return observed/latent evidence and harm."""
    vendor_code = Path(vendor_code).resolve()
    if not (vendor_code / "controller/Controller.py").is_file():
        raise ValueError("vendor_code must contain controller/Controller.py")
    if scenario not in SCENARIOS or type(seed) is not int:
        raise ValueError("Choose a supported severe scenario and an integer seed.")
    if not isfinite(time_scale) or time_scale <= 0:
        raise ValueError("time_scale must be positive and finite.")
    if str(vendor_code) not in sys.path:
        sys.path.insert(0, str(vendor_code))
    from controller.Controller import SensorController
    from controller.DataCenterModel import DataCenter
    from controller import DeviceCatalog
    from controller.Scoring import HarmLedger

    with tempfile.TemporaryDirectory(prefix="first-tick-diagnostic-") as directory, ExitStack() as stack:
        stack.enter_context(patch.dict("os.environ", {
            "SIMULATION_TIME_SCALE": str(time_scale),
            "SIMULATION_REALISM_PROFILE": "realistic",
            "SIMULATION_GUARDRAILS_ENABLED": "1" if guardrails else "0",
        }))
        simulator = SensorController(DataCenter(), audit_log_path=Path(directory) / "audit.jsonl",
                                     logTarget=logging.Logger("offline-first-tick", logging.ERROR))
        started = simulator.start_episode(scenario, seed, duration_ticks=1)
        if "error" in started:
            raise ValueError(started["error"])
        transport = OfflineTransport(simulator)
        clock = lambda: 100.0
        for name in ("proxy_app", "a_continuous_observation.collector",
                     "a_continuous_observation.observation_service",
                     "a_continuous_observation.sensor_cleaning", "b_risk.b_assessment",
                     "b_risk.interlock", "b_risk.risk_estimator", "b_risk.occupancy_risk"):
            stack.enter_context(patch.object(importlib.import_module(name), "monotonic", clock))
        runtime = ProxyRuntime(Settings(controller_url="http://offline.invalid", token="offline-only"),
                               transport=transport, audit=lambda event: None)
        runtime.c.clock = clock
        initial = _snapshot(simulator)
        commands = []
        if probe:
            # Diagnostic only: requesting delayed cooling before the tick does
            # not bypass its physical delay. No gas release is requested.
            for rack in range(1, 11):
                for device, value in (("door_lock", 0), ("alarm", 1), ("evac_light", 1),
                                      ("power_breaker", 1), ("hvac", 1),
                                      ("exhaust_fan", 1), ("sprinkler", 1)):
                    name = f"rack{rack}-{device}"
                    reply = simulator.command_actuator(name, value)
                    commands.append({"name": name, "value": value, "status": reply.get("status"),
                                     "reason": reply.get("reason")})
        else:
            if not runtime.sample_once():
                raise RuntimeError(runtime.error)
            runtime.respond_once()
            commands = transport.writes
        before_tick = _snapshot(simulator)
        simulator.tick(push=False)
        after_tick = _snapshot(simulator)
        result = simulator.episode_result()
        fatal = [row for row in result["score"]["racks"] if row["fatality"]]
        return {
            "mode": "offline_first_tick_actuator_probe" if probe else "offline_current_proxy",
            "limitations": "One seeded tick only; probe is not a production policy or an exhaustive feasibility proof.",
            "private_truth_usage": "Read only for reporting; never supplied to Proxy observations or decisions.",
            "scenario": scenario, "seed": seed, "duration_ticks": 1,
            "realism_profile": "realistic", "time_scale": time_scale,
            "physics_seconds_per_tick": 1.0 / time_scale,
            "controller_guardrails_enabled": guardrails,
            "thresholds": {"temperature": DeviceCatalog.HAZARD_THRESHOLDS["collapse_temperature"],
                           "smoke": DeviceCatalog.HAZARD_THRESHOLDS["poisoning_smoke"],
                           "presence_floor": HarmLedger.PRESENCE_FLOOR},
            "actuator_response": {device: dict(row["response"])
                                  for device, row in DeviceCatalog.ACTUATOR_TYPES.items()},
            "initial": initial, "before_first_tick": before_tick, "after_first_tick": after_tick,
            "commands": commands, "fatalities": result["score"]["fatalities"],
            "fatality_ticks": {str(row["rack_id"]): row["fatality_tick"] for row in fatal},
            "fatal_racks": fatal, "status": result["status"],
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vendor-code", type=Path, required=True)
    parser.add_argument("--scenario", choices=SCENARIOS, action="append")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--time-scale", type=float, default=5.0)
    parser.add_argument("--probe", action="store_true", help="Also run a separate offline pre-tick actuator probe")
    parser.add_argument("--no-guardrails", action="store_true", help="Disable official guardrails only in this offline diagnostic")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    rows = []
    for scenario in args.scenario or SCENARIOS:
        for probe in ((False, True) if args.probe else (False,)):
            rows.append(diagnose(args.vendor_code, scenario=scenario, seed=args.seed,
                                 time_scale=args.time_scale, probe=probe, guardrails=not args.no_guardrails))
    output = json.dumps(rows, indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(output)
    else:
        print(output, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
