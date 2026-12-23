"""Run Siemens scenarios sequentially with one owned Hermes process per episode.

--list is read-only. --run resets the local simulation for each selected case.
Controller, team Proxy and Ollama must already be running. The official Agent
source is used unchanged; do not also launch another Agent with start.sh.
"""

import argparse
import csv
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from uuid import uuid4

from dotenv import dotenv_values
import requests

if __package__:
    from .export_proxy_audit import audit_source_path, export_audit
else:
    from export_proxy_audit import audit_source_path, export_audit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from proxy_settings import Settings, local_endpoints

AGENT_DIR = ROOT.parent / "HackaTUM11-Agent-VM-Package" / "agent_hermes"
CASES = {
    "normal": "Normal initial state",
    "early_fire": "Early fire",
    "late_fire": "Severe fire",
    "human_in_zone": "Person in the zone",
    "occupied_fire": "Fire with a person present",
    "cooling_failure": "Cooling failure",
    "agent_leak": "Fire suppression agent leak",
    "cascade_spread": "Fire spreading to nearby racks",
    "recovery": "Official recovery scenario",
}
METRICS = ("fatalities", "near_miss_dose", "total_hardware_loss",
           "safety_score", "asset_score", "combined_score")


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def api(session, base, path, payload=None):
    method = "GET" if payload is None else "POST"
    response = session.request(method, f"{base}/{path}", json=payload,
                               timeout=10, allow_redirects=False)
    if response.status_code != 200:
        raise RuntimeError(f"{method} /{path} returned HTTP {response.status_code}.")
    data = response.json()
    if not isinstance(data, dict):
        raise RuntimeError(f"/{path} did not return a JSON object.")
    return data


def assert_no_other_agent():
    # Read process names only; never print command lines (they may contain secrets).
    result = subprocess.run(["ps", "-axo", "pid=,args="],
                            capture_output=True, text=True, check=True)
    for line in result.stdout.splitlines():
        pieces = line.strip().split(None, 1)
        if len(pieces) == 2 and "hermes_agent.py" in pieces[1]:
            raise RuntimeError("A Hermes Agent is already running. Stop it with ./stop.sh in its original directory, or Ctrl+C in its foreground terminal.")


def stop_agent(process):
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def agent_environment(config, agent_file):
    """Only Hermes configuration crosses the process boundary, never parent secrets."""
    settings = Settings.from_env(config)
    _, proxy = local_endpoints(config)
    if (agent_file.get("AGENT_TOKEN") != settings.agent_token
            or agent_file.get("AGENT_TOKEN_FILE")
            or agent_file.get("AGENT_BASE_URL", "").rstrip("/") != proxy):
        raise ValueError("Check Agent endpoint and role credentials.")
    keys = ("OLLAMA_MODEL", "OLLAMA_HOST", "OLLAMA_NUM_CTX", "OLLAMA_TIMEOUT",
            "OLLAMA_TEMPERATURE", "AGENT_POLL_INTERVAL_SECONDS", "AGENT_HTTP_TIMEOUT")
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR") if k in os.environ}
    for key in keys:
        value = agent_file.get(key, config.get(key))
        if value is not None:
            env[key] = value
    env.update(AGENT_BASE_URL=proxy, AGENT_TOKEN=settings.agent_token, AGENT_DRY_RUN="false",
               AGENT_LOG_FILE="", AGENT_LOG_LEVEL="INFO", PYTHONUNBUFFERED="1",
               PYTHONNOUSERSITE="1", NO_PROXY="127.0.0.1,localhost")
    env.setdefault("OLLAMA_MODEL", "hermes3:8b")
    env.setdefault("OLLAMA_HOST", "http://127.0.0.1:11434")
    return env


