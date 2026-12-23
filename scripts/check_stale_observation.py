"""Read one real Controller frame, let it expire, verify zero write attempts.

Uses the real A/B/C and Flask route in a separate in-process test instance.
Does not connect to or pause the running Proxy on port 8081. The transport
rejects all device writes even if the expiry check regresses.
"""

from pathlib import Path
import sys
from time import monotonic, sleep

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv
import requests

from proxy_app import ProxyRuntime, Settings, create_app


class ReadOnlyTransport:
    def __init__(self, delegate):
        self.delegate = delegate
        self.write_attempts = 0

    def request(self, method, url, **kwargs):
        if method.upper() != "GET":
            self.write_attempts += 1
            raise RuntimeError("Stale check forbids upstream writes.")
        return self.delegate.request(method, url, **kwargs)


def run_check(settings, *, transport, wait=sleep):
    guard = ReadOnlyTransport(transport)
    runtime = ProxyRuntime(settings, transport=guard)
    client = create_app(runtime).test_client()
    print("[1/3] 独立测试实例：从 Controller 采集一次，经过真实 A/B/C。", flush=True)
    if not runtime.sample_once() or client.get("/proxy/health").status_code != 200:
        print("FAIL：未取得新观测，不能把连接失败当作过期测试通过。")
        return 1

    # No runtime.start() or A.start(): old receipts remain unchanged as time passes.
    delay = max(0., runtime.last_sample + settings.max_age + .1 - monotonic())
    print(f"[2/3] 不再采样，等待 {delay:.2f} 秒；观测有效期为 {settings.max_age:g} 秒。", flush=True)
    wait(delay)
    health = client.get("/proxy/health")
    response = client.post("/actuator/rack5-alarm/command", json={"value": 1},
                           headers={"Authorization": f"Bearer {settings.agent_token}"})
    result = response.get_json() or {}
    print("[3/3] 在独立实例内提交警报命令，检查过期拦截。")
    print("status:", result.get("status"))
    print("reason:", result.get("reason"))
    print("Controller 写入尝试次数:", guard.write_attempts)
    passed = (health.status_code == 503 and response.status_code == 200
              and result.get("status") == "blocked"
              and result.get("reason") == "OBSERVATION_EXPIRED"
              and guard.write_attempts == 0)
    print("PASS：观测过期后拦截命令，未尝试写入 Controller。" if passed
          else "FAIL：结果不符合过期拦截预期；检查脚本已禁止实际设备写入。")
    return 0 if passed else 1


def main():
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    try:
        settings = Settings.from_env()
    except ValueError:
        print("FAIL：请检查本机 .env 的 Token、地址和时间配置；不要输出 Token。")
        return 1
    with requests.Session() as session:
        session.trust_env = False
        return run_check(settings, transport=session)


if __name__ == "__main__":
    sys.exit(main())
