"""One offline concurrency lesson. Run with Python 3.12 from the repository root.

The main process shows thread identity. Two child processes use the same probe
with different copies of the proxy. No branch switch, .env, sockets or live Agent.
"""
import os
from pathlib import Path
import subprocess
import sys
import threading

ROOT = Path(__file__).resolve().parents[1]
BASE = "f412362f7c7d8e43eae3602968f5c45d9ae1818d"


def show_identity():
    print("PID", os.getpid(), "thread", threading.current_thread().name)


def basics():
    show_identity()
    worker = threading.Thread(target=show_identity, name="sampler")
    worker.start()
    worker.join()


def probe(method):
    """Hold one reply until the observer finishes or the observation window closes."""
    from concurrent.futures import ThreadPoolExecutor
    from unittest.mock import patch
    from proxy_app import ProxyRuntime, Settings, create_app
    from test_proxy_app import FakeController

    plant = FakeController()
    # The archived competition revision predates separate HTTP roles.
    roles = dict(agent_token="lab-agent", operator_token="lab-ops") if hasattr(Settings, "require_roles") else {}
    runtime = ProxyRuntime(Settings(token="lab", controller_url="http://offline.invalid", **roles),
                           transport=plant, audit=lambda event: None)
    client = create_app(runtime).test_client()
    if not runtime.sample_once():
        raise RuntimeError("Initial sample failed")

    waiting = threading.Event()
    release = threading.Event()
    observing = threading.Event()
    original = plant.request

    def slow_reply(verb, url, **kwargs):
        response = original(verb, url, **kwargs)
        if verb == method and (verb == "POST" or url.endswith("/sensors/readings")):
            waiting.set()
            if not release.wait(5):
                raise TimeoutError("Lab watchdog")
        return response

    def command():
        return runtime.command("rack5-alarm", 1)

    def observer():
        observing.set()
        if method == "GET":
            return client.get("/proxy/health").status_code == 200
        return runtime.sample_once()

    with patch.object(plant, "request", side_effect=slow_reply), ThreadPoolExecutor(2) as pool:
        first = pool.submit(runtime.sample_once if method == "GET" else command)
        try:
            if not waiting.wait(2):
                raise RuntimeError("Controller did not reach the simulated delay")
            free = runtime.lock.acquire(blocking=False)
            if free:
                runtime.lock.release()
            competing = command()
            other = pool.submit(observer)
            if not observing.wait(2):
                raise RuntimeError("Observer did not start")
            try:
                finished = other.result(timeout=0.5)
            except TimeoutError:
                finished = False
        finally:
            release.set()
        result = first.result(timeout=2)
        if not other.result(timeout=2):
            raise RuntimeError("Observer failed")
    if result is not True and result.get("status") != "applied":
        raise RuntimeError(f"Original operation failed: {result}")
    if competing.get("reason") != "PROXY_BUSY_RETRY_WITH_NEW_PROPOSAL":
        raise RuntimeError(f"Expected a busy response, got {competing}")
    if len(plant.writes) != int(method == "POST"):
        raise RuntimeError("Unexpected device write count")
    action = "health" if method == "GET" else "sampling"
    print(f"  slow {method:4} | lock free: {str(free):5} | {action:8} finished before reply: "
          f"{str(finished):5} | second command: busy | POSTs: {len(plant.writes)}")
    return free, finished


def compare():
    import io
    import tarfile
    import tempfile

    # Load the two versions in isolated Python processes to avoid module reuse.
    archive = subprocess.check_output(["git", "archive", "--format=tar", BASE], cwd=ROOT)
    with tempfile.TemporaryDirectory(prefix="aegis-lock-lab-") as directory:
        with tarfile.open(fileobj=io.BytesIO(archive)) as files:
            files.extractall(directory, filter="data")
        for label, folder in (("competition", directory), ("local", ROOT)):
            print(label, flush=True)
            subprocess.run([sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--probe", label],
                           cwd=folder, check=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--probe"]:
        root = Path.cwd()
        sys.path[:0] = [str(root), str(root / "tests")]
        expected = sys.argv[2] == "local"
        for verb in ("GET", "POST"):
            if probe(verb) != (expected, expected):
                raise SystemExit("Unexpected result. Check the proxy version and observer scheduling.")
    else:
        basics()
        if "--basics" not in sys.argv:
            compare()