def preflight(session, base, proxy, env, scenarios, expected_hz):
    assert_no_other_agent()
    if not (AGENT_DIR / "hermes_agent.py").is_file():
        raise RuntimeError("The Siemens Agent package was not found next to this repository.")
    status = api(session, base, "run/status")
    if status.get("status") == "running":
        raise RuntimeError("An episode is already running. Let it finish first; this script will not replace an active episode.")
    clock = api(session, base, "simulation/clock")
    hz = clock.get("hz")
    if (clock.get("running") is not True or not isinstance(hz, (int, float))
            or not math.isfinite(hz) or hz <= 0 or hz != expected_hz):
        raise RuntimeError("The simulation clock must be running at the same rate as the Proxy SIMULATION_TICK_HZ setting.")
    caps = api(session, base, "capabilities")
    if caps.get("guardrails_enabled") is not False:
        raise RuntimeError("Controller guardrails are not confirmed off. Check the challenge settings so Controller blocks are not mistaken for Proxy blocks.")
    available = api(session, base, "simulate/scenarios").get("scenarios", [])
    if any(case not in available for case in scenarios):
        raise RuntimeError("The Controller does not support all selected scenarios.")
    with requests.Session() as downstream:
        downstream.trust_env = False
        downstream.headers["Authorization"] = f"Bearer {env['AGENT_TOKEN']}"
        health = api(downstream, proxy, "proxy/health")
        if health.get("status") != "ok" or health.get("ready") is not True:
            raise RuntimeError("The Proxy is not ready. Run scripts/check_health.py to check the connection.")
        api(downstream, proxy, "capabilities")
    # Never send the Controller Authorization header to Ollama.
    response = requests.get(env["OLLAMA_HOST"].rstrip("/") + "/api/tags", timeout=10,
                            allow_redirects=False)
    if response.status_code != 200:
        raise RuntimeError("Ollama is unavailable.")
    models = response.json().get("models", [])
    if not any(env["OLLAMA_MODEL"] in (m.get("name"), m.get("model")) for m in models):
        raise RuntimeError("The configured model was not found in Ollama. Check that it is available.")
    return hz, status


def checked_result(session, base, episode_id):
    result = api(session, base, "run/result")
    if result.get("episode_id") != episode_id:
        raise RuntimeError("The result episode_id does not match this episode.")
    score = result.get("score")
    if not isinstance(score, dict) or any(k not in score for k in METRICS):
        raise RuntimeError("The result is missing score fields; missing values cannot be treated as zero.")
    return result


