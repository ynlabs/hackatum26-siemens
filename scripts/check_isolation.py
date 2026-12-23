"""Verify the local Siemens demo's listeners and role matrix. Sends GET only."""
from ipaddress import IPv4Address
from pathlib import Path
import os
import subprocess
import sys
from urllib.parse import urlsplit

from dotenv import dotenv_values
import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from proxy_settings import Settings, local_endpoints
from scripts.run_dynamic_suite import AGENT_DIR, agent_environment
from scripts.setup_local_roles import PLANT, dashboard_endpoint


def loopback_only(url, *, optional=False):
    """Check actual socket bindings, including wildcard and IPv6 listeners."""
    endpoint = urlsplit(url)
    port = endpoint.port
    if not IPv4Address(endpoint.hostname).is_loopback:
        return False
    result = subprocess.run(["lsof", "-nP", "-a", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fn"],
                            capture_output=True, text=True, timeout=5)
    addresses = {s[1:] for s in result.stdout.splitlines() if s.startswith("n")}
    if optional and result.returncode == 1 and not result.stdout and not result.stderr:
        return None
    return result.returncode == 0 and addresses == {f"{endpoint.hostname}:{port}"}


def check(config, agent, plant):
    base, proxy = local_endpoints(config)
    settings = Settings.from_env(config)
    key = agent_environment(config, agent)["AGENT_TOKEN"]
    ops = settings.operator_token
    for label, url in (("Controller", base), ("Proxy", proxy)):
        if not loopback_only(url):
            raise RuntimeError(f"Unverified or non-loopback listener: {label}.")
        print(f"PASS {label} listens on loopback only")
    dashboard = dashboard_endpoint(plant)
    binding = loopback_only(dashboard, optional=True)
    if dashboard in (base, proxy) or binding is False:
        raise RuntimeError("Unexpected Dashboard listener.")
    print("SKIP Dashboard not detected on configured port" if binding is None
          else "PASS Dashboard listens on loopback only")

    checks = [
        ("Controller credential -> Controller", base, "/capabilities", settings.token, 200),
        ("Agent -> Controller", base, "/capabilities", key, 401),
        ("Operator -> Controller", base, "/capabilities", ops, 401),
        ("Anonymous -> Proxy observations", proxy, "/capabilities", None, 401),
        ("Agent -> Proxy -> Controller", proxy, "/capabilities", key, 200),
        ("Agent -> diagnostics", proxy, "/proxy/response", key, 401),
        ("Operator -> diagnostics", proxy, "/proxy/response", ops, 200),
        ("Operator -> Agent reads", proxy, "/actuators", ops, 401),
        ("Agent -> experiment results", proxy, "/run/result", key, 404),
    ]
    passed = True
    for name, origin, path, token, expected in checks:
        with requests.Session() as session:
            session.trust_env = False
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            response = session.get(origin + path, headers=headers, allow_redirects=False, timeout=5)
            ok = response.status_code == expected
            if expected == 200 and ok:
                body = response.json()
                ok = isinstance(body, dict) and isinstance(body.get("racks"), list)
            print(f"{'PASS' if ok else 'FAIL'} {name} (HTTP {response.status_code})")
            passed &= ok
    return passed


def main():
    config = {**dotenv_values(ROOT / ".env"), **os.environ}
    agent = dotenv_values(AGENT_DIR / "local-deploy" / ".env")
    try:
        return 0 if check(config, agent, dotenv_values(PLANT)) else 1
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError, TypeError) as exc:
        print(f"FAIL ({type(exc).__name__}). Check local role files, listeners and lsof.",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
