"""Read-only connectivity checks; run with the project's Python interpreter."""
import os
from pathlib import Path
import sys

from dotenv import load_dotenv
import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from proxy_settings import local_endpoints

load_dotenv(ROOT / ".env")
controller, proxy = local_endpoints(os.environ)
checks = [("Controller", controller + "/health"),
          ("Team Proxy", proxy + "/proxy/health"),
          ("Proxy to Controller", proxy + "/health")]
failed = False
for name, url in checks:
    try:
        token = {"Team Proxy": os.getenv("PROXY_OPERATOR_TOKEN"),
                 "Proxy to Controller": os.getenv("PROXY_AGENT_TOKEN")}.get(name)
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        with requests.Session() as session:
            session.trust_env = False
            response = session.get(url, headers=headers, timeout=5, allow_redirects=False)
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
