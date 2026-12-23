"""Private, ephemeral HTTP servers for benchmark_http. Never accept a target URL."""
from contextlib import contextmanager, closing
import logging
import multiprocessing
import os
from pathlib import Path
import resource
import secrets
import sys
import tempfile
from threading import Event, Lock, Thread
from time import process_time

from werkzeug.serving import make_server

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT.parent / "HackaTUM11-Datacenter-VM-Package/datacenter/code"
LAB_LIMIT = 60000


def _prepare(folder):
    # Spawned processes only. No project .env, parent tokens, proxy or remote sinks.
    os.chdir(folder)
    for name in set(os.environ) - {"PATH", "LANG", "TMPDIR"}:
        del os.environ[name]
    sys.stdout = sys.stderr
    logging.disable(logging.CRITICAL)


def _serve(pipe, app, snapshot, outage=None):
    with make_server("127.0.0.1", 0, app, threaded=True) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
        worker.start()
        try:
            pipe.send(server.server_port)
            while True:
                action = pipe.recv()
                if action == "stop":
                    return
                if action in ("fail", "restore") and outage is not None:
                    outage.set() if action == "fail" else outage.clear()
                rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                pipe.send(dict(snapshot(), cpu=process_time(),
                               peak_mib=round(rss / (1024**2 if sys.platform == "darwin" else 1024), 1)))
        finally:
            server.shutdown()
            worker.join()


def _plant(pipe, folder, token, raised):
    _prepare(folder)
    sys.path.insert(0, str(VENDOR))
    os.environ.update(CONTROLLER_AUTH_TOKEN=token, SIMULATION_TICK_HZ="1",
                      SIMULATION_TIME_SCALE="5", SIMULATION_REALISM_PROFILE="realistic",
                      SIMULATION_GUARDRAILS_ENABLED="0", SIMULATION_OCCUPANCY_SCALE="1",
                      GUARDRAIL_AUDIT_LOG=str(Path(folder) / "guardrails.jsonl"))
    if raised:
        os.environ["CONTROLLER_RATE_LIMIT_PER_MIN"] = str(LAB_LIMIT)
    import controlller_app as sim
    from flask import request

    outage = Event()
    lock = Lock()
    writes = 0

    @sim.app.before_request
    def instrument():
        nonlocal writes
        if request.path == "/sensors/readings" and outage.is_set():
            return {"error": "test outage"}, 503
        if request.method == "POST" and request.path.startswith("/actuator/"):
            with lock:
                writes += 1

    def snapshot():
        with lock:
            return dict(writes=writes, limit=sim.RATE_LIMIT_PER_MIN)

    try:
        if sim.controller.start_episode("normal", 42, duration_ticks=600, events=False)["status"] != "running":
            raise RuntimeError("Could not start the disposable episode")
        _serve(pipe, sim.app, snapshot, outage)
    finally:
        sim.clock.stop()


def _proxy(pipe, folder, token, raised, port, agent, operator):
    _prepare(folder)
    sys.path.insert(0, str(ROOT))
    from proxy_app import JsonlAudit, ProxyRuntime, RecoveryStore, Settings, create_app

    settings = Settings(token=token, agent_token=agent, operator_token=operator,
                        controller_url=f"http://127.0.0.1:{port}",
                        read_limit=LAB_LIMIT if raised else Settings.read_limit)
    with RecoveryStore("state.sqlite3", settings.controller_url) as store, closing(JsonlAudit("audit.jsonl")) as audit:
        runtime = ProxyRuntime(settings, audit=audit, store=store)
        app = create_app(runtime)
        runtime.start()
        try:
            _serve(pipe, app, lambda: dict(limit=settings.read_limit, ready=runtime.response_snapshot()["ready"]))
        finally:
            runtime.stop()


def _receive(pipe):
    if not pipe.poll(15):
        raise TimeoutError("Benchmark server did not respond")
    return pipe.recv()


@contextmanager
def _child(target, *params):
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    proc = ctx.Process(target=target, args=(child, *params), daemon=True)
    proc.start()
    child.close()

    def control(action="stats"):
        parent.send(action)
        return _receive(parent)

    try:
        port = _receive(parent)
        yield port, control
    finally:
        try:
            if proc.is_alive():
                parent.send("stop")
        except OSError:
            pass
        parent.close()
        proc.join(5)
        if proc.is_alive():
            proc.terminate()
            proc.join(3)
        if proc.exitcode != 0 and sys.exc_info()[0] is None:
            raise RuntimeError("Benchmark server exited abnormally")


@contextmanager
def stack(raised):
    if not (VENDOR / "controlller_app.py").is_file():
        raise FileNotFoundError(f"Siemens simulator required at {VENDOR}")
    token, agent, operator = (secrets.token_urlsafe(32) for _ in range(3))
    with tempfile.TemporaryDirectory(prefix="aegis-load-") as folder:
        with _child(_plant, folder, token, raised) as (port, plant):
            with _child(_proxy, folder, token, raised, port, agent, operator) as (front, proxy):
                yield f"http://127.0.0.1:{front}", agent, plant, proxy
