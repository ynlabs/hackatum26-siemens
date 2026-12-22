"""Paired, no-Agent simulation: unchanged world versus AEGIS automatic response.

Uses the official local simulator via score_integrated_fire, with no HTTP, LLM,
or worker threads. Emits JSON to stdout only after every pair passes validation.
"""
import argparse
from concurrent.futures import ProcessPoolExecutor
import json
from math import isfinite
from pathlib import Path
from statistics import mean
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.run_dynamic_suite import CASES, METRICS
from scripts.score_integrated_fire import run_case

VENDOR = ROOT.parent / "HackaTUM11-Datacenter-VM-Package/datacenter/code"


def measured(result, baseline, expected):
    for key, value in {**expected, "baseline": baseline, "status": "finished"}.items():
        if result[key] != value:
            raise ValueError(f"{key} mismatch: {result[key]!r} vs {value!r}")
    if result["sampling_failures"]:
        raise ValueError(f"Sampling failed for {expected}: {result['sampling_failures'][:1]}")
    if baseline and expected.get("mode") != "fixed_proposals" and result["controller_write_count"]:
        raise ValueError("Unexpected baseline command")
    for key in METRICS:
        value = result[key]
        if type(value) not in (int, float) or not isfinite(value):
            raise ValueError(f"Invalid {key} for {expected}")
    return {key: result[key] for key in (*METRICS, "controller_write_count", "fatality_ticks")}


def pair(job):
    vendor, scenario, seed, ticks = job
    settings = dict(scenario=scenario, seed=seed, duration_ticks=ticks, time_scale=5.0,
                    realism_profile="realistic", controller_guardrails_enabled=False,
                    simulation_tick_hz=1.0, mode="offline_unified_proxy_no_agent")
    row = dict(scenario=scenario, seed=seed)
    for name, baseline in (("idle", True), ("automatic", False)):
        result = run_case(vendor, scenario=scenario, seed=seed, ticks=ticks, baseline=baseline,
                          time_scale=settings["time_scale"], profile=settings["realism_profile"],
                          guardrails=settings["controller_guardrails_enabled"])
        row[name] = measured(result, baseline, settings)
    return row


def summarize(rows):
    if not rows or len({(r["scenario"], r["seed"]) for r in rows}) != len(rows):
        raise ValueError("Expected distinct scenario and seed pairs")
    summary = {"pairs": len(rows)}
    for arm in ("idle", "automatic"):
        outcomes = [r[arm] for r in rows]
        summary[arm] = {
            "episodes_with_fatalities": sum(o["fatalities"] > 0 for o in outcomes),
            "total_fatalities": sum(o["fatalities"] for o in outcomes),
            "mean_scores": {k: round(mean(o[k] for o in outcomes), 3)
                            for k in ("safety_score", "asset_score", "combined_score")},
        }
    for key in ("safety_score", "asset_score", "combined_score"):
        differences = [r["automatic"][key] - r["idle"][key] for r in rows]
        summary[key] = {"higher": sum(d > 0 for d in differences), "equal": differences.count(0),
                        "lower": sum(d < 0 for d in differences), "mean_delta": round(mean(differences), 3)}
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vendor-code", type=Path, default=VENDOR)
    parser.add_argument("--scenario", nargs="+", choices=list(CASES), default=list(CASES))
    parser.add_argument("--seeds", nargs="+", type=int, default=[1, 2, 3])
    parser.add_argument("--ticks", type=int, default=400)
    parser.add_argument("--workers", type=int, default=1, help="Independent simulator processes (1-4)")
    args = parser.parse_args()
    if not (args.vendor_code / "controller/Controller.py").is_file():
        parser.error("Provide the local challenge simulator using --vendor-code")
    if len(set(args.scenario)) != len(args.scenario) or len(set(args.seeds)) != len(args.seeds):
        parser.error("Duplicate scenario or seed")
    if args.ticks <= 0 or not 1 <= args.workers <= 4:
        parser.error("Use positive ticks and 1-4 workers")
    jobs = [(args.vendor_code, s, seed, args.ticks) for s in args.scenario for seed in args.seeds]
    rows = []
    # run_case patches module clocks. Threads would share patched state.
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        for i, row in enumerate(pool.map(pair, jobs), 1):
            print(f"{i}/{len(jobs)} {row['scenario']} seed {row['seed']}", file=sys.stderr, flush=True)
            rows.append(row)
    report = {"scope": "Offline simulator, no Agent in either arm. No HTTP, LLM or worker timing.",
              "conditions": {"ticks": args.ticks, "time_scale": 5.0, "profile": "realistic",
                             "guardrails": False, "simulation_tick_hz": 1.0,
                             "scenarios": args.scenario, "seeds": args.seeds},
              "summary": summarize(rows), "pairs": rows}
    print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