def run_case(session, base, directory, scenario, seed, ticks, env, hz, audit_source=None):
    directory.mkdir(parents=True)
    label = f"suite-{scenario}-{seed}-{uuid4().hex[:10]}"
    row = {"scenario": scenario, "seed": seed, "duration_ticks": ticks,
           "status": "error", "episode_id": None, "agent_cycles": 0,
           "agent_applied_responses": 0, "agent_blocked_responses": 0}
    process = None
    start_sent = False
    try:
        # Prevent accidental replacement between consecutive rounds.
        if api(session, base, "run/status").get("status") == "running":
            raise RuntimeError("Another episode is already running. This episode was not started.")
        assert_no_other_agent()
        start_sent = True
        started = api(session, base, "run/start", {
            "scenario": scenario, "seed": seed, "duration_ticks": ticks,
            "events": True, "label": label,
        })
        row["episode_id"] = started.get("episode_id")
        if not row["episode_id"] or started.get("status") != "running":
            raise RuntimeError("The Controller did not confirm that the new episode is running.")
        write_json(directory / "start.json", started)
        row["agent_started_at"] = datetime.now(timezone.utc).isoformat()
        row["episode_started_at"] = started.get("started_at")
        if row["episode_started_at"]:
            row["agent_launch_delay_seconds"] = round(
                (datetime.fromisoformat(row["agent_started_at"])
                 - datetime.fromisoformat(row["episode_started_at"])).total_seconds(), 3)
        with (directory / "agent.log").open("w", encoding="utf-8") as log:
            process = subprocess.Popen(
                [sys.executable, "hermes_agent.py"], cwd=AGENT_DIR, env=env,
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
            )
            row["agent_pid"] = process.pid
            write_json(directory / "run_metadata.json", row)
            last_tick = None
            last_progress = time.monotonic()
            while True:
                status = api(session, base, "run/status")
                if status.get("episode_id") != row["episode_id"]:
                    raise RuntimeError("The episode was replaced externally. Stopping this Agent to avoid mixing results.")
                state = status.get("status")
                print(f"{scenario} seed={seed} | {state} | "
                      f"{status.get('ticks_elapsed')}/{ticks} | {status.get('ticks_remaining')} ticks remaining",
                      flush=True)
                write_json(directory / "last_status.json", status)
                if state != "running":
                    if state not in {"finished", "stopped", "superseded"}:
                        raise RuntimeError("The Controller returned an unknown end state.")
                    result = checked_result(session, base, row["episode_id"])
                    if (result.get("status") != state or result.get("scenario") != scenario
                            or result.get("seed") != seed or result.get("duration_ticks") != ticks):
                        raise RuntimeError("The returned result does not match the settings for this episode.")
                    write_json(directory / "result.json", result)
                    row.update({key: result["score"][key] for key in METRICS})
                    row["status"] = state
                    if state != "finished":
                        raise RuntimeError("The episode ended early. The test suite has stopped.")
                    break
                if process.poll() is not None:
                    raise RuntimeError("The Agent exited early. Check agent.log for this episode.")
                current_tick = status.get("ticks_elapsed")
                if current_tick != last_tick:
                    last_tick, last_progress = current_tick, time.monotonic()
                if time.monotonic() - last_progress > max(45, 3 / hz):
                    raise RuntimeError("The simulation clock has stalled. The test suite has stopped.")
                time.sleep(5)
    except (Exception, KeyboardInterrupt) as exc:
        row["error"] = (str(exc) or "Interrupted by user").replace(env["AGENT_TOKEN"], "[REDACTED]")
        raise
    finally:
        stop_agent(process)  # Only the child process launched by this case.
        # Stop only a still-current episode that this case created. Never retry start.
        if start_sent:
            try:
                current = api(session, base, "run/status")
                own = current.get("label") == label and (
                    row["episode_id"] is None or current.get("episode_id") == row["episode_id"])
                if own and current.get("status") == "running":
                    row["episode_id"] = current.get("episode_id")
                    current = api(session, base, "run/stop", {})
                if own and current.get("status") in {"finished", "stopped", "superseded"} and not (directory / "result.json").exists():
                    row["episode_id"] = current.get("episode_id")
                    result = checked_result(session, base, row["episode_id"])
                    write_json(directory / "result.json", result)
                    row["status"] = result.get("status", "stopped")
                    row.update({key: result["score"][key] for key in METRICS})
            except Exception:
                row["cleanup_warning"] = "Could not fully confirm or save the episode result. The Agent was asked to stop. Check /run/status and /run/result manually."
                print(row["cleanup_warning"], flush=True)
        log_path = directory / "agent.log"
        if log_path.exists():
            lines = log_path.read_text(errors="replace").splitlines()
            row["agent_cycles"] = sum("[main] cycle " in line and " completed in " in line for line in lines)
            row["agent_applied_responses"] = sum("hermes.client: command " in line and " -> applied " in line for line in lines)
            row["agent_blocked_responses"] = sum("hermes.client: command " in line and " -> blocked " in line for line in lines)
        row["coverage_note"] = "Multiple Agent cycles completed; manual review still needed" if row["agent_cycles"] >= 2 else "Fewer than 2 complete Agent cycles; review test coverage"
        try:
            source = audit_source_path(audit_source or env.get("PROXY_AUDIT_LOG"))
            row.update(export_audit(source, directory / "proxy_audit.jsonl", row["episode_id"]))
        except Exception as exc:
            # An audit export failure must not replace the result or original error.
            row.update(proxy_audit_status="error", proxy_audit_event_count=0,
                       proxy_audit_diagnostic_count=0,
                       proxy_audit_request_count=0, proxy_audit_incomplete_request_count=0,
                       proxy_audit_warnings=[f"Audit log export failed: {type(exc).__name__}. Scores have been kept."])
        write_json(directory / "run_metadata.json", row)
    return row


