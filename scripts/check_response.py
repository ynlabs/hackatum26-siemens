"""Read the local Proxy's isolation/response diagnostics without changing a run."""
import json
import os
from pathlib import Path
import sys

from dotenv import load_dotenv
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from proxy_settings import local_endpoints


def main():
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    token = os.getenv("PROXY_OPERATOR_TOKEN")
    if not token:
        print("请检查本机只读凭证配置。", file=sys.stderr)
        return 1
    try:
        _, proxy = local_endpoints(os.environ)
        with requests.Session() as session:
            session.trust_env = False
            response = session.get(proxy + "/proxy/response", headers={"Authorization": f"Bearer {token}"},
                                   timeout=5, allow_redirects=False)
        if response.status_code != 200:
            print(f"无法读取响应状态：HTTP {response.status_code}。请确认已重启新版 Proxy。", file=sys.stderr)
            return 1
        body = response.json()
        if not isinstance(body, dict) or not isinstance(body.get("racks"), list):
            raise ValueError("Invalid response envelope")
        print(json.dumps(body, ensure_ascii=False, indent=2, allow_nan=False))
        return 0
    except (requests.RequestException, ValueError):
        print("无法读取响应状态：服务不可达或返回格式错误。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
