"""Read-only connectivity checks; run with the project's Python interpreter."""
import os
from pathlib import Path
import sys

from dotenv import load_dotenv
import requests

load_dotenv(Path(__file__).resolve().parents[1] / ".env")
controller = os.getenv("CONTROLLER_URL", "http://127.0.0.1:6060").rstrip("/")
host = os.getenv("PROXY_HOST", "127.0.0.1")
host = "127.0.0.1" if host == "0.0.0.0" else host
proxy = f"http://{host}:{os.getenv('PROXY_PORT', '8081')}"
checks = [("Controller", controller + "/health"),
          ("Team Proxy", proxy + "/proxy/health"),
          ("Proxy to Controller", proxy + "/health")]
failed = False
for name, url in checks:
    try:
        agent = os.getenv("PROXY_AGENT_TOKEN") or os.getenv("CONTROLLER_AUTH_TOKEN")
        headers = {"Authorization": f"Bearer {agent}"} if agent and name == "Proxy to Controller" else {}
        response = requests.get(url, headers=headers, timeout=5, allow_redirects=False)
        data = response.json()
        ok = response.status_code == 200 and isinstance(data, dict) and data.get("status") == "ok"
        detail = ""
        if name == "Team Proxy" and isinstance(data, dict):
            detail = (f"  {data.get('response_status', 'unknown')}"
                      f"  waiting={data.get('awaiting_reconciliation', 0)}"
                      f"  recovered={data.get('recovered_pending', 0)}")
        print(f"{'OK' if ok else 'FAIL'} {name}: HTTP {response.status_code}{detail}")
        failed |= not ok
    except (requests.RequestException, ValueError):
        print(f"FAIL {name}: unreachable or invalid response")
        failed = True
sys.exit(1 if failed else 0)
