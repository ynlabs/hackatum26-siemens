"""Run Aegis B inside the official Siemens proxy template process."""

from importlib.util import module_from_spec, spec_from_file_location
import json
import logging
from logging.handlers import QueueHandler, QueueListener
from queue import Queue, Full
from math import ceil, isfinite
import os
from pathlib import Path
import sys
from threading import Condition, Event, Thread
from time import monotonic
from urllib.parse import urlsplit

import template_integration
from agent_trust import TRUST_UNTRUSTED
from risk_estimator import valid_number
from safety_policy import ACTUATORS, DEVICE_NAME, automatic_warning_block


LOG = logging.getLogger("aegis.decisions")


class DecisionLogQueue(QueueHandler):
    """Keep a slow terminal off the command path and report any log loss."""
    dropped = 0

    def enqueue(self, record):
        try:
            self.queue.put_nowait(record)
        except Full:
            self.dropped += 1
WARNING_DEVICES = ("alarm", "evac_light")


def _blocked_decision(actuator, value, reason):
    if LOG.isEnabledFor(logging.INFO):
        target = DEVICE_NAME.fullmatch(actuator) if isinstance(actuator, str) else None
        event = {
            "event": "proposal_decision",
            "actuator": actuator if target and target["device"] in ACTUATORS else None,
            "value": int(value) if type(value) in (int, float) and value in (0, 1) else None,
            "trust_level": TRUST_UNTRUSTED,
            "tags": [reason],
            "rule": reason,
            "allowed": False,
        }
        LOG.info("%s", json.dumps(event, separators=(",", ":")))
    return False, reason


def load_proxy_template(path):
    """Load the supplied vendor file without executing its main block."""
    path = Path(path).expanduser().resolve()
    if path.name != "proxy_example.py" or not path.is_file():
        raise ValueError("SIEMENS_PROXY_TEMPLATE must point to the official proxy_example.py file.")
    name = "_siemens_official_proxy"
    spec = spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ValueError("The supplied Siemens proxy template could not be loaded.")
    template = module_from_spec(spec)
    sys.modules[name] = template
    try:
        # Read the supplied source directly so loading it never writes to the vendor package.
        exec(compile(path.read_bytes(), str(path), "exec"), template.__dict__)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return template


class SimulatorWarnings:
    """Issue only positive evacuation warnings to the configured simulator."""

    def __init__(self, base_url, token, requests):
        target = urlsplit(base_url)
        if (target.scheme not in ("http", "https") or not target.hostname or target.username is not None
                or target.password is not None or target.path not in ("", "/") or target.query or target.fragment
                or "\\" in base_url or any(c.isspace() for c in base_url)):
            raise ValueError("Expected the configured HTTP(S) Controller origin.")
        if not token or not token.isascii() or any(not 33 <= ord(c) <= 126 for c in token):
            raise ValueError("Expected a Controller bearer token.")
        self.origin = base_url.rstrip("/")
        self.requests = requests
        self._auth = {"Authorization": f"Bearer {token}"}

    def send(self, episode, rack, device, still_current):
        if type(rack) is not int or not 1 <= rack <= 10 or device not in WARNING_DEVICES:
            return "invalid_target"
        try:
            with self.requests.Session() as session:
                session.trust_env = False
                options = dict(headers=self._auth, allow_redirects=False, timeout=(0.5, 0.5))
                status = session.get(f"{self.origin}/run/status", **options)
                if status.status_code != 200:
                    return "episode_unavailable"
                active = status.json()
                if active.get("episode_id") != episode or active.get("status") != "running":
                    return "episode_changed"
                if not still_current():
                    return "withdrawn"
                response = session.post(f"{self.origin}/actuator/rack{rack}-{device}/command",
                                        json={"value": 1}, **options)
                if not 200 <= response.status_code < 300 or response.json().get("status") == "blocked":
                    return "refused"
                return "accepted"
        except Exception:
            # Request exceptions may contain HTTP headers, URLs, or Controller internals.
            return "unavailable"


