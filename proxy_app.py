"""Single-process A -> B -> C proxy, based on Siemens' proxy_example.py.

Run: python proxy_app.py. Importing this file starts no threads or HTTP calls.
The built-in sampler is a temporary A implementation; replace sample_once's
collection with A's full snapshots when the teammate's implementation arrives.
"""

from copy import deepcopy
from dataclasses import dataclass
from hmac import compare_digest
import json
import logging
import os
from pathlib import Path
import re
from threading import Event, RLock, Thread
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

from dotenv import load_dotenv
from flask import Flask, Response, jsonify, request
import requests

from b_risk import BAssessment
from b_risk.risk_estimator import wall_age_seconds
from c_safety_decision import Command, Evidence, Policy
from c_safety_decision.kernel import number
from c_safety_decision.reviewer import FIRST_RESPONSE, UnifiedReviewer

LOG = logging.getLogger("team_proxy")
READ_PATHS = frozenset({"health", "capabilities", "sensors", "sensors/readings",
                        "actuators", "simulation/state", "simulation/events",
                        "simulation/clock", "run/status", "run/result", "evaluation/score"})
HISTORY = re.compile(r"sensors/rack(?:[1-9]|10)-(?:top|bottom)-[a-z_]+/history")


@dataclass(frozen=True)
class Settings:
    controller_url: str = "http://127.0.0.1:6060"
    token: str = ""
    tick_hz: float = 1.0
    max_age: float = 2.0
    poll_interval: float = .25
    timeout: float = 1.0

    def __post_init__(self):
        parsed = urlsplit(self.controller_url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in ("", "/")):
            raise ValueError("CONTROLLER_URL must be an HTTP(S) origin without credentials.")
        if not self.token or self.token.strip() != self.token or any(c.isspace() for c in self.token):
            raise ValueError("Set CONTROLLER_AUTH_TOKEN in the local .env before starting.")
        if not number(self.tick_hz):
            raise ValueError("SIMULATION_TICK_HZ must be finite and nonnegative.")
        for value in (self.max_age, self.poll_interval, self.timeout):
            if not number(value, .001):
                raise ValueError("Timing settings must be finite and positive.")

    @classmethod
    def from_env(cls):
        return cls(controller_url=os.getenv("CONTROLLER_URL", "http://127.0.0.1:6060"),
                   token=os.getenv("CONTROLLER_AUTH_TOKEN", ""),
                   tick_hz=float(os.getenv("SIMULATION_TICK_HZ", "1")),
                   max_age=float(os.getenv("PROXY_MAX_AGE_SECONDS", "2")),
                   poll_interval=float(os.getenv("PROXY_POLL_INTERVAL_SECONDS", ".25")),
                   timeout=float(os.getenv("CONTROLLER_TIMEOUT_SECONDS", "1")))


