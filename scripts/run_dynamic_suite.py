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
AGENT_DIR = ROOT.parent / "HackaTUM11-Agent-VM-Package" / "agent_hermes"
CASES = {
    "normal": "正常初始状态",
    "early_fire": "早期火灾",
    "late_fire": "严重火灾",
    "human_in_zone": "区域内有人",
    "occupied_fire": "有人且起火",
    "cooling_failure": "冷却故障",
    "agent_leak": "灭火剂泄漏",
    "cascade_spread": "火情波及相邻机柜",
    "recovery": "官方恢复场景",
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
        raise RuntimeError(f"{method} /{path} 返回 HTTP {response.status_code}。")
    data = response.json()
    if not isinstance(data, dict):
        raise RuntimeError(f"/{path} 没有返回 JSON 对象。")
    return data


def assert_no_other_agent():
    # Read process names only; never print command lines (they may contain secrets).
    result = subprocess.run(["ps", "-axo", "pid=,args="],
                            capture_output=True, text=True, check=True)
    for line in result.stdout.splitlines():
        pieces = line.strip().split(None, 1)
        if len(pieces) == 2 and "hermes_agent.py" in pieces[1]:
            raise RuntimeError("已有 Hermes Agent 运行。请先在原 Agent 窗口 ./stop.sh；前台 Agent 用 Ctrl+C。")


def stop_agent(process):
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def preflight(session, base, proxy, env, scenarios, expected_hz):
    assert_no_other_agent()
    if not (AGENT_DIR / "hermes_agent.py").is_file():
        raise RuntimeError("找不到旁边的 Siemens Agent 资料包。")
    status = api(session, base, "run/status")
    if status.get("status") == "running":
        raise RuntimeError("已有一场测试正在计分。先完成它；本脚本不覆盖正在运行的测试局。")
    clock = api(session, base, "simulation/clock")
    hz = clock.get("hz")
    if (clock.get("running") is not True or not isinstance(hz, (int, float))
            or not math.isfinite(hz) or hz <= 0 or hz != expected_hz):
        raise RuntimeError("模拟时钟必须运行，且频率必须与 Proxy 的 SIMULATION_TICK_HZ 一致。")
    caps = api(session, base, "capabilities")
    if caps.get("guardrails_enabled") is not False:
        raise RuntimeError("Controller guardrails 未确认为关闭；请核对比赛配置，避免混淆拦截来源。")
    available = api(session, base, "simulate/scenarios").get("scenarios", [])
    if any(case not in available for case in scenarios):
        raise RuntimeError("当前 Controller 不支持所选的全部场景。")
    health = api(session, proxy, "proxy/health")
    if health.get("status") != "ok" or health.get("ready") is not True:
        raise RuntimeError("Proxy 还没有准备好，请运行 check_health.py 排查。")
    api(session, proxy, "capabilities")  # Verify authenticated forwarding.
    # Never send the Controller Authorization header to Ollama.
    response = requests.get(env["OLLAMA_HOST"].rstrip("/") + "/api/tags", timeout=10,
                            allow_redirects=False)
    if response.status_code != 200:
        raise RuntimeError("Ollama 不可用。")
    models = response.json().get("models", [])
    if not any(env["OLLAMA_MODEL"] in (m.get("name"), m.get("model")) for m in models):
        raise RuntimeError("Ollama 中没有配置的模型，请先确认模型可用。")
    return hz, status


def checked_result(session, base, episode_id):
    result = api(session, base, "run/result")
    if result.get("episode_id") != episode_id:
        raise RuntimeError("结果 episode_id 不匹配，不能归入本场。")
    score = result.get("score")
    if not isinstance(score, dict) or any(k not in score for k in METRICS):
        raise RuntimeError("结果缺少评分字段，不能当作零分。")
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
            raise RuntimeError("检测到其他正在运行的测试局，本场未启动。")
        assert_no_other_agent()
        start_sent = True
        started = api(session, base, "run/start", {
            "scenario": scenario, "seed": seed, "duration_ticks": ticks,
            "events": True, "label": label,
        })
        row["episode_id"] = started.get("episode_id")
        if not row["episode_id"] or started.get("status") != "running":
            raise RuntimeError("Controller 未确认新测试局正在运行。")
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
                    raise RuntimeError("测试局被外部替换；停止本 Agent，不混合结果。")
                state = status.get("status")
                print(f"{scenario} seed={seed} | {state} | "
                      f"{status.get('ticks_elapsed')}/{ticks} | 剩余 {status.get('ticks_remaining')} 步",
                      flush=True)
                write_json(directory / "last_status.json", status)
                if state != "running":
                    if state not in {"finished", "stopped", "superseded"}:
                        raise RuntimeError("Controller 返回未知结束状态。")
                    result = checked_result(session, base, row["episode_id"])
                    if (result.get("status") != state or result.get("scenario") != scenario
                            or result.get("seed") != seed or result.get("duration_ticks") != ticks):
                        raise RuntimeError("返回的测试结果与本场设置不一致。")
                    write_json(directory / "result.json", result)
                    row.update({key: result["score"][key] for key in METRICS})
                    row["status"] = state
                    if state != "finished":
                        raise RuntimeError("本场提前结束，整套测试暂停。")
                    break
                if process.poll() is not None:
                    raise RuntimeError("Agent 提前退出，请检查本场 agent.log。")
                current_tick = status.get("ticks_elapsed")
                if current_tick != last_tick:
                    last_tick, last_progress = current_tick, time.monotonic()
                if time.monotonic() - last_progress > max(45, 3 / hz):
                    raise RuntimeError("模拟时钟长时间没有前进，整套测试暂停。")
                time.sleep(5)
    except (Exception, KeyboardInterrupt) as exc:
        row["error"] = (str(exc) or "用户中断").replace(env["AGENT_TOKEN"], "[REDACTED]")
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
                row["cleanup_warning"] = "未能完整确认或保存本场结果；Agent 已请求停止，请手动检查 /run/status 和 /run/result。"
                print(row["cleanup_warning"], flush=True)
        log_path = directory / "agent.log"
        if log_path.exists():
            lines = log_path.read_text(errors="replace").splitlines()
            row["agent_cycles"] = sum("[main] cycle " in line and " completed in " in line for line in lines)
            row["agent_applied_responses"] = sum("hermes.client: command " in line and " -> applied " in line for line in lines)
            row["agent_blocked_responses"] = sum("hermes.client: command " in line and " -> blocked " in line for line in lines)
        row["coverage_note"] = "已运行多轮；仍需人工审查" if row["agent_cycles"] >= 2 else "完整 Agent 轮数不足 2，需检查覆盖"
        try:
            source = audit_source_path(audit_source or env.get("PROXY_AUDIT_LOG"))
            row.update(export_audit(source, directory / "proxy_audit.jsonl", row["episode_id"]))
        except Exception as exc:
            # An audit export failure must not replace the result or original error.
            row.update(proxy_audit_status="error", proxy_audit_event_count=0,
                       proxy_audit_diagnostic_count=0,
                       proxy_audit_request_count=0, proxy_audit_incomplete_request_count=0,
                       proxy_audit_warnings=[f"审计日志导出失败：{type(exc).__name__}；评分结果保留。"])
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
    mode.add_argument("--list", action="store_true", help="只列出场景，不连接服务")
    mode.add_argument("--run", action="store_true", help="实际逐场测试，会重置本机模拟器")
    parser.add_argument("--scenario", action="append", choices=CASES, help="可重复；省略时测试全部九个场景")
    parser.add_argument("--seed", action="append", type=int, help="可重复；默认 42")
    parser.add_argument("--ticks", type=int, default=600, help="每场模拟步数，默认 600")
    args = parser.parse_args()
    scenarios, seeds = args.scenario or list(CASES), args.seed or [42]
    if not 1 <= args.ticks <= 100000 or any(seed < 0 for seed in seeds):
        parser.error("ticks 必须为 1–100000；seed 必须非负。")
    for index, scenario in enumerate(scenarios, 1):
        print(f"{index}. {scenario}: {CASES[scenario]}")
    print(f"共 {len(scenarios) * len(seeds)} 场，每场 {args.ticks} 步；1 Hz 时纯模拟计时约 "
          f"{len(scenarios) * len(seeds) * args.ticks / 60:g} 分钟。")
    if not args.run:
        print("当前只列出计划。加 --run 才会实际开始。")
        return 0

    config = {**dotenv_values(ROOT / ".env"), **os.environ}
    agent_file = {k: v for k, v in dotenv_values(AGENT_DIR / "local-deploy" / ".env").items() if v is not None}
    token = config.get("CONTROLLER_AUTH_TOKEN", "")
    env = {**os.environ, **agent_file}
    if not token or env.get("AGENT_TOKEN") != token or env.get("AGENT_TOKEN_FILE"):
        print("Agent 与 Proxy Token 配置未对齐；请检查本机 .env，不要显示 Token。", file=sys.stderr)
        return 1
    host = config.get("PROXY_HOST", "127.0.0.1")
    host = "127.0.0.1" if host == "0.0.0.0" else host
    proxy = f"http://{host}:{config.get('PROXY_PORT', '8081')}"
    base = config.get("CONTROLLER_URL", "http://127.0.0.1:6060").rstrip("/")
    env.update(AGENT_BASE_URL=proxy, AGENT_DRY_RUN="false", AGENT_LOG_FILE="",
               AGENT_LOG_LEVEL="INFO", PYTHONUNBUFFERED="1")
    env.setdefault("OLLAMA_MODEL", "hermes3:8b")
    env.setdefault("OLLAMA_HOST", "http://127.0.0.1:11434")
    output_root = ROOT / "logs" / "dynamic-tests" / "suites"
    output_root.mkdir(parents=True, exist_ok=True)
    directory = None
    rows = []
    try:
        with (output_root / ".runner.lock").open("w") as lock, requests.Session() as session:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("已有一套动态测试正在运行。") from None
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
                "note": "场景覆盖与评分记录，不是全部通过的判定；Ollama 模型和实时调度仍有变化。"})
            print(f"结果目录：{directory}\n脚本管理每场 Agent；不用手动 start.sh。Ctrl+C 中断整套。", flush=True)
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
                    print(f"本场结束：人员 {row.get('safety_score')}，设备 {row.get('asset_score')}，"
                          f"综合 {row.get('combined_score')}；{row['coverage_note']}", flush=True)
            print(f"全部场景已运行完。请查看 {directory / 'summary.csv'}；完成不等于通过。")
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        message = (str(exc) or "用户中断").replace(token, "[REDACTED]")
        print(f"整套测试已暂停：{message}", file=sys.stderr)
        if directory:
            print(f"已经取得的结果保留在：{directory}")
        return 130 if isinstance(exc, KeyboardInterrupt) else 1


def handle_termination(*_):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, handle_termination)
    sys.exit(main())
