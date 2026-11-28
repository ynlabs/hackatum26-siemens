"""Run the official Siemens physics and scoring locally, with no HTTP or live actuator I/O."""

import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from b_assessment import BAssessment
from run_b_proxy import BackgroundSampler, WarningDispatcher
import template_integration


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vendor-code", required=True, type=Path)
    parser.add_argument("--scenario", choices=("early_fire", "occupied_fire", "late_fire"), default="early_fire")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--ticks", type=int, default=600)
    parser.add_argument("--recorded-warnings", type=Path, help="Optional same-episode schedule for both arms")
    parser.add_argument("--baseline", action="store_true", help="Run without the automatic response")
    args = parser.parse_args()
    os.environ.setdefault("SIMULATION_TIME_SCALE", "5.0")  # Official local-deploy and Docker defaults.
    sys.path.insert(0, str(args.vendor_code.resolve()))
    from controller.Controller import SensorController
    from controller.DataCenterModel import DataCenter

    schedule = defaultdict(list)
    if args.recorded_warnings:
        record = json.loads(args.recorded_warnings.read_text(encoding="utf-8-sig"))
        if (record["scenario"], record["seed"], record["duration_ticks"]) != (args.scenario, args.seed, args.ticks):
            parser.error("Recorded episode does not match the requested run.")
        for command in record["commands"]:
            if (command["status"] != "applied" or command["requested"] != 1
                    or command["actuator"].split("-")[-1] not in ("alarm", "evac_light")):
                parser.error("Expected a warning-only Controller baseline.")
            schedule[command["tick"]].append(command["actuator"])

    with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
        sim = SensorController(DataCenter(), audit_log_path=Path(directory) / "audit.jsonl",
                               logTarget=logging.Logger("vendor", level=logging.ERROR))
        sim.start_episode(args.scenario, args.seed, duration_ticks=args.ticks)
        first = {}
        counts = Counter()
        actions_by_rack = defaultdict(dict)
        class LocalTransport:
            def get(self, path):
                return {"run/status": sim.episode_status, "sensors/readings": sim.get_readings,
                        "actuators": sim.list_actuators}[path]()

            def send(self, episode, rack, device, current, *, value):
                status = sim.episode_status()
                if status["episode_id"] != episode or status["status"] != "running" or not current():
                    return "withdrawn"
                result = sim.command_actuator(f"rack{rack}-{device}", value)["status"]
                label = f"{device}={value}:{result}"
                counts[label] += 1
                first.setdefault(label, {"rack": rack, "tick": tick})
                actions_by_rack[rack].setdefault(label, tick)
                return result

        def clock():
            return 100.0 + tick

        tick = 0
        for module in ("interlock", "risk_estimator", "occupancy_risk", "template_integration", "run_b_proxy"):
            stack.enter_context(patch(f"{module}.monotonic", new=clock))
        stack.enter_context(patch.object(template_integration, "_assessment", BAssessment(clock=clock)))
        plant = LocalTransport()
        sampler = BackgroundSampler(plant, 0.5)
        sampler.warnings = WarningDispatcher(plant, clock=clock)
        for tick in range(args.ticks):
            if not args.baseline:
                if not sampler.poll():
                    raise RuntimeError(f"Sampler failed at tick {tick}")
                while sampler.warnings.pending:
                    sampler.warnings.dispatch_one()
            for name in schedule[tick]:
                # Identical observed Agent warning inputs in both arms.
                if args.baseline or sampler.decide(name, 1, plant)[0]:
                    sim.command_actuator(name, 1)
            sim.tick(push=False)
        result = sim.episode_result()
        metrics = ("safety_score", "asset_score", "combined_score", "fatalities", "near_miss_dose")
        print(json.dumps({"scenario": args.scenario, "seed": args.seed, "ticks": args.ticks,
                          "time_scale": os.environ["SIMULATION_TIME_SCALE"],
                          "realism_profile": sim.capabilities()["realism_profile"],
                          "controller_guardrails_enabled": sim.capabilities()["guardrails_enabled"],
                          "baseline": args.baseline, "recorded_warning_count": sum(map(len, schedule.values())),
                          **{key: result["score"][key] for key in metrics}, "first_automatic": first,
                          "automatic_counts": counts, "first_by_rack": actions_by_rack,
                          "fatality_ticks": {r["rack_id"]: r["fatality_tick"] for r in
                                             result["score"]["racks"] if r["fatality"]},
                          "fire_events": [e for e in result["world_events"] if e["event"] in
                                          ("suppressed_by_water", "fire_flaming", "fire_smouldering")
                                          ]}, indent=2))


if __name__ == "__main__":
    main()
