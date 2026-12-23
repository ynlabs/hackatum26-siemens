"""Read-only progress viewer for a Siemens episode; never sends POST requests."""

import argparse
import json
import os
from pathlib import Path
import re
import sys
import time

from dotenv import dotenv_values
import requests


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from proxy_settings import local_endpoints
METRICS = {
    "fatalities": "死亡事件",
    "near_miss_dose": "累计危险暴露",
    "total_hardware_loss": "机柜损失比例之和",
    "safety_score": "人员安全分",
    "asset_score": "设备保护分",
    "combined_score": "综合分",
}


def get_json(session, base, path):
    response = session.get(f"{base}/{path}", timeout=10, allow_redirects=False)
    if response.status_code != 200:
        raise RuntimeError(f"GET /{path} 返回 HTTP {response.status_code}，请先检查服务。")
    result = response.json()
    if not isinstance(result, dict):
        raise RuntimeError(f"GET /{path} 没有返回 JSON 对象。")
    return result


def watch(session, base, output_dir, interval, once=False):
    episode_id = None
    while True:
        status = get_json(session, base, "run/status")
        state = status.get("status")
        if state == "idle":
            print("当前没有测试局。先按操作说明创建一场；本脚本只查询，不会创建场景。")
            return 1
        current_id = status.get("episode_id")
        if not isinstance(current_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", current_id):
            raise RuntimeError("Controller 返回了无效的 episode_id。")
        if episode_id is None:
            episode_id = current_id
            print(f"场景：{status.get('scenario')} | seed：{status.get('seed')} | episode：{episode_id}")
            print("每 5 秒左右打印新进度；Ctrl+C 只退出查看，Agent 和模拟器仍继续运行。")
        elif current_id != episode_id:
            raise RuntimeError("测试局已被替换，停止查看以避免混合两场结果。")

        print(f"状态：{state} | 已完成：{status.get('ticks_elapsed')} / "
              f"{status.get('duration_ticks')} | 剩余：{status.get('ticks_remaining')} 步",
              flush=True)
        if state == "running":
            if once:
                return 0
            time.sleep(interval)
            continue
        if state not in {"finished", "stopped", "superseded"}:
            raise RuntimeError("Controller 返回了未知测试状态。")

        result = get_json(session, base, "run/result")
        if result.get("episode_id") != episode_id or result.get("status") != state:
            raise RuntimeError("结果与刚才查看的测试局不匹配，没有保存。")
        score = result.get("score")
        if not isinstance(score, dict) or any(key not in score for key in METRICS):
            raise RuntimeError("本场结果缺少评分字段，没有把缺失值当作零分。")
        output_dir.mkdir(parents=True, exist_ok=True)
        destination = output_dir / f"{episode_id}.json"
        with destination.open("w", encoding="utf-8") as handle:
            json.dump(result, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        print("\n本场已跑满计划步数。" if state == "finished" else "\n本场提前结束，不能当作完整时长测试。")
        for key, label in METRICS.items():
            print(f"{label} ({key}): {score[key]}")
        print(f"完整结果已保存：{destination}")
        print("完成不等于通过。Agent 不会随本场自动停止；请在 Agent 终端执行 ./stop.sh。")
        return 0 if state == "finished" else 1


def main():
    parser = argparse.ArgumentParser(description="只读查看 Siemens 测试进度；结束后保存完整结果并打印成绩。")
    parser.add_argument("--once", action="store_true", help="只查一次；已结束则读取并保存结果")
    args = parser.parse_args()
    # Match the proxy's usual environment-over-file precedence without printing secrets.
    config = {**dotenv_values(ROOT / ".env"), **os.environ}
    token = config.get("CONTROLLER_AUTH_TOKEN")
    if not token:
        print("缺少 CONTROLLER_AUTH_TOKEN，请检查项目本机 .env。", file=sys.stderr)
        return 1
    try:
        base, _ = local_endpoints(config)
        with requests.Session() as session:
            session.trust_env = False
            session.headers["Authorization"] = f"Bearer {token}"
            return watch(session, base, ROOT / "logs" / "dynamic-tests", 5, args.once)
    except KeyboardInterrupt:
        print("\n已退出进度查看；本场测试和 Agent 仍继续运行。")
        return 130
    except (requests.RequestException, ValueError, OSError, RuntimeError) as exc:
        message = str(exc).replace(token, "[REDACTED]")
        print(f"查看失败：{message}\n本脚本没有重置场景或停止 Agent。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