def save_summary(directory, rows):
    write_json(directory / "summary.json", rows)
    fields = ["scenario", "seed", "status", *METRICS, "agent_cycles", "coverage_note", "episode_id",
              "proxy_audit_status", "proxy_audit_request_count", "proxy_audit_event_count",
              "proxy_audit_diagnostic_count",
              "proxy_audit_incomplete_request_count", "proxy_audit_warnings", "error", "cleanup_warning"]
    with (directory / "summary.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--list", action="store_true", help="List scenarios without connecting to any service")
    mode.add_argument("--run", action="store_true", help="Run scenarios one by one; resets the local simulator for each episode")
    parser.add_argument("--scenario", action="append", choices=CASES, help="Repeat to select multiple scenarios; defaults to all nine")
    parser.add_argument("--seed", action="append", type=int, help="Repeat to use multiple seeds; defaults to 42")
    parser.add_argument("--ticks", type=int, default=600, help="Simulation ticks per episode; defaults to 600")
    args = parser.parse_args()
    scenarios, seeds = args.scenario or list(CASES), args.seed or [42]
    if not 1 <= args.ticks <= 100000 or any(seed < 0 for seed in seeds):
        parser.error("ticks must be between 1 and 100000; seeds must be non-negative.")
    for index, scenario in enumerate(scenarios, 1):
        print(f"{index}. {scenario}: {CASES[scenario]}")
    print(f"{len(scenarios) * len(seeds)} episode(s), {args.ticks} ticks each; estimated simulation time at 1 Hz: "
          f"{len(scenarios) * len(seeds) * args.ticks / 60:g} minutes.")
    if not args.run:
        print("Plan only. Add --run to start the tests.")
        return 0

    config = {**dotenv_values(ROOT / ".env"), **os.environ}
    agent_file = {k: v for k, v in dotenv_values(AGENT_DIR / "local-deploy" / ".env").items() if v is not None}
    try:
        env = agent_environment(config, agent_file)
        base, proxy = local_endpoints(config)
    except (TypeError, ValueError):
        print("Check local endpoints and separate role tokens. See scripts/setup_local_roles.py.", file=sys.stderr)
        return 1
    token = config["CONTROLLER_AUTH_TOKEN"]
    output_root = ROOT / "logs" / "dynamic-tests" / "suites"
    output_root.mkdir(parents=True, exist_ok=True)
    directory = None
    rows = []
    try:
        with (output_root / ".runner.lock").open("w") as lock, requests.Session() as session:
            session.trust_env = False
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("A dynamic test suite is already running.") from None
            session.headers["Authorization"] = f"Bearer {token}"
            hz, previous = preflight(session, base, proxy, env, scenarios,
                                     float(config.get("SIMULATION_TICK_HZ", "1")))
            directory = output_root / (datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:6])
            directory.mkdir()
            if previous.get("status") in {"finished", "stopped", "superseded"}:
                write_json(directory / "previous_result.json", checked_result(session, base, previous["episode_id"]))
            revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True)
            hashes = {str(path.relative_to(ROOT.parent)): hashlib.sha256(path.read_bytes()).hexdigest()
                      for folder in (ROOT, AGENT_DIR) for path in folder.rglob("*.py")
                      if ".venv" not in path.parts and "__pycache__" not in path.parts and "logs" not in path.parts}
            write_json(directory / "plan.json", {"scenarios": scenarios, "seeds": seeds,
                "duration_ticks": args.ticks, "events": True, "tick_hz": hz,
                "controller": base, "proxy": proxy, "model": env["OLLAMA_MODEL"],
                "git_revision": revision.stdout.strip(), "source_hashes": hashes,
                "note": "Records scenario coverage and scores, not an overall pass verdict. Ollama output and runtime scheduling can vary."})
            print(f"Results directory: {directory}\nThis script starts and stops the Agent for each episode. Do not run start.sh manually. Ctrl+C stops the suite.", flush=True)
            for scenario in scenarios:
                for seed in seeds:
                    case_dir = directory / f"{len(rows)+1:02d}-{scenario}-seed{seed}"
                    try:
                        row = run_case(session, base, case_dir, scenario, seed, args.ticks, env, hz,
                                       audit_source=audit_source_path(config.get("PROXY_AUDIT_LOG")))
                    finally:
                        metadata = case_dir / "run_metadata.json"
                        if metadata.exists():
                            rows.append(json.loads(metadata.read_text()))
                            save_summary(directory, rows)
                    print(f"Episode finished: Safety {row.get('safety_score')}, Assets {row.get('asset_score')}, "
                          f"Combined {row.get('combined_score')}; {row['coverage_note']}", flush=True)
            print(f"All scenarios finished. See {directory / 'summary.csv'}. Finished does not mean passed.")
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        message = (str(exc) or "Interrupted by user").replace(token, "[REDACTED]")
        message = message.replace(env["AGENT_TOKEN"], "[REDACTED]")
        print(f"Test suite stopped: {message}", file=sys.stderr)
        if directory:
            print(f"Results collected so far are saved in: {directory}")
        return 130 if isinstance(exc, KeyboardInterrupt) else 1


def handle_termination(*_):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, handle_termination)
    sys.exit(main())
