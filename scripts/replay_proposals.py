"""Compare identical, fixed Agent proposals in the Siemens offline simulator."""
import argparse
from datetime import datetime
import json
from math import floor
from pathlib import Path
from statistics import mean
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from c_safety_decision import Command
from scripts.compare_offline import VENDOR, measured
from scripts.run_dynamic_suite import CASES
from scripts.score_integrated_fire import run_case

FIXTURE = ROOT / "tests/data/agent_proposals.json"
ARMS = ("idle", "direct", "review", "review_auto")


def extract(folder):
    """Project one archived 1 Hz suite into minimal, ordered replay inputs."""
    plan = json.loads((folder / "plan.json").read_text())
    if (plan["tick_hz"] != 1 or len(plan["seeds"]) != 1 or plan["scenarios"] != list(CASES)):
        raise ValueError("Expected one seed, all scenarios and a 1 Hz clock")
    seed, ticks = plan["seeds"][0], plan["duration_ticks"]
    traces = {}
    for i, scenario in enumerate(CASES, 1):
        episode = folder / f"{i:02}-{scenario}-seed{seed}"
        meta = json.loads((episode / "run_metadata.json").read_text())
        if (meta["status"] != "finished" or meta["scenario"] != scenario or meta["seed"] != seed
                or meta["duration_ticks"] != ticks or meta["proxy_audit_incomplete_request_count"]
                or meta["proxy_audit_status"] != "exported"):
            raise ValueError(f"Incomplete or mismatched episode {scenario}")
        start = datetime.fromisoformat(meta["episode_started_at"])
        requests, contexts = {}, {}
        with (episode / "proxy_audit.jsonl").open(encoding="utf-8") as audit:
            for event in map(json.loads, audit):
                if event["source"] != "agent":
                    continue
                request = event["request_id"]
                if event["event"] == "request_context":
                    if request in contexts or event["episode_id"] != meta["episode_id"]:
                        raise ValueError("Repeated or mismatched episode context")
                    contexts[request] = True
                if event["event"] == "request_received":
                    second = floor((datetime.fromisoformat(event["logged_at"]) - start).total_seconds())
                    if request in requests or not 0 <= second < ticks:
                        raise ValueError("Duplicate or out-of-window proposal")
                    cmd = Command.parse(**event["command"])
                    requests[request] = [second, cmd.name, cmd.value]
        if not requests or contexts.keys() != requests.keys():
            raise ValueError(f"Unmatched proposal in {scenario}")
        traces[scenario] = sorted(requests.values(), key=lambda row: row[0])
    return dict(seed=seed, ticks=ticks, proposals=traces)


def compare(data, scenarios, vendor):
    rows = []
    for scenario in scenarios:
        proposals = data["proposals"][scenario]
        if not proposals:
            raise ValueError(f"No recorded proposals for {scenario}")
        row = dict(scenario=scenario, proposals=len(proposals))
        for arm in ARMS:
            baseline = arm in ("idle", "direct")
            replay = None if arm == "idle" else proposals
            result = run_case(vendor, scenario=scenario, seed=data["seed"], ticks=data["ticks"],
                              baseline=baseline, replay=replay, automatic=arm == "review_auto")
            expected = dict(scenario=scenario, seed=data["seed"], duration_ticks=data["ticks"],
                            controller_guardrails_enabled=False, time_scale=5., simulation_tick_hz=1.,
                            realism_profile="realistic", mode="fixed_proposals" if replay else
                            "offline_unified_proxy_no_agent")
            # Direct replay has writes, so only the idle arm uses the zero-write check.
            outcomes = result["proposal_outcomes"]
            if (sum(outcomes.values()) != (0 if replay is None else len(proposals))
                    or (arm == "direct" and result["controller_write_count"] != len(proposals))):
                raise ValueError("Incomplete replay")
            row[arm] = measured(result, baseline, expected)
            row[arm]["proposal_outcomes"] = outcomes
        rows.append(row)
        print(f"{scenario}: {len(proposals)} proposals", file=sys.stderr, flush=True)
    scores = {arm: {k: round(mean(row[arm][k] for row in rows), 3)
                    for k in ("safety_score", "asset_score", "combined_score")} for arm in ARMS}
    return dict(scope="Fixed proposal replay. No live Agent, HTTP or real-time scheduling.",
                seed=data["seed"], ticks=data["ticks"], profile="realistic", time_scale=5,
                tick_hz=1, controller_guardrails=False, total_proposals=sum(r["proposals"] for r in rows),
                mean_scores=scores, rows=rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--extract", type=Path, help="Print minimal inputs from one saved suite and exit")
    parser.add_argument("--scenario", choices=list(CASES))
    parser.add_argument("--vendor-code", type=Path, default=VENDOR)
    args = parser.parse_args()
    if args.extract:
        output = extract(args.extract)
    else:
        output = compare(json.loads(FIXTURE.read_text()), [args.scenario] if args.scenario else CASES,
                         args.vendor_code)
    print(json.dumps(output, indent=2, allow_nan=False))
