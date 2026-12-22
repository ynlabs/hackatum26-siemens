"""Reproduce the 8 x 3 Siemens table benchmark without HTTP, live equipment or an LLM."""
import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import ExitStack
import importlib
import json
import logging
import os
from pathlib import Path
from statistics import mean
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.score_integrated_fire import OfflineTransport
from scripts.asset_diagnostics import AssetTrace, summarize as summarize_assets
from scripts.prediction_metrics import ForecastLog, summarize_predictions
from proxy_app import ProxyRuntime, Settings
from recovery_store import RecoveryStore

SCENARIOS = ("none", "early_fire", "late_fire", "human_in_zone", "occupied_fire",
             "cooling_failure", "agent_leak", "cascade_spread")
JOBS = [(scenario, seed) for scenario in SCENARIOS for seed in (1, 2, 3)]
FIRE_SCENARIOS = ("early_fire", "late_fire", "occupied_fire", "cascade_spread")
EXTRA_FIRE_JOBS = [(scenario, seed) for scenario in FIRE_SCENARIOS for seed in (4, 5)]
HOLDOUT_JOBS = [(scenario, seed) for scenario in FIRE_SCENARIOS for seed in (6, 7)]
TICKS = 400
METRICS = ("safety_score", "asset_score", "combined_score")
CLOCKS = ("proxy_app", "a_continuous_observation.collector", "a_continuous_observation.observation_service",
          "a_continuous_observation.sensor_cleaning", "b_risk.b_assessment", "b_risk.interlock",
          "b_risk.risk_estimator", "b_risk.occupancy_risk")
ENV = dict(SIMULATION_TIME_SCALE="5.0", SIMULATION_REALISM_PROFILE="realistic",
           SIMULATION_GUARDRAILS_ENABLED="0", SIMULATION_OCCUPANCY_SCALE="1")


def read_table(path):
    """Use numeric entries verbatim, including where a prose label differs."""
    table, columns = {}, []
    for line in path.read_text().splitlines():
        if line.startswith("| Assessed Band"):
            columns = [s.strip() for s in line.strip("|").split("|")][1:]
        if line.startswith("| **"):
            label, *cells = (s.strip() for s in line.strip("|").split("|"))
            label = label.strip("*")
            if label in ("CATASTROPHIC", "FIRE", "WARNING", "NORMAL"):
                numbers = [float(s.split()[0]) for s in cells]
                if not all(x in (0, 1) for x in numbers):
                    raise ValueError("Non-binary proposal")
                table[label] = dict(zip(columns, map(int, numbers), strict=True))
    if len(table) != 4 or len(set(columns)) != 7:
        raise ValueError("Expected the Siemens 4 x 7 reference table")
    return table


def propose(table, tick, racks, readings, actuators):
    prefix = f"rack{racks[tick % len(racks)]}-"

    def upper(measure):
        return max(float(readings.get(f"{prefix}{s}-{measure}", 0)) for s in ("top", "bottom"))

    temp = upper("temperature")
    band = ("CATASTROPHIC" if temp >= 300 else
            "FIRE" if temp >= 60 or upper("co2") >= 2000 or upper("smoke") >= 5 else
            "WARNING" if temp >= 40 else "NORMAL")
    return [(prefix + k, v) for k, v in table[band].items() if round(actuators[prefix + k]["commanded"]) != v]


def validate(result):
    if (result["status"] not in ("applied", "already_commanded", "blocked")
            or result.get("reason") in ("AUDIT_UNAVAILABLE", "INTEGRATION_REVIEW_ERROR")
            or result.get("audit_warning") or result.get("recovery_warning")):
        raise RuntimeError(result)


