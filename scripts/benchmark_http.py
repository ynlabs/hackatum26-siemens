"""Run a bounded HTTP load matrix against disposable local Siemens + AEGIS processes."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from hashlib import sha256
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
import sys
from threading import Barrier, Event
from time import perf_counter, sleep

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.load_stack import stack
from scripts.summarize_request_latency import nearest_rank

BUSY = "PROXY_BUSY_RETRY_WITH_NEW_PROPOSAL"
PROFILES = ("read", "mixed", "control", "quota", "outage", "paced")


@dataclass(frozen=True)
class Sample:
    verb: str
    code: int
    outcome: str
    ms: float


def proposal(profile, index):
    """Fixed mixes. Repeated alarms deliberately exercise duplicate suppression."""
    if profile == "control":
        return "POST", f"/actuator/rack{1 + index % 10}-alarm/command"
    stride = 4 if profile == "paced" else 5
    if profile in ("mixed", "outage", "paced") and index % stride == stride - 1:
        return "POST", f"/actuator/rack{1 + (index // stride) % 10}-alarm/command"
    if profile == "outage":
        return "GET", "/actuators"
    read_index = index - index // stride if profile in ("mixed", "paced") else index
    return "GET", f"/sensors/readings?rack_id={1 + read_index % 10}"


def classify(verb, code, body):
    # HTTP 200 means a decision was returned. It may still be a busy rejection.
    if code != 200:
        return f"http_{code}"
    if not isinstance(body, dict):
        return "invalid_body"
    if verb == "GET":
        return "read" if any(isinstance(body.get(k), dict) and body[k]
                             for k in ("readings", "details")) else "invalid_body"
    if body.get("audit_warning") or body.get("recovery_warning"):
        return "persistence_warning"
    status = body.get("status")
    if status == "blocked" and body.get("reason"):
        return "busy" if body["reason"] == BUSY else "blocked/" + str(body["reason"])
    if status in ("applied", "already_commanded", "delivery_unknown"):
        return status
    return "invalid_body"


def client(key):
    session = requests.Session()
    session.trust_env = False
    session.headers["Authorization"] = f"Bearer {key}"
    return session


def send(session, base, plan):
    verb, path = plan
    start = perf_counter()
    code = 0
    try:
        response = session.request(verb, base + path, json={"value": 1} if verb == "POST" else None,
                                   timeout=5, allow_redirects=False)
        code = response.status_code
        outcome = classify(verb, code, response.json() if code == 200 else None)
    except requests.Timeout:
        outcome = "timeout"
    except (requests.RequestException, ValueError):
        outcome = "invalid_body" if code else "transport_error"
    return Sample(verb, code, outcome, (perf_counter() - start) * 1000)


def wait_ready(session, base, ready):
    start = perf_counter()
    while perf_counter() - start < 8:
        response = session.get(base + "/proxy/health", timeout=2, allow_redirects=False)
        if response.status_code == (200 if ready else 503) and response.json().get("ready") is ready:
            return round((perf_counter() - start) * 1000, 2)
        sleep(.015)
    raise RuntimeError(f"Readiness did not transition to {ready}")


def exercise(base, key, profile, workers, size):
    # All clients start together. No retry, redirect, remote URL or production key.
    start = []
    barrier = Barrier(workers + 1, action=lambda: start.append(perf_counter()), timeout=10)
    done = Event()
    health = []

    def drive(worker):
        with client(key) as session:
            barrier.wait()
            rows = []
            for index in range(worker, size, workers):
                if profile == "paced":
                    sleep(max(0., start[0] + index * .5 - perf_counter()))
                rows.append(send(session, base, proposal(profile, index)))
            return rows, perf_counter()

    def monitor():
        with client(key) as session:
            barrier.wait()
            while not done.is_set():
                try:
                    health.append(session.get(base + "/proxy/health", timeout=2,
                                              allow_redirects=False).status_code)
                except requests.RequestException:
                    health.append(0)
                done.wait(.1)

    with ThreadPoolExecutor(max_workers=workers + 1) as pool:
        probe = pool.submit(monitor)
        try:
            groups = list(pool.map(drive, range(workers)))
        finally:
            done.set()
        probe.result()
    elapsed = max(end for _, end in groups) - start[0]
    return [s for rows, _ in groups for s in rows], elapsed, Counter(health)


def percentiles(rows):
    times = sorted(row.ms for row in rows)
    if not times:
        return {}
    return {f"p{p}": round(nearest_rank(times, p), 3) for p in (50, 95, 99)}


def summarize(rows, elapsed):
    counts = Counter(s.outcome for s in rows)
    http = Counter(s.code for s in rows)
    errors = sum(s.code not in (200, 429) or s.outcome in (
        "delivery_unknown", "invalid_body", "persistence_warning") for s in rows)
    accepted = [s for s in rows if s.outcome in ("read", "already_commanded", "applied")]
    return dict(n=len(rows), seconds=round(elapsed, 6), rps=round(len(rows) / elapsed, 2),
                accepted_rps=round(len(accepted) / elapsed, 2), errors=errors,
                http=dict(sorted(http.items())), outcomes=dict(sorted(counts.items())),
                ms=percentiles(rows), accepted_ms=percentiles(accepted))


def checks(profile, result):
    """Keep availability, intentional rejections and actual writes separate."""
    outcomes = result["outcomes"]
    checks = {"no_request_errors": result["errors"] == 0,
              "expected_readiness": set(result["health"]) == ({503} if profile == "outage" else {200}),
              "writes_match_applied": result["controller_posts"] == outcomes.get("applied", 0)}
    if profile == "quota":
        limit = result["proxy_limit"]
        checks["default_limit"] = outcomes == {"read": limit, "http_429": result["n"] - limit}
        checks["independent_write"] = result["post_quota_probe"] == "applied"
    else:
        checks["no_throttling"] = "http_429" not in outcomes
    if profile == "outage":
        checks["safe_degradation"] = (result["controller_posts"] == 0
                                      and outcomes.get("read") == result["n"] * 4 // 5
                                      and all(k in ("read", "busy") or k.startswith("blocked/OBSERVATION_UNAVAILABLE")
                                              for k in outcomes))
        checks["recovered_write"] = result["post_recovery_probe"] == "applied"
    return checks


def trial(profile, workers, size):
    with stack(raised=profile in ("read", "mixed", "control", "outage")) as (base, key, plant, proxy):
        with client(key) as session:
            wait_ready(session, base, True)
            # Do not consume the default read budget or alter any actuator in warmup.
            for _ in range(10):
                if session.get(base + "/proxy/live", timeout=2, allow_redirects=False).status_code != 200:
                    raise RuntimeError("Warmup failed")
            extras = {}
            if profile == "outage":
                plant("fail")
                extras["detection_ms"] = wait_ready(session, base, False)
            before, cpu = plant(), proxy()["cpu"]
            rows, seconds, health = exercise(base, key, profile, workers, size)
            after, daemon = plant(), proxy()
            writes = after["writes"] - before["writes"]
            if profile == "outage":
                plant("restore")
                extras["recovery_ms"] = wait_ready(session, base, True)
            if profile in ("outage", "quota"):
                name = "post_recovery_probe" if profile == "outage" else "post_quota_probe"
                extras[name] = send(session, base, ("POST", "/actuator/rack5-alarm/command")).outcome
            result = summarize(rows, seconds)
            result.update(extras, health=dict(health), controller_posts=writes,
                          proxy_limit=daemon["limit"], controller_limit=after["limit"],
                          proxy_peak_mib=daemon["peak_mib"],
                          proxy_cpu_seconds=round(daemon["cpu"] - cpu, 4))
            result["checks"] = checks(profile, result)
            return rows, seconds, result


def group(profile, workers, size, repeats, min_interval=0.):
    rows, runs, elapsed = [], [], 0.
    for index in range(repeats):
        started = perf_counter()
        batch, seconds, run = trial(profile, workers, size)
        rows.extend(batch)
        runs.append(run)
        elapsed += seconds
        print(f"{profile:8} c={workers:2} run={index + 1} {run['rps']:6.1f}/s "
              f"p95={run['ms']['p95']:6.1f} ms  {run['outcomes']}", file=sys.stderr, flush=True)
        # Both HTTP hops use short-lived sockets. Leave room for ephemeral port
        # reuse between trials without slowing down requests inside a burst.
        if min_interval:
            sleep(max(0., min_interval - (perf_counter() - started)))
    total = summarize(rows, elapsed)
    total["controller_posts"] = sum(r["controller_posts"] for r in runs)
    total["by_method"] = {verb: summarize([s for s in rows if s.verb == verb], elapsed)
                          for verb in sorted({s.verb for s in rows})}
    total["applied_ms"] = percentiles(s for s in rows if s.outcome == "applied")
    total["busy_ms"] = percentiles(s for s in rows if s.outcome == "busy")
    total["throttled_ms"] = percentiles(s for s in rows if s.code == 429)
    return dict(profile=profile, workers=workers, total=total, runs=runs)


def matrix(quick, selected):
    for profile in PROFILES:
        if selected and profile not in selected:
            continue
        if profile == "paced":
            yield profile, 1, 8 if quick else 120, 1
        elif profile in ("quota", "outage"):
            yield profile, 8, 240 if profile == "quota" else (50 if quick else 400), 1 if quick else 3
        else:
            for n in ((1, 8) if quick else (1, 4, 8, 16, 32)):
                yield profile, n, 60 if quick else 360, 1 if quick else 3


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quick", action="store_true", help="Smoke run only")
    parser.add_argument("--profile", choices=PROFILES, action="append")
    args = parser.parse_args()
    interval = 0 if args.quick else 4.5
    sources = ["proxy_app.py", "proxy_settings.py", "scripts/benchmark_http.py", "scripts/load_stack.py"]
    data = dict(schema=1, quick=args.quick, os=platform.system(), machine=platform.machine(),
                versions={pkg: version(pkg) for pkg in ("requests", "Flask", "werkzeug")},
                sha256={path: sha256((ROOT / path).read_bytes()).hexdigest() for path in sources},
                logical_cpus=os.cpu_count(), python=platform.python_version(), seed=42, scenario="normal",
                tick_hz=1, events=False, timeout_s=5, warmup_live=10, percentile="nearest rank",
                min_trial_interval_s=interval,
                groups=[group(*case, min_interval=interval) for case in matrix(args.quick, args.profile)])
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return int(any(not all(r["checks"].values()) for g in data["groups"] for r in g["runs"]))


if __name__ == "__main__":
    raise SystemExit(main())