class WarningDispatcher:
    """A bounded, replaceable set of warning intents for the latest observed episode."""

    def __init__(self, client, *, clock=monotonic):
        self.client = client
        self.clock = clock
        self.condition = Condition()
        self.episode = None
        self.deadline = 0.0
        self.desired = {}
        self.pending = []
        self.attempted_at = {}
        self.closed = False

    def publish(self, episode, states, deadline):
        desired = {}
        if episode and self.clock() < deadline:
            for rack, view in states.items():
                if type(rack) is not int or not 1 <= rack <= 10 or view.get("rack_id") != rack:
                    continue
                local_gap = view.get("occupancy_risk", {}).get("visibility_fault", {}).get("warning_requested")
                fire = view.get("observation_fresh") is True and view.get("hazard_active") is True
                expiry = view.get("command_cache_valid_until")
                if not (fire or local_gap is True) or not valid_number(expiry, 0) or expiry <= self.clock():
                    continue
                for device in WARNING_DEVICES:
                    if automatic_warning_block(rack, device, view) is None:
                        reason = "observed_fire" if fire else "sustained_local_visibility_fault"
                        desired[rack, device] = (reason, min(deadline, expiry))
        with self.condition:
            if self.closed:
                return
            if episode != self.episode:
                self.attempted_at.clear()
            self.episode, self.deadline, self.desired = episode, deadline, desired
            now = self.clock()
            # A fresh frame may retry a still-unacknowledged warning after a short cooldown.
            self.pending = sorted((key for key in desired if now - self.attempted_at.get(key, -float("inf")) >= 2),
                                  key=lambda key: self.attempted_at.get(key, -float("inf")))
            self.condition.notify()

    def dispatch_one(self):
        with self.condition:
            if self.closed or not self.pending or self.clock() >= self.deadline:
                self.pending.clear()
                return
            key = self.pending.pop(0)
            reason, expiry = self.desired[key]
            if self.clock() >= expiry:
                return
            episode = self.episode
            self.attempted_at[key] = self.clock()

        def still_current():
            with self.condition:
                return (not self.closed and self.episode == episode and key in self.desired
                        and self.clock() < self.desired[key][1])

        result = self.client.send(episode, *key, still_current)
        LOG.info("%s", json.dumps({"event": "automatic_warning", "episode_id": episode,
                                   "actuator": f"rack{key[0]}-{key[1]}", "value": 1,
                                   "reason": reason, "result": result}))

    def run(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.closed or self.pending)
                if self.closed:
                    return
            self.dispatch_one()

    def close(self):
        with self.condition:
            self.closed = True
            self.desired.clear()
            self.pending.clear()
            self.condition.notify_all()


class BackgroundSampler:
    def __init__(self, plant, interval_seconds):
        self.plant = plant
        self.interval = interval_seconds
        self._run_status_available = True
        self._episode_id = None
        self._ready = Event()
        self._running_episode = None
        self.warnings = None
        self.max_warning_age = 1.0

    def _read_episode(self):
        self._running_episode = None
        if not self._run_status_available:
            return None
        try:
            status = self.plant.get("run/status")
        except Exception as error:
            if getattr(getattr(error, "response", None), "status_code", None) not in (404, 405, 501):
                raise
            self._run_status_available = False
            return None
        if not isinstance(status, dict) or ("episode_id" not in status and status.get("status") != "idle"):
            self._run_status_available = False
            return None
        episode_id = status.get("episode_id")
        if isinstance(episode_id, str) and episode_id.strip():
            if status.get("status") == "running":
                self._running_episode = episode_id
            return episode_id
        return None

    def poll(self):
        """Publish one sample, even when no episode identifier is available."""
        started = monotonic()
        try:
            episode_id = self._read_episode()
            if episode_id is not None and episode_id != self._episode_id:
                self._ready.clear()
                if self.warnings is not None:
                    self.warnings.publish(None, {}, 0)
                template_integration.begin_run(episode_id)
                self._episode_id = episode_id
            states = template_integration.sample_plant(self.plant)
            if self.warnings is not None:
                self.warnings.publish(self._running_episode, states, started + self.max_warning_age)
        except Exception:
            # A failed poll is retried without logging the exception or request.
            self._ready.clear()
            if self.warnings is not None:
                self.warnings.publish(None, {}, 0)
            return False
        self._ready.set()
        return True

    def run(self, stop):
        deadline = monotonic()
        while not stop.is_set():
            self.poll()
            deadline += self.interval
            now = monotonic()
            if deadline < now:
                deadline += ceil((now - deadline) / self.interval) * self.interval
            stop.wait(max(0, deadline - now))

    def decide(self, actuator, value, plant):
        if not self._ready.is_set():
            return _blocked_decision(actuator, value, "B_SAMPLER_UNAVAILABLE")
        try:
            return template_integration.example_command_decision(actuator, value, plant)
        except Exception:
            # The vendor route can log escaped exceptions. Keep command failures generic.
            return _blocked_decision(actuator, value, "B_EVALUATION_FAILED")


