"""Print paired HTTP metrics from two saved matrices. Never starts a server."""
import argparse
from collections import Counter
import json
from pathlib import Path

RESULTS = Path(__file__).resolve().parents[1] / "docs" / "results"


def paired(before, after):
    """Fail closed on unmatched workloads, drivers or environment metadata."""
    for key in ("schema", "quick", "os", "machine", "logical_cpus", "python", "versions",
                "seed", "scenario", "tick_hz", "events", "timeout_s", "warmup_live",
                "percentile", "min_trial_interval_s"):
        if before[key] != after[key]:
            raise ValueError(f"Different {key}")
    for script in ("scripts/benchmark_http.py", "scripts/load_stack.py"):
        if before["sha256"][script] != after["sha256"][script]:
            raise ValueError(f"Different load driver: {script}")

    def index(report):
        cases = {(g["profile"], g["workers"]): g for g in report["groups"]}
        if not cases or len(cases) != len(report["groups"]):
            raise ValueError("Missing or repeated load group")
        return cases

    def shape(group):
        total = group["total"]
        counts = {verb: data["n"] for verb, data in total["by_method"].items()}
        runs = [(r["n"], r["proxy_limit"], r["controller_limit"]) for r in group["runs"]]
        if sum(counts.values()) != total["n"] or sum(r[0] for r in runs) != total["n"]:
            raise ValueError("Inconsistent request counts")
        return counts, runs

    a, b = index(before), index(after)
    if a.keys() != b.keys():
        raise ValueError("Different profile or concurrency levels")
    for key in a:
        if shape(a[key]) != shape(b[key]):
            raise ValueError(f"Different request mix, trial sizes or limits: {key}")
    return [(profile, workers, a[profile, workers]["total"], b[profile, workers]["total"])
            for profile, workers in a]


def rollup(report):
    runs = [r for g in report["groups"] for r in g["runs"]]
    outcomes = sum((Counter(r["outcomes"]) for r in runs), Counter())
    return dict(requests=sum(r["n"] for r in runs), trials=len(runs),
                passed=sum(all(r["checks"].values()) for r in runs),
                errors=sum(r["errors"] for r in runs), busy=outcomes["busy"],
                already_commanded=outcomes["already_commanded"],
                actual_posts=sum(r["controller_posts"] for r in runs),
                limited=outcomes["http_429"], peak_mib=max(r["proxy_peak_mib"] for r in runs))


def busy_rate(row):
    post = row["by_method"].get("POST")
    if not post:
        return "-"
    return f"{100 * post['outcomes'].get('busy', 0) / post['n']:.1f}%"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", nargs="?", type=Path, default=RESULTS / "HTTP_LOAD.json")
    parser.add_argument("after", nargs="?", type=Path, default=RESULTS / "HTTP_LOAD_P03.json")
    args = parser.parse_args()
    reports = [json.loads(p.read_text(encoding="utf-8")) for p in (args.before, args.after)]
    pairs = paired(*reports)
    for label, report in zip(("Before", "After"), reports):
        print(label, json.dumps(rollup(report)))
    print("Before -> after. BUSY rate uses only POST. RPS includes refusals. Times in ms.")
    print("Profile   C    BUSY              RPS                 P95                P99             Actual POST")
    for profile, workers, old, new in pairs:
        print(f"{profile:8} {workers:2}   {busy_rate(old):>5} -> {busy_rate(new):>5}   "
              f"{old['rps']:6.1f} -> {new['rps']:6.1f}  "
              f"{old['ms']['p95']:6.1f} -> {new['ms']['p95']:6.1f}  "
              f"{old['ms']['p99']:6.1f} -> {new['ms']['p99']:6.1f}   "
              f"{old['controller_posts']:3} -> {new['controller_posts']:3}")


if __name__ == "__main__":
    main()