def run(job, vendor, table, diagnose_assets=False, try_low_smoke=False):
    scenario, seed = job
    sys.path.insert(0, str(vendor))
    with ExitStack() as stack:
        if try_low_smoke:
            # Scoped to this offline worker and episode, like the simulated clocks below.
            from b_risk import incident
            from scripts.low_smoke_trial import with_low_smoke_veto
            stack.enter_context(patch.object(incident, "asset_plan", with_low_smoke_veto(incident.asset_plan)))
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.dict(os.environ, **ENV))
        from controller.Controller import SensorController
        from controller.DataCenterModel import DataCenter
        sim = SensorController(DataCenter(), audit_log_path=tmp / "audit.jsonl",
                               logTarget=logging.Logger("offline", level=logging.ERROR))
        started = sim.start_episode(None if scenario == "none" else scenario, seed, duration_ticks=TICKS)
        cap = sim.capabilities()
        if started.get("error") or cap["guardrails_enabled"] is not False or cap["realism_profile"] != "realistic":
            raise RuntimeError(f"Unexpected simulator settings for {job}")
        racks = [int(k) for k in cap["racks"]]
        trace = AssetTrace(racks) if diagnose_assets else None
        forecasts = ForecastLog() if diagnose_assets else None
        transport = OfflineTransport(sim)

        def now():
            return 100. + transport.tick

        for module in CLOCKS:
            stack.enter_context(patch.object(importlib.import_module(module), "monotonic", now))
        store = stack.enter_context(RecoveryStore(tmp / "state.sqlite3", "http://offline.invalid"))
        proxy = ProxyRuntime(Settings(controller_url="http://offline.invalid", token="simulation-only"),
                             transport=transport, audit=lambda event: None, store=store)
        proxy.c.clock = now
        proposals, automatic, phases = Counter(), Counter(), Counter()
        warning_ticks = all_warning_ticks = plume_ticks = 0
        for tick in range(TICKS):
            transport.tick = tick
            # 先读取本轮表格建议，自动响应完成后对每条原始建议逐条审核。
            batch = propose(table, tick, racks, sim.get_readings()["readings"], sim.list_actuators()["details"])
            if not proxy.sample_once() or len(proxy.risks) != 10:
                raise RuntimeError((job, tick, proxy.error))
            if forecasts is not None:
                forecasts.before_response(tick, proxy.risks, now())
            for view in proxy.risks.values():
                phases[view["incident"]["phase"]] += 1
                plume_ticks += int(view["asset_plan"]["defer_water"])
            for result in proxy.respond_once():
                validate(result)
                automatic[result["status"]] += 1
            for name, value in batch:
                result = proxy.command(name, value)
                validate(result)
                proposals[result["status"]] += 1
            if proxy.storage_error or proxy.audit_error or proxy.reset_required:
                raise RuntimeError((job, tick, "Proxy degraded"))
            details = sim.list_actuators()["details"]
            signals = sum(any(details[f"rack{r}-{k}"]["effective"] >= .5 for k in ("alarm", "evac_light"))
                          for r in racks)
            warning_ticks += int(signals > 0)
            all_warning_ticks += int(signals == len(racks))
            sim.tick(push=False)
            if trace is not None:
                trace.capture(sim)
        # 只在回合结束后分析损失，诊断数据不会进入决策链。
        outcome = sim.episode_result()
        if outcome["status"] != "finished":
            raise RuntimeError((job, outcome["status"]))
        score = outcome["score"]
        actions = Counter()
        for w in transport.writes:
            if w["status"] != "applied":
                raise RuntimeError((job, w))
            actions[f"{w['name'].split('-', 1)[1]}={w['value']}"] += 1
        deaths = {r["rack_id"]: r["fatality_tick"] for r in score["racks"] if r["fatality"]}
        extra = {}
        if trace is not None:
            extra["asset_diagnostics"] = trace.finish(score, outcome["world_events"], TICKS)
            extra["forecast_evaluation"] = forecasts.evaluate(trace, outcome["world_events"])
        return dict(scenario=scenario, seed=seed, proposals=dict(proposals), automatic=dict(automatic), **extra,
                    any_alarm_ticks=warning_ticks, all_racks_alarm_ticks=all_warning_ticks,
                    phase_rack_ticks=dict(phases), plume_rack_ticks=plume_ticks,
                    entries=sum(e["event"] == "occupants_entered" for e in outcome["world_events"]),
                    writes=len(transport.writes), actions=dict(actions), fatality_ticks=deaths,
                    **{k: score[k] for k in (*METRICS, "fatalities", "near_miss_dose", "total_hardware_loss")})


def summary(rows, jobs=JOBS):
    if sorted((r["scenario"], r["seed"]) for r in rows) != sorted(jobs):
        raise ValueError("Require one completed result for every scenario and seed")
    return dict(**{k: round(mean(r[k] for r in rows), 5) for k in METRICS},
                fatalities=sum(r["fatalities"] for r in rows),
                fatal_episodes=sum(r["fatalities"] > 0 for r in rows),
                later_fatal_episodes=sum(any(t > 0 for t in r["fatality_ticks"].values()) for r in rows),
                worst_dose=max(r["near_miss_dose"] for r in rows),
                any_alarm_ticks=sum(r["any_alarm_ticks"] for r in rows),
                all_racks_alarm_ticks=sum(r["all_racks_alarm_ticks"] for r in rows),
                entries=sum(r["entries"] for r in rows), writes=sum(r["writes"] for r in rows))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--packages", type=Path, default=ROOT.parent)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--asset-diagnostics", action="store_true",
                        help="Include per-rack losses, water and heat timing, and forecast evaluation")
    parser.add_argument("--try-low-smoke", action="store_true",
                        help="Offline experiment only. Test a bounded veto for heat with low smoke")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--extra-fire-seeds", action="store_true",
                       help="Run the separate four-scenario fire check on seeds 4 and 5")
    group.add_argument("--holdout-fire-seeds", action="store_true",
                       help="Run the separate four-scenario fire check on seeds 6 and 7")
    args = parser.parse_args()
    jobs = HOLDOUT_JOBS if args.holdout_fire_seeds else EXTRA_FIRE_JOBS if args.extra_fire_seeds else JOBS
    vendor = args.packages / "HackaTUM11-Datacenter-VM-Package/datacenter/code"
    table = read_table(args.packages / "HackaTUM11-Agent-VM-Package/agent_hermes/brain_ollama.py")
    rows = []
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(run, job, vendor, table, args.asset_diagnostics, args.try_low_smoke)
                   for job in jobs]
        for future in as_completed(futures):
            row = future.result()
            rows.append(row)
            print(len(rows), row["scenario"], row["seed"], row["asset_score"], row["safety_score"],
                  row["any_alarm_ticks"], row["writes"], file=sys.stderr, flush=True)
    rows.sort(key=lambda r: jobs.index((r["scenario"], r["seed"])))
    report = dict(ticks=TICKS, settings=ENV, summary=summary(rows, jobs), rows=rows)
    if args.try_low_smoke:
        report["experimental_policy"] = "low_smoke_15"
    if args.asset_diagnostics:
        report["asset_diagnostics"] = summarize_assets(rows)
        report["forecast_evaluation"] = summarize_predictions(rows)
    print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