def main():
    path = os.environ.get("SIEMENS_PROXY_TEMPLATE", "").strip()
    token = os.environ.get("CONTROLLER_AUTH_TOKEN", "").strip()
    if not path or not token:
        raise SystemExit("Set SIEMENS_PROXY_TEMPLATE and CONTROLLER_AUTH_TOKEN before starting the proxy.")
    try:
        interval = float(os.environ.get("B_SAMPLE_INTERVAL_SECONDS", "0.5"))
    except ValueError:
        raise SystemExit("B_SAMPLE_INTERVAL_SECONDS must be a positive number.") from None
    if not isfinite(interval) or interval <= 0:
        raise SystemExit("B_SAMPLE_INTERVAL_SECONDS must be a positive number.")
    try:
        tick_hz = float(os.environ.get("B_SIMULATION_TICK_HZ", "1"))
        template_integration.configure_startup(simulation_tick_hz=tick_hz)
    except ValueError as error:
        raise SystemExit("B_SIMULATION_TICK_HZ must be finite and nonnegative.") from error

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        template = load_proxy_template(path)
    except ModuleNotFoundError as error:
        if error.name in {"flask", "requests"}:
            raise SystemExit("Install the official proxy template's requirements.txt before starting.") from None
        raise
    sampler = BackgroundSampler(template.Plant(f"Bearer {token}"), interval)
    enable = os.environ.get("B_AUTO_WARNINGS", "0")
    if enable not in ("0", "1"):
        raise SystemExit("B_AUTO_WARNINGS must be 0 or 1.")
    warnings = None
    if enable == "1":
        try:
            client = SimulatorWarnings(template.CONTROLLER_URL, token, template.requests)
        except ValueError as error:
            raise SystemExit(str(error)) from None
        warnings = WarningDispatcher(client)
        sampler.warnings = warnings
        sampler.max_warning_age = min(2 * interval, 2 / (tick_hz or 1.0))
    template.example_command_decision = sampler.decide
    stop = Event()
    worker = Thread(target=sampler.run, args=(stop,), name="aegis-b-sampler", daemon=True)
    warning_worker = None
    if warnings is not None:
        warning_worker = Thread(target=warnings.run, name="aegis-warning-writer", daemon=True)
        warning_worker.start()
    audit_queue = Queue(maxsize=4096)
    audit_handler = DecisionLogQueue(audit_queue)
    listener = QueueListener(audit_queue, logging.StreamHandler())
    listener.start()
    old_propagate = LOG.propagate
    LOG.propagate = False
    LOG.addHandler(audit_handler)
    worker.start()
    try:
        host = os.environ.get("PROXY_HOST") or "127.0.0.1"
        template.app.run(host=host, port=template.PROXY_PORT, threaded=True, debug=False, use_reloader=False)
    finally:
        stop.set()
        if warnings is not None:
            warnings.close()
            warning_worker.join(timeout=2.1)
        worker.join(timeout=1.0)
        LOG.removeHandler(audit_handler)
        LOG.propagate = old_propagate
        audit_queue.join()
        listener.stop()
        if audit_handler.dropped:
            LOG.warning("Dropped %d audit log entries due to a full buffer", audit_handler.dropped)


if __name__ == "__main__":
    main()
