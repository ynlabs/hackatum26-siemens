"""Opt-in C HTTP boundary; no background thread starts on import.

Use create_app with the shared SnapshotStore. A owns its publisher lifecycle.
The CLI's --local-sampler is a development bridge, not a replacement for A.
"""
import argparse
import hmac
import json
import os
import re
from threading import Event, Thread
from time import monotonic
from uuid import uuid4
from urllib.parse import urlsplit

import requests
from flask import Flask, jsonify, request

from .execution import Coordinator, Plan
from .kernel import Command, Evidence, SnapshotStore

READ_PATH = re.compile(r"(?:health|capabilities|sensors|sensors/readings|actuators|"
                       r"simulation/state|simulation/events|sensors/rack(?:[1-9]|10)-(?:top|bottom)-[a-z_]+/history|"
                       r"actuator/rack(?:[1-9]|10)-[a-z_]+)")
AUTO_EGRESS = frozenset({("alarm", 1), ("evac_light", 1), ("door_lock", 0), ("gas_pump", 0)})


class ControllerTransport:
    def __init__(self, base_url, token):
        # Host is operator configuration, never taken from Agent requests.
        parsed = urlsplit(base_url)
        if (not token or parsed.scheme != "http" or parsed.hostname != "127.0.0.1"
                or parsed.port is None or not 1 <= parsed.port <= 65535
                or parsed.username is not None or parsed.password is not None
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
            raise ValueError("This prototype transport requires a token and a loopback controller URL.")
        self.base = base_url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {token}"}

    def read(self, path, params=None):
        r = requests.get(f"{self.base}/{path}", headers=self.headers, params=params,
                         timeout=(1, 2), allow_redirects=False)
        r.raise_for_status()
        if r.status_code != 200:
            raise ValueError("Unexpected controller response.")
        return r.json()

    def send(self, command):
        r = requests.post(f"{self.base}/actuator/{command.name}/command", headers=self.headers,
                          json={"value": command.value}, timeout=(1, 2), allow_redirects=False)
        # No automatic retries; even an HTTP error may follow an applied write.
        r.raise_for_status()
        if r.status_code != 200:
            raise ValueError("Unexpected controller response.")
        return r.json()


def create_app(coordinator, token, *, propose_fallback=True):
    if not token:
        raise ValueError("Bearer authentication is mandatory.")
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 4096
    # One in-progress plan per rack. It is driven by the supervisor, not requests.
    plans = {}
    planned_versions = {}
    app.extensions["c_safety"] = {"coordinator": coordinator, "plans": plans}

    @app.before_request
    def authenticate():
        if not hmac.compare_digest(request.headers.get("Authorization", "").encode(), f"Bearer {token}".encode()):
            return jsonify(error="unauthorized"), 401

    @app.post("/actuator/<name>/command")
    def command(name):
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {"value"}:
            return jsonify(status="blocked", reason="Expected only the value field.", reason_code="INVALID_PAYLOAD"), 400
        request_id = request.headers.get("X-Request-ID") or str(uuid4())
        try:
            cmd = Command.parse(name, body["value"])
            # This lock also serializes scheduling with the supervisor.
            with coordinator._lock:
                result = coordinator.submit(request_id, name, body["value"], epoch=coordinator.store.epoch)
                decision = result["decision"]
                version = (coordinator.store.epoch, decision.get("version"))
                if (propose_fallback and result["status"] == "blocked" and decision.get("suggest_signaling")
                        and planned_versions.get(cmd.rack) != version
                        and (cmd.rack not in plans or plans[cmd.rack].status in ("confirmed", "failed", "cancelled", "dry_run"))):
                    evidence = coordinator.store.current(cmd.rack)
                    from .kernel import Decision
                    plans[cmd.rack] = Plan.egress(str(uuid4()), evidence, Decision(**decision),
                                                coordinator.clock(), coordinator.policy.max_age)
                    planned_versions[cmd.rack] = version
            blocked = result["status"] in ("blocked", "rejected")
            return jsonify(status="blocked" if blocked else result["status"], name=name,
                           requested=cmd.value, reason=decision.get("reason", result["code"]),
                           reason_code=result["code"], execution=result, request_id=request_id)
        except ValueError:
            return jsonify(status="blocked", reason="Invalid command or reused request ID.", reason_code="INVALID_COMMAND"), 400
        except Exception:
            # Do not disclose token, controller error body, or traceback.
            return jsonify(status="blocked", reason="Safety service unavailable; outcome may require reconciliation.",
                           reason_code="SAFETY_SERVICE_ERROR"), 503

    @app.get("/<path:path>")
    def observe(path):
        if not READ_PATH.fullmatch(path):
            return jsonify(error="route not allowed"), 403
        try:
            return jsonify(coordinator.transport.read(path, params=request.args))
        except Exception:
            return jsonify(error="controller observation unavailable"), 502

    return app


def supervise(app):
    state = app.extensions["c_safety"]
    c, plans = state["coordinator"], state["plans"]
    with c._lock:
        for request_id in list(c.pending.values()):
            c.poll(request_id)
        for plan in list(plans.values()):
            c.advance(plan)


def sample_local(store, transport, assessment):
    """Raw dev-only A bridge with the same B handoff. No private truth API."""
    sensors = transport.read("sensors/readings")
    sensor_at = monotonic()
    actuators = transport.read("actuators")
    actuator_at = monotonic()
    for rack in range(1, 11):
        personnel = assessment.observe(rack, sensors, actuators,
                                       sensor_received_at=sensor_at, actuator_received_at=actuator_at)
        store.publish(Evidence(rack, store.epoch, sensors, actuators, personnel,
                               sensor_at, actuator_at, monotonic()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--controller", default="http://127.0.0.1:6060")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--local-sampler", action="store_true")
    parser.add_argument("--execute", action="store_true", help="Opt in to real plant writes; default is dry-run.")
    parser.add_argument("--automatic-egress", action="store_true", help="Authorize the four first-response actions.")
    args = parser.parse_args()
    token = os.environ.get("CONTROLLER_AUTH_TOKEN", "")
    transport, store = ControllerTransport(args.controller, token), SnapshotStore(str(uuid4()))
    def audit(event):
        print(json.dumps(event, ensure_ascii=False, allow_nan=False), flush=True)
    c = Coordinator(store, transport, dry_run=not args.execute, audit=audit,
                    automatic_actions=AUTO_EGRESS if args.automatic_egress else frozenset())
    app = create_app(c, token)
    stop = Event()
    def worker():
        from b_assessment import BAssessment
        assessment = BAssessment()
        while not stop.is_set():
            if args.local_sampler:
                try:
                    sample_local(store, transport, assessment)
                except Exception:
                    # Retain original timestamps; freshness expires naturally.
                    audit({"event": "sampling_unavailable", "at": monotonic()})
            supervise(app)
            stop.wait(.25)
    Thread(target=worker, daemon=True).start()
    print("C proxy: dry_run=", c.dry_run, "automatic_egress=", bool(c.automatic_actions), flush=True)
    try:
        app.run(host="127.0.0.1", port=args.port, threaded=True, use_reloader=False)
    finally:
        stop.set()


if __name__ == "__main__":
    main()