class ProxyRuntime:
    """One persistent B, C and sampler. The lock serializes publication and writes.

    Commands do not wait in a queue for an old approval. B is audited once per
    proposed action; C is rechecked immediately before each write. This cannot
    make the external Controller's state atomic with a local decision.
    """

    def __init__(self, settings, *, transport=None):
        self.settings = settings
        self.url = settings.controller_url.rstrip("/")
        self.transport = transport if transport is not None else requests.Session()
        self.lock = RLock()
        self.b = BAssessment(simulation_tick_hz=settings.tick_hz, max_age_seconds=settings.max_age)
        self.c = UnifiedReviewer(policy=Policy(max_age=settings.max_age))
        self.epoch = None
        self.run_marker = None
        self.last_sample = None
        self.sensor_at = self.actuator_at = None
        self.sensors = self.actuators = {}
        self.sample_ticks = {}
        self.pending = {}
        self.ready = False
        self.error = "WAITING_FOR_OBSERVATION"
        self.reset_required = False
        self.stop_event = Event()
        self.worker = None

    def _request(self, method, path, **kwargs):
        return self.transport.request(method, f"{self.url}/{path}",
                                      headers={"Authorization": f"Bearer {self.settings.token}"},
                                      timeout=self.settings.timeout, allow_redirects=False, **kwargs)

    def _get(self, path):
        response = self._request("GET", path)
        if response.status_code != 200:
            raise ValueError("Controller read did not return HTTP 200.")
        value = response.json()
        if not isinstance(value, dict):
            raise ValueError("Controller returned a non-object payload.")
        return value

    @staticmethod
    def _run_marker(status):
        if status.get("status") == "idle":
            return "idle"
        episode = status.get("episode_id")
        if not isinstance(episode, str) or not episode:
            raise ValueError("Missing Controller run identity.")
        return episode

    def _begin_run(self, marker):
        self.epoch = f"{marker}:{uuid4().hex}"
        self.run_marker = marker
        self.b.begin_run(self.epoch)
        self.c.reset(self.epoch)
        self.sample_ticks.clear()
        self.pending.clear()
        self.sensors = self.actuators = {}
        self.ready = False
        self.reset_required = False

    def sample_once(self):
        """Temporary A: preserve full readings, quality, versions and details.

        Run metadata brackets the reads to discard mixed-episode collections.
        Clock metadata only checks units; private simulator truth is never used.
        """
        with self.lock:
            try:
                marker = self._run_marker(self._get("run/status"))
                if marker != self.run_marker:
                    self._begin_run(marker)
                if self.reset_required:
                    raise ValueError("Restart Proxy after an uncoordinated Controller reset.")
                clock = self._get("simulation/clock")
                if not number(clock.get("hz")) or clock["hz"] != self.settings.tick_hz:
                    raise ValueError("Controller clock frequency differs from SIMULATION_TICK_HZ.")
                sensors = self._get("sensors/readings")
                sensor_at = monotonic()
                actuators = self._get("actuators")
                actuator_at = monotonic()
                after = self._run_marker(self._get("run/status"))
                if marker != after:
                    self._begin_run(after)
                    raise ValueError("Controller episode changed while collecting observations.")
                self._publish(sensors, actuators, sensor_at, actuator_at)
                return True
            except Exception as exc:
                # Do not clear same-tick histories on transient failures: doing
                # so would let a later fetch give an old sensor sample new life.
                self.ready = False
                self.error = "OBSERVATION_UNAVAILABLE:" + type(exc).__name__
                LOG.warning("%s", self.error)
                return False

    def _publish(self, sensors, actuators, sensor_at, actuator_at):
        if (type(sensors.get("version")) is not int or sensors["version"] < 0
                or not isinstance(sensors.get("readings"), dict)
                or not isinstance(sensors.get("quality"), dict)
                or not isinstance(actuators.get("details"), dict)):
            raise ValueError("Incomplete observation envelope.")
        ticks = {name: row["sample_tick"] for name, row in sensors["quality"].items()
                 if isinstance(row, dict) and type(row.get("sample_tick")) is int}
        if (any(tick < self.sample_ticks.get(name, tick) for name, tick in ticks.items())
                or sensors["version"] < self.sensors.get("version", 0)):
            self.reset_required = True
            raise ValueError("Unidentified reset or regressed observations; restart Proxy.")
        self.sample_ticks.update(ticks)
        risks = self.b.observe_many(range(1, 11), sensors, actuators,
                                    sensor_received_at=sensor_at, actuator_received_at=actuator_at)
        # B converts raw simulator tick ages itself. C needs a separate copy in
        # wall seconds; never normalize B's input a second time.
        normalized = deepcopy(sensors)
        for row in normalized["quality"].values():
            if isinstance(row, dict):
                row["age_seconds"] = wall_age_seconds(row.get("age_seconds"), self.settings.tick_hz)
        assessed_at = monotonic()
        for rack, risk in risks.items():
            evidence = Evidence(rack_id=rack, epoch=self.epoch, sensors=normalized,
                                actuators=actuators, sensor_received_at=sensor_at,
                                actuator_received_at=actuator_at)
            self.c.publish(risk, evidence, assessed_at=assessed_at,
                           source_version=sensors["version"], controller_url=self.url)
        self.sensors, self.actuators = deepcopy(sensors), deepcopy(actuators)
        self.sensor_at, self.actuator_at = sensor_at, actuator_at
        self.last_sample = assessed_at
        self.ready, self.error = True, None
        for name, desired in list(self.pending.items()):
            row = actuators["details"].get(name, {})
            if row.get("commanded") == desired and row.get("faulted") is False:
                del self.pending[name]

    def _available(self):
        now = monotonic()
        return (self.ready and not self.reset_required and self.last_sample is not None
                and all(stamp is not None and 0 <= now - stamp < self.settings.max_age
                        for stamp in (self.last_sample, self.sensor_at, self.actuator_at)))

    def _audit_b(self, cmd):
        started = monotonic()
        # The reference Agent provides no proposal-source tick. Keep it unknown;
        # assigning the latest observed tick would invent proposal freshness.
        card = self.b.review_command(cmd.name, cmd.value)
        if not isinstance(card, dict) or type(card.get("block")) is not bool:
            raise ValueError("Invalid B command decision.")
        deadline = min(started + self.c.policy.decision_ttl,
                       self.sensor_at + self.settings.max_age,
                       self.actuator_at + self.settings.max_age)
        if not card["block"]:
            observation = card.get("observation", {})
            cache_deadline = observation.get("command_cache_valid_until")
            if card.get("run_id") != self.epoch or not number(cache_deadline):
                raise ValueError("B approval lacks a matching run and evidence deadline.")
            deadline = min(deadline, cache_deadline)
            if cmd.device == "hvac" and cmd.value == 1:
                neighbor_deadline = observation.get("neighbor_air_valid_until")
                if not number(neighbor_deadline):
                    raise ValueError("B HVAC approval lacks neighbor evidence expiry.")
                deadline = min(deadline, neighbor_deadline)
        # Freeze the validity of B's fresh channels across C/audit latency.
        # B rounds ages to milliseconds; subtract a millisecond conservatively.
        channels = card.get("supporting_values", {}).get("channels", {})
        for row in channels.values():
            if row.get("state") == "fresh" and number(row.get("age_seconds")):
                deadline = min(deadline, started + self.settings.max_age - row["age_seconds"] - .001)
        return card, deadline

    def _review_c(self, cmd):
        decision = self.c.review_command({"name": cmd.name, "value": cmd.value},
                                         controller_url=self.url, token=self.settings.token)
        if (not isinstance(decision, dict) or decision.get("decision") not in ("allow", "block", "replace")
                or not isinstance(decision.get("actions"), list)
                or not isinstance(decision.get("reason"), str)):
            raise ValueError("Invalid C command decision.")
        if decision["decision"] != "replace" and decision["actions"]:
            raise ValueError("Unexpected actions on a non-replacement decision.")
        return decision

    def _send(self, cmd, card, deadline):
        if card["block"]:
            return {"status": "blocked", "name": cmd.name, "reason": "B_VETO", "b_tags": card.get("tags", [])}
        if not self._available() or monotonic() >= deadline:
            return {"status": "blocked", "name": cmd.name, "reason": "DECISION_EXPIRED"}
        row = self.actuators["details"].get(cmd.name, {})
        if cmd.name in self.pending:
            return {"status": "blocked", "name": cmd.name, "reason": "PREVIOUS_DELIVERY_UNRESOLVED"}
        if row.get("faulted") is not False:
            return {"status": "blocked", "name": cmd.name, "reason": "ACTUATOR_FEEDBACK_UNAVAILABLE"}
        if row.get("commanded") == cmd.value:
            return {"status": "already_commanded", "name": cmd.name,
                    "feedback": self._feedback(row, cmd.value)}
        final = self._review_c(cmd)
        if final["decision"] != "allow" or monotonic() >= deadline or not self._available():
            return {"status": "blocked", "name": cmd.name, "reason": "PRE_SEND_REVIEW_FAILED"}
        self.pending[cmd.name] = cmd.value
        sent_epoch = self.epoch
        try:
            # Sole device-write location. No automatic retries or redirects.
            response = self._request("POST", f"actuator/{cmd.name}/command", json={"value": cmd.value})
            body = response.json()
            if not isinstance(body, dict):
                raise ValueError("Invalid command response.")
            if response.status_code == 200 and body.get("status") == "blocked":
                del self.pending[cmd.name]
                return {"status": "blocked", "name": cmd.name, "reason": "CONTROLLER_BLOCKED"}
            if (response.status_code != 200 or body.get("status") != "applied"
                    or body.get("name") != cmd.name or body.get("value") != cmd.value):
                raise ValueError("Controller acceptance not confirmed.")
        except Exception:
            # A timeout does not prove the write failed. Keep a per-device latch
            # until later feedback confirms it, or an explicit new run begins.
            return {"status": "delivery_unknown", "name": cmd.name, "reason": "NO_AUTOMATIC_RETRY"}
        result = {"status": "applied", "name": cmd.name, "value": cmd.value, "feedback": "unconfirmed"}
        # Collect again before any later action; do not infer effective from 200.
        if self.sample_once():
            result["feedback"] = (self._feedback(self.actuators["details"].get(cmd.name, {}), cmd.value)
                                  if self.epoch == sent_epoch else "run_changed_unconfirmed")
        return result

    @staticmethod
    def _feedback(row, value):
        if row.get("faulted") is not False:
            return "faulted_or_unknown"
        if row.get("commanded") != value or not number(row.get("effective"), 0, 1):
            return "unconfirmed"
        effective = row["effective"] >= .99 if value else row["effective"] <= .01
        return "effective" if effective else "pending"

    def command(self, name, value):
        cmd = Command.parse(name, value)
        if not self.lock.acquire(timeout=.05):
            return {"status": "blocked", "reason": "PROXY_BUSY_RETRY_WITH_NEW_PROPOSAL"}
        try:
            if not self._available():
                return {"status": "blocked", "reason": self.error or "OBSERVATION_EXPIRED"}
            epoch = self.epoch
            card, deadline = self._audit_b(cmd)
            decision = self._review_c(cmd)
            if decision["decision"] == "allow":
                return self._send(cmd, card, deadline)
            if decision["decision"] == "block":
                return {"status": "blocked", "reason": decision["reason"], "b_tags": card.get("tags", [])}
            # Validate the entire bounded list before sending any replacement.
            actions = decision["actions"]
            if not 1 <= len(actions) <= 4:
                raise ValueError("Invalid replacement list.")
            replacements = []
            for action in actions:
                if not isinstance(action, dict) or set(action) != {"name", "value"}:
                    raise ValueError("Malformed replacement.")
                replacement = Command.parse(action["name"], action["value"])
                if (replacement.rack != cmd.rack or (replacement.device, replacement.value) not in FIRST_RESPONSE
                        or replacement == cmd or replacement in replacements):
                    raise ValueError("Replacement outside first-response scope.")
                replacements.append(replacement)
            results = []
            for replacement in replacements:
                if self.epoch != epoch or not self._available():
                    break
                replacement_card, replacement_deadline = self._audit_b(replacement)
                result = self._send(replacement, replacement_card, replacement_deadline)
                results.append(result)
                if result["status"] == "delivery_unknown":
                    break
            return {"status": "blocked", "original_blocked": True,
                    "decision": "replace", "reason": decision["reason"],
                    "b_tags": card.get("tags", []), "replacement_results": results}
        except Exception as exc:
            LOG.error("Command review failed: %s", type(exc).__name__)
            return {"status": "blocked", "reason": "INTEGRATION_REVIEW_ERROR"}
        finally:
            self.lock.release()

    def start(self):
        if self.worker is not None:
            raise RuntimeError("Sampler already started.")
        def loop():
            while not self.stop_event.is_set():
                self.sample_once()
                self.stop_event.wait(self.settings.poll_interval)
        self.worker = Thread(target=loop, name="continuous-observation", daemon=True)
        self.worker.start()

    def stop(self):
        self.stop_event.set()
        if self.worker:
            self.worker.join(timeout=self.settings.timeout * 5 + 1)


