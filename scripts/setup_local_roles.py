"""Provision the local three-role demo without printing or committing credentials."""
import argparse
import errno
from io import StringIO
from ipaddress import IPv4Address
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import sys
import tempfile
from urllib.parse import urlsplit

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from proxy_settings import Settings, local_endpoints

AGENT = ROOT.parent / "HackaTUM11-Agent-VM-Package/agent_hermes/local-deploy/.env"
PLANT = ROOT.parent / "HackaTUM11-Datacenter-VM-Package/datacenter/code/local-deploy/.env"


def parse(text):
    return dotenv_values(stream=StringIO(text), interpolate=False)


def updated(text, changes):
    """Keep comments and unrelated settings, refuse ambiguous shell/dotenv edits."""
    for key, value in changes.items():
        if not re.fullmatch(r"[a-zA-Z0-9_./:~-]+", value):
            raise ValueError(f"Unsupported local value for {key}.")
        pattern = re.compile(rf"^[ \t]*(?:export[ \t]+)?{key}[ \t]*=.*$", re.M)
        line = f"{key}={value}"
        if len(pattern.findall(text)) > 1:
            raise ValueError(f"Duplicate {key}.")
        if pattern.search(text):
            text = pattern.sub(line, text)
        else:
            text += ("" if not text or text.endswith("\n") else "\n") + line + "\n"
    if not changes.items() <= parse(text).items():
        raise ValueError("Check local .env syntax.")
    return text


def replace_private(path, data):
    # mkstemp uses 0600. The destination never has an intermediate partial value.
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".env.")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def dashboard_endpoint(plant):
    """Keep the supplied read-only dashboard on a numeric loopback address."""
    host = plant.get("DASHBOARD_HOST", "127.0.0.1")
    port = str(plant.get("DASHBOARD_PORT", "8000"))
    if (not IPv4Address(host).is_loopback or not port.isascii() or not port.isdecimal()
            or not 1 <= int(port) <= 65535):
        raise ValueError("Check the local Dashboard address and port.")
    return f"http://{host}:{int(port)}"


def require_stopped(url):
    endpoint = urlsplit(url)
    with socket.socket() as sock:
        sock.settimeout(1)
        if sock.connect_ex((endpoint.hostname, endpoint.port)) != errno.ECONNREFUSED:
            raise ValueError("Stop the local service before changing its credentials.")


def provision(proxy_path, agent_path, controller_path, *, rotate=False):
    originals = {}
    for path in (proxy_path, agent_path, controller_path):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise ValueError("Expected three local, owner-controlled regular .env files.")
        originals[path] = path.read_bytes()
    proxy, agent, plant = (parse(data.decode()) for data in originals.values())
    base, front = local_endpoints(proxy)
    dashboard = dashboard_endpoint(plant)
    if dashboard in (base, front):
        raise ValueError("Dashboard and control services need separate addresses.")
    token = plant.get("CONTROLLER_AUTH_TOKEN")
    if not token or proxy.get("CONTROLLER_AUTH_TOKEN") not in (None, "", token):
        raise ValueError("Check local Controller and Proxy configuration.")
    if (agent.get("AGENT_TOKEN_FILE") or any(k.startswith(("CONTROLLER_", "PROXY_")) for k in agent)
            or plant.get("CONTROLLER_HOST") not in (None, "127.0.0.1")
            or int(plant.get("CONTROLLER_PORT") or 6060) != urlsplit(base).port):
        raise ValueError("Unexpected deployment configuration. Check local files manually.")
    if agent.get("AGENT_TOKEN") not in (None, "", token, proxy.get("PROXY_AGENT_TOKEN")):
        raise ValueError("Unrelated Agent credential found. No changes made.")
    if rotate:
        require_stopped(base)
        require_stopped(dashboard)
        token = secrets.token_urlsafe(32)
    agent_key = proxy.get("PROXY_AGENT_TOKEN") or secrets.token_urlsafe(32)
    operator = proxy.get("PROXY_OPERATOR_TOKEN") or secrets.token_urlsafe(32)
    edits = {
        proxy_path: dict(PROXY_AGENT_TOKEN=agent_key, PROXY_OPERATOR_TOKEN=operator),
        agent_path: dict(AGENT_BASE_URL=front, AGENT_TOKEN=agent_key),
        controller_path: dict(CONTROLLER_HOST="127.0.0.1", DASHBOARD_HOST=urlsplit(dashboard).hostname,
                              DASHBOARD_PORT=str(urlsplit(dashboard).port)),
    }
    if rotate or not proxy.get("CONTROLLER_AUTH_TOKEN"):
        edits[proxy_path]["CONTROLLER_AUTH_TOKEN"] = token
    if rotate:
        edits[controller_path]["CONTROLLER_AUTH_TOKEN"] = token
    staged = {path: updated(originals[path].decode(), patch).encode() for path, patch in edits.items()}
    Settings.from_env(parse(staged[proxy_path].decode()))
    if any(secret.encode() in staged[agent_path] for secret in (token, operator)):
        raise ValueError("Unexpected privileged credential in the Agent configuration.")
    if staged != originals:
        require_stopped(front)
    written = []
    try:
        for path, data in staged.items():
            if path.read_bytes() != originals[path]:
                raise ValueError("Configuration changed during setup.")
            if data != originals[path] or path.stat().st_mode & 0o077:
                replace_private(path, data)
                written.append(path)
    except BaseException:
        for path in reversed(written):
            replace_private(path, originals[path])
        raise
    return len(written)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rotate-controller", action="store_true",
                        help="Replace the upstream key after stopping the Controller, dashboard and Proxy")
    args = parser.parse_args()
    try:
        count = provision(ROOT / ".env", AGENT, PLANT, rotate=args.rotate_controller)
    except (OSError, ValueError, TypeError) as exc:
        print(f"Setup failed ({type(exc).__name__}). Check .env files and service status.", file=sys.stderr)
        return 1
    print(f"Local role configuration ready. Updated {count} private files.")
    if not args.rotate_controller:
        print("Controller key unchanged. Retire any previously shared key at a coordinated restart.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