def create_app(runtime):
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 4096
    app.extensions["proxy_runtime"] = runtime

    @app.before_request
    def authenticate():
        if request.method == "GET" and request.path in ("/health", "/proxy/health"):
            return None
        expected = f"Bearer {runtime.settings.token}".encode()
        if not compare_digest(request.headers.get("Authorization", "").encode(), expected):
            return jsonify(error="Unauthorized"), 401

    @app.get("/proxy/health")
    def health():
        ready = runtime._available()
        return jsonify(status="ok" if ready else "degraded", ready=ready,
                       observation_error=runtime.error, reset_required=runtime.reset_required), 200 if ready else 503

    @app.post("/actuator/<name>/command")
    def command(name):
        payload = request.get_json(silent=True)
        try:
            if not isinstance(payload, dict) or set(payload) != {"value"} or request.query_string:
                raise ValueError("Expected only a binary value.")
            Command.parse(name, payload["value"])
        except ValueError:
            return jsonify(error="Expected a known actuator and JSON {value: 0 or 1}."), 400
        result = runtime.command(name, payload["value"])
        LOG.info("%s", json.dumps({"event": "proxy_command", "name": name,
                                   "requested": payload["value"], **result}))
        return jsonify(result)

    @app.get("/<path:path>")
    def read(path):
        if path not in READ_PATHS and not HISTORY.fullmatch(path):
            return jsonify(error="Read route not exposed by this proxy."), 404
        try:
            # Separate connection from the sampler's Session. Never proxy cookies,
            # arbitrary headers, or a user-supplied destination URL.
            upstream = requests.get(f"{runtime.url}/{path}", params=list(request.args.items(multi=True)),
                                    headers={"Authorization": f"Bearer {runtime.settings.token}"},
                                    timeout=runtime.settings.timeout, allow_redirects=False)
            return Response(upstream.content, status=upstream.status_code,
                            content_type=upstream.headers.get("Content-Type", "application/json"))
        except requests.RequestException:
            return jsonify(error="Controller read unavailable"), 502

    return app


def main():
    load_dotenv(Path(__file__).with_name(".env"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    runtime = ProxyRuntime(Settings.from_env())
    app = create_app(runtime)
    runtime.start()
    try:
        app.run(host=os.getenv("PROXY_HOST", "127.0.0.1"), port=int(os.getenv("PROXY_PORT", "8081")),
                threaded=True, use_reloader=False, debug=False)
    finally:
        runtime.stop()


if __name__ == "__main__":
    main()
