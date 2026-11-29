"""Single-process A -> B -> C proxy, based on Siemens' proxy_example.py.

Run: python proxy_app.py. Importing this file starts no threads or HTTP calls.
The Proxy schedules A's collector and observation service synchronously. A's
standalone background worker must not also be started in this process.
"""

from copy import deepcopy
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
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
from flask import Flask, Response, jsonify, render_template, request
import requests

from a_continuous_observation.collector import collect
from a_continuous_observation.observation_service import ObservationService
from b_risk import BAssessment
from b_risk.proposal_policy import command_allowed
from b_risk.risk_estimator import wall_age_seconds
from c_safety_decision import Command, Evidence, Policy
from c_safety_decision.kernel import number
from c_safety_decision.reviewer import FIRST_RESPONSE, UnifiedReviewer
from proxy_audit import AuditWriteError, JsonlAudit
from decision_dashboard import DecisionFeed
from response_monitor import SuppressionMonitor

LOG = logging.getLogger("team_proxy")
AUDIT_REQUEST = ContextVar("proxy_audit_request", default=None)
COMMAND_SOURCE = ContextVar("proxy_command_source", default="agent")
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
    auto_response: bool = True
    isolation_timeout: float = 10.0

    def __post_init__(self):
        if type(self.auto_response) is not bool:
            raise ValueError("auto_response must be a boolean.")
        parsed = urlsplit(self.controller_url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in ("", "/")):
            raise ValueError("CONTROLLER_URL must be an HTTP(S) origin without credentials.")
        if not self.token or self.token.strip() != self.token or any(c.isspace() for c in self.token):
            raise ValueError("Set CONTROLLER_AUTH_TOKEN in the local .env before starting.")
        if not number(self.tick_hz):
            raise ValueError("SIMULATION_TICK_HZ must be finite and nonnegative.")
        for value in (self.max_age, self.poll_interval, self.timeout, self.isolation_timeout):
            if not number(value, .001):
                raise ValueError("Timing settings must be finite and positive.")

    @classmethod
    def from_env(cls):
        automatic = os.getenv("PROXY_AUTO_RESPONSE", "1")
        if automatic not in ("0", "1"):
            raise ValueError("PROXY_AUTO_RESPONSE must be 0 or 1.")
        return cls(controller_url=os.getenv("CONTROLLER_URL", "http://127.0.0.1:6060"),
                   token=os.getenv("CONTROLLER_AUTH_TOKEN", ""),
                   tick_hz=float(os.getenv("SIMULATION_TICK_HZ", "1")),
                   max_age=float(os.getenv("PROXY_MAX_AGE_SECONDS", "2")),
                   poll_interval=float(os.getenv("PROXY_POLL_INTERVAL_SECONDS", ".25")),
                   timeout=float(os.getenv("CONTROLLER_TIMEOUT_SECONDS", "1")),
                   isolation_timeout=float(os.getenv("PROXY_ISOLATION_TIMEOUT_SECONDS", "10")),
                   auto_response=automatic == "1")


class ProxyRuntime:
    """One persistent A, B, C and scheduler. Serialize publication and writes.

    Commands do not wait in a queue for an old approval. B is audited once per
    proposed action; C is rechecked immediately before each write. This cannot
    make the external Controller's state atomic with a local decision.
    """

    def __init__(self, settings, *, transport=None, audit=None):
        self.settings = settings
        self.process_id = uuid4().hex
        self.audit = audit if audit is not None else self._console_audit
        self.url = settings.controller_url.rstrip("/")
        self.transport = transport if transport is not None else requests.Session()
        self.lock = RLock()
        # Only Proxy.start() owns a polling thread. A provides collection,
        # cleaning, deduplicated history and complete frames via ingest().
        self.a = ObservationService(self.url, settings.token, max_age_seconds=settings.max_age)
        self.b = BAssessment(simulation_tick_hz=settings.tick_hz, max_age_seconds=settings.max_age)
        self.c = UnifiedReviewer(policy=Policy(max_age=settings.max_age), audit=self._audit_c)
        self.epoch = None
        self.run_marker = None
        self.run_status = None
        self.risks = {}
        self.evacuation_epoch = None
        self.response_attempts = {}
        self.response_monitor = SuppressionMonitor(timeout_seconds=settings.isolation_timeout)
        self.response_proposals = {}
        self.response_results = {}
        self.response_audit_state = {}
        self.response_audit_error = None
        self.response_evaluated_at = self.response_evaluated_version = None
        self.last_sample = None
        self.sensor_at = self.actuator_at = None
        self.sensors = self.actuators = {}
        self.sample_ticks = {}
        self.last_sensor_version = None
        self.pending = {}
        self.ready = False
        self.error = "WAITING_FOR_OBSERVATION"
        self.reset_required = False
        self.stop_event = Event()
        self.worker = None

    @staticmethod
    def _console_audit(event):
        LOG.info("%s", json.dumps(event, ensure_ascii=False, allow_nan=False))

    def _emit(self, event):
        record = {**event, "schema_version": 1, "process_id": self.process_id,
                  "source": COMMAND_SOURCE.get(),
                  "event_id": uuid4().hex, "request_id": AUDIT_REQUEST.get(),
                  "logged_at": datetime.now(timezone.utc).isoformat(),
                  "monotonic_at": monotonic()}
        try:
            self.audit(UnifiedReviewer._redact(record, self.settings.token))
        except Exception:
            # Do not include exception text: a transport or sink may include secrets.
            raise AuditWriteError("Audit record could not be saved.") from None

    def _audit_c(self, event):
        self._emit({**event, "episode_id": self.run_marker})

    def _observation_record(self):
        # Called under the runtime lock BEFORE _send can refresh the evidence.
        # Snapshot timestamp is the Controller envelope time; individual sensor
        # sampling information remains in quality.sample_tick/age_seconds.
        return {"epoch": self.epoch, "source_version": self.sensors.get("version"),
                "sensor_received_monotonic": self.sensor_at,
                "actuator_received_monotonic": self.actuator_at,
                "sensor_age_unit": "simulation_ticks",
                "simulation_tick_hz": self.settings.tick_hz,
                "sensors": deepcopy(self.sensors), "actuators": deepcopy(self.actuators)}

    def _request(self, method, path, **kwargs):
        return self.transport.request(method, f"{self.url}/{path}",
                                      headers={"Authorization": f"Bearer {self.settings.token}"},
                                      timeout=self.settings.timeout, allow_redirects=False, **kwargs)

    def _get_with_receipt(self, path):
        response = self._request("GET", path)
        received_at = monotonic()
        if response.status_code != 200:
            raise ValueError("Controller read did not return HTTP 200.")
        value = response.json()
        if not isinstance(value, dict):
            raise ValueError("Controller returned a non-object payload.")
        return value, received_at

    def _get(self, path):
        return self._get_with_receipt(path)[0]

    def _fetch_observation(self, base_url, token, path):
        """Give A the configured timeout, no-redirect transport and receipt time."""
        if (base_url != self.url or token != self.settings.token
                or path not in ("sensors/readings", "actuators")):
            raise ValueError("Unexpected A collection source.")
        return self._get_with_receipt(path)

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
        self.run_status = None
        self.risks.clear()
        self.evacuation_epoch = None
        self.response_attempts.clear()
        self.response_monitor.reset()
        self.response_proposals.clear()
        self.response_results.clear()
        self.response_audit_state.clear()
        self.response_audit_error = None
        self.response_evaluated_at = self.response_evaluated_version = None
        self.a.reset(self.epoch)
        self.b.begin_run(self.epoch)
        self.c.reset(self.epoch)
        self.sample_ticks.clear()
        self.last_sensor_version = None
        self.pending.clear()
        self.sensors = self.actuators = {}
        self.ready = False
        self.reset_required = False

    def sample_once(self):
        """A collection -> A cleaning/history -> B risk -> matching C evidence.

        Run metadata brackets the reads to discard mixed-episode collections.
        Clock metadata only checks units; private simulator truth is never used.
        """
        with self.lock:
            try:
                before_status = self._get("run/status")
                marker = self._run_marker(before_status)
                if marker != self.run_marker:
                    self._begin_run(marker)
                if self.reset_required:
                    raise ValueError("Restart Proxy after an uncoordinated Controller reset.")
                clock = self._get("simulation/clock")
                if not number(clock.get("hz")) or clock["hz"] != self.settings.tick_hz:
                    raise ValueError("Controller clock frequency differs from SIMULATION_TICK_HZ.")
                capture = collect(self.url, self.settings.token, fetch=self._fetch_observation)
                after_status = self._get("run/status")
                after = self._run_marker(after_status)
                if marker != after:
                    self._begin_run(after)
                    raise ValueError("Controller episode changed while collecting observations.")
                # Check raw progress before A updates its history. Unknown
                # regressions must not silently acquire a fresh run identity.
                self._check_progress(capture["sensor_snapshot"])
                self.a.ingest(capture)
                run_id, frame = self.a.latest_frame()
                if run_id != self.epoch or frame["rack_ids"] != tuple(range(1, 11)):
                    raise ValueError("A frame belongs to a different run or incomplete rack set.")
                if frame["actuator_received_at"] is None:
                    raise ValueError("A has only partial observations; device feedback is unavailable.")
                self._publish(frame["sensor_snapshot"], frame["actuator_snapshot"],
                              frame["sensor_received_at"], frame["actuator_received_at"])
                self.run_status = after_status.get("status")
                self.response_monitor.update(self.risks, self.actuators, now=monotonic(),
                                             available=self._available())
                return True
            except Exception as exc:
                # Do not clear same-tick histories on transient failures: doing
                # so would let a later fetch give an old sensor sample new life.
                self.ready = False
                self.error = "OBSERVATION_UNAVAILABLE:" + type(exc).__name__
                LOG.warning("%s", self.error)
                return False

    def _check_progress(self, sensors):
        if (type(sensors.get("version")) is not int or sensors["version"] < 0
                or not isinstance(sensors.get("readings"), dict)
                or not isinstance(sensors.get("quality"), dict)):
            raise ValueError("Incomplete observation envelope.")
        ticks = {name: row["sample_tick"] for name, row in sensors["quality"].items()
                 if isinstance(row, dict) and type(row.get("sample_tick")) is int}
        if (any(tick < self.sample_ticks.get(name, tick) for name, tick in ticks.items())
                or (self.last_sensor_version is not None and sensors["version"] < self.last_sensor_version)):
            self.reset_required = True
            raise ValueError("Unidentified reset or regressed observations; restart Proxy.")
        self.sample_ticks.update(ticks)
        # Include partial frames: A may have seen newer sensors even when the
        # missing actuator response prevented publication to B/C.
        self.last_sensor_version = sensors["version"]

    def _publish(self, sensors, actuators, sensor_at, actuator_at):
        """B and C receive the same cleaned A frame with original receipt times."""
        now = monotonic()
        if (not isinstance(actuators.get("details"), dict)
                or any(not number(stamp) or not 0 <= now - stamp < self.settings.max_age
                       for stamp in (sensor_at, actuator_at))):
            raise ValueError("Missing or expired A receipt times.")
        risks = self.b.observe_many(range(1, 11), sensors, actuators,
                                    sensor_received_at=sensor_at, actuator_received_at=actuator_at)
        # A retains raw simulator tick ages; B converts them itself. C needs a copy in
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
        self.risks = deepcopy(risks)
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
        card = self.b.review_command(cmd.name, cmd.value, proposal_origin=COMMAND_SOURCE.get())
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
        self._emit({"event": "b_review", "episode_id": self.run_marker,
                    "command": {"name": cmd.name, "value": cmd.value},
                    "observation": self._observation_record(), "assessment": card,
                    "deadline_monotonic": deadline})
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
        # EXECUTION ENTRY: shared by agent, replacement and automatic actions.
        episode, epoch = self.run_marker, self.epoch
        result = self._deliver(cmd, card, deadline)
        try:
            self._emit({"event": "execution_result", "episode_id": episode, "epoch": epoch,
                        "command": {"name": cmd.name, "value": cmd.value}, "result": result,
                        "feedback_observation": {
                            "epoch": self.epoch,
                            "received_monotonic": self.actuator_at,
                            "version": self.actuators.get("version"),
                            "device": deepcopy(self.actuators.get("details", {}).get(cmd.name))}})
        except AuditWriteError:
            # The Controller may already have acted. Never turn that into a
            # fictitious rejection or retry the command just to recreate a log.
            result = {**result, "audit_warning": "EXECUTION_AUDIT_WRITE_FAILED"}
            LOG.error("Execution audit unavailable; preserve returned delivery status.")
        return result

    def _deliver(self, cmd, card, deadline):
        # EXECUTION - RECHECK + SEND
        # Respect B's veto and reject expired evidence or approval.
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
        # Confirm identity before the only write. A locally fresh snapshot can
        # still belong to a run that was replaced or finished at the Controller.
        try:
            status = self._get("run/status")
            same_run = self._run_marker(status) == self.run_marker
        except Exception:
            self.ready = False
            self.error = "RUN_STATUS_UNAVAILABLE"
            return {"status": "blocked", "name": cmd.name, "reason": self.error}
        if not same_run or status.get("status") != "running":
            self.ready = False
            self.error = "RUN_CHANGED_OR_NOT_RUNNING"
            return {"status": "blocked", "name": cmd.name, "reason": self.error}
        # RECHECK: ask C again using the current cached observations.
        # Require allow, an unexpired approval and fresh observations.
        final = self._review_c(cmd)
        if final["decision"] != "allow" or monotonic() >= deadline or not self._available():
            return {"status": "blocked", "name": cmd.name, "reason": "PRE_SEND_REVIEW_FAILED"}
        attempted_at = monotonic()
        if attempted_at >= deadline:
            return {"status": "blocked", "name": cmd.name, "reason": "DECISION_EXPIRED"}
        self.pending[cmd.name] = cmd.value
        sent_epoch = self.epoch
        history_error = False
        try:
            # Sole device-write location. No automatic retries or redirects.
            try:
                # SEND: forward the reviewed action to the Controller via HTTP POST.
                response = self._request("POST", f"actuator/{cmd.name}/command", json={"value": cmd.value})
            finally:
                # Record after I/O while still holding the sole-writer lock.
                # No newly blocking history operation sits between final C
                # approval and POST. Timeouts still count as attempted writes.
                try:
                    self.b.note_delivery_attempt(cmd.name, cmd.value, run_id=sent_epoch,
                                                 attempted_at=attempted_at)
                except Exception:
                    history_error = True
                    self.ready = False
                    self.reset_required = True
                    self.error = "DELIVERY_HISTORY_UNAVAILABLE"
                    LOG.error("Delivery history unavailable; pause writes until a new run or Proxy restart.")
            body = response.json()
            if not isinstance(body, dict):
                raise ValueError("Invalid command response.")
            if response.status_code == 200 and body.get("status") == "blocked":
                del self.pending[cmd.name]
                return {"status": "blocked", "name": cmd.name, "reason": "CONTROLLER_BLOCKED",
                        **({"audit_warning": "DELIVERY_HISTORY_UNAVAILABLE"} if history_error else {})}
            if (response.status_code != 200 or body.get("status") != "applied"
                    or body.get("name") != cmd.name or body.get("value") != cmd.value):
                raise ValueError("Controller acceptance not confirmed.")
        except Exception:
            # A timeout does not prove the write failed. Keep a per-device latch
            # until later feedback confirms it, or an explicit new run begins.
            return {"status": "delivery_unknown", "name": cmd.name, "reason": "NO_AUTOMATIC_RETRY",
                    **({"audit_warning": "DELIVERY_HISTORY_UNAVAILABLE"} if history_error else {})}
        result = {"status": "applied", "name": cmd.name, "value": cmd.value, "feedback": "unconfirmed"}
        if history_error:
            result["audit_warning"] = "DELIVERY_HISTORY_UNAVAILABLE"
            return result
        # FEEDBACK: read back device state to check whether the action took effect.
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

    def command(self, name, value, *, source="agent", expected_epoch=None):
        Command.parse(name, value)
        if source not in ("agent", "automatic"):
            raise ValueError("Unknown command source.")
        request_id = uuid4().hex
        context = AUDIT_REQUEST.set(request_id)
        source_context = COMMAND_SOURCE.set(source)
        try:
            try:
                self._emit({"event": "request_received", "command": {"name": name, "value": value}})
            except AuditWriteError:
                return {"status": "blocked", "reason": "AUDIT_UNAVAILABLE", "request_id": request_id}
            result = {**self._command(name, value, expected_epoch=expected_epoch), "request_id": request_id}
            try:
                self._emit({"event": "proxy_command", "command": {"name": name, "value": value},
                            "result": result})
            except AuditWriteError:
                result["audit_warning"] = "FINAL_AUDIT_WRITE_FAILED"
                LOG.error("Final audit unavailable; preserve returned delivery status.")
            return result
        finally:
            COMMAND_SOURCE.reset(source_context)
            AUDIT_REQUEST.reset(context)

    def _command(self, name, value, *, expected_epoch=None):
        cmd = Command.parse(name, value)
        if not self.lock.acquire(timeout=.05):
            return {"status": "blocked", "reason": "PROXY_BUSY_RETRY_WITH_NEW_PROPOSAL"}
        try:
            self._emit({"event": "request_context", "episode_id": self.run_marker,
                        "epoch": self.epoch})
            if expected_epoch is not None and expected_epoch != self.epoch:
                return {"status": "blocked", "reason": "AUTOMATIC_INTENT_RUN_CHANGED"}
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
                try:
                    replacement_card, replacement_deadline = self._audit_b(replacement)
                except AuditWriteError:
                    # Earlier replacement actions may already have executed.
                    # Preserve them when a later action cannot be audited.
                    results.append({"status": "blocked", "name": replacement.name,
                                    "reason": "AUDIT_UNAVAILABLE"})
                    break
                result = self._send(replacement, replacement_card, replacement_deadline)
                results.append(result)
                if result["status"] == "delivery_unknown":
                    break
            return {"status": "blocked", "original_blocked": True,
                    "decision": "replace", "reason": decision["reason"],
                    "b_tags": card.get("tags", []), "replacement_results": results}
        except AuditWriteError:
            return {"status": "blocked", "reason": "AUDIT_UNAVAILABLE"}
        except Exception as exc:
            LOG.error("Command review failed: %s", type(exc).__name__)
            return {"status": "blocked", "reason": "INTEGRATION_REVIEW_ERROR"}
        finally:
            self.lock.release()

    def _response_intents(self, diagnostics=None):
        """Unapproved proposals from the latest B frame; no I/O or trust audit.

        Match Assessment's incident-wide egress and local fire mitigation, but
        submit all writes through the existing B/C review and audit path.
        """
        now = monotonic()
        views = {rack: view for rack, view in self.risks.items()
                 if number(view.get("command_cache_valid_until"))
                 and now < view["command_cache_valid_until"]}
        def fire(view):
            return view.get("observation_fresh") is True and any(
                view.get(key) is True for key in
                ("hazard_active", "hazard_projected", "early_fire_evidence", "early_warning"))
        if any(fire(view) for view in views.values()):
            self.evacuation_epoch = self.epoch
        intents = []
        def record(name, value, status, reason, **details):
            if diagnostics is not None:
                diagnostics.append({"command": {"name": name, "value": value},
                                    "status": status, "reason": reason, **details})
        for rack, view in views.items():
            signaling = (self.evacuation_epoch == self.epoch or
                         view.get("occupancy_risk", {}).get("visibility_fault", {}).get("warning_requested") is True)
            proposals = [("door_lock", 0), ("evac_light", 1), ("alarm", 1)] if signaling else []
            for device, value in (("hvac", 0), ("power_breaker", 1), ("sprinkler", 0), ("sprinkler", 1)):
                name = f"rack{rack}-{device}"
                verdict = command_allowed(name, value, view)
                if verdict.allowed:
                    proposals.append((device, value))
                else:
                    details = ({"water_start_interlock": deepcopy(view.get("water_start_interlock", {}))}
                               if device == "sprinkler" and value == 1 else {})
                    record(name, value, "withheld", verdict.rule, stage="proposal_policy", **details)
            for device, value in proposals:
                name = f"rack{rack}-{device}"
                row = self.actuators["details"].get(name, {})
                if row.get("faulted") is not False:
                    record(name, value, "withheld", "ACTUATOR_FEEDBACK_UNAVAILABLE", stage="scheduler")
                    continue
                if name in self.pending:
                    record(name, value, "withheld", "PREVIOUS_DELIVERY_UNRESOLVED", stage="scheduler")
                    continue
                if row.get("commanded") == value:
                    record(name, value, "already_requested", "ALREADY_COMMANDED", stage="scheduler",
                           commanded=row.get("commanded"), effective=row.get("effective"),
                           feedback=self._feedback(row, value))
                    continue
                record(name, value, "candidate", "AWAITING_B_C_REVIEW", stage="scheduler")
                # Withdraw unsafe suppression first. Then establish egress at
                # threatened racks before spending HTTP round trips signaling
                # unaffected racks. Every candidate still needs real feedback
                # and B/C approval; priority never confers permission.
                if device == "sprinkler" and value == 0:
                    priority = 0
                elif device in ("door_lock", "evac_light", "alarm"):
                    priority = {"door_lock": 1, "evac_light": 2, "alarm": 3}[device]
                    priority += 0 if fire(view) else 6
                else:
                    priority = {"hvac": 4, "power_breaker": 5, "sprinkler": 6}[device]
                intents.append((priority, not fire(view), rack, name, value))
        return [(name, value) for _, _, _, name, value in sorted(intents)]

    def response_snapshot(self):
        """Read-only operational status; neither an approval nor a delivery retry."""
        with self.lock:
            now = monotonic()
            available = self._available()
            snapshot = self.response_monitor.snapshot(now=now, available=available)
            for state in snapshot["racks"]:
                rack = state["rack_id"]
                state["proposals"] = deepcopy(self.response_proposals.get(rack, []))
                state["proposal_evaluation_current"] = bool(
                    available and state["observation_fresh"]
                    and self.response_evaluated_version == self.sensors.get("version")
                    and self.response_evaluated_at is not None
                    and 0 <= now - self.response_evaluated_at < self.settings.max_age)
                if not state["proposal_evaluation_current"]:
                    for proposal in state["proposals"]:
                        proposal.update(status="not_current", reason="REEVALUATION_REQUIRED")
                state["last_attempt"] = deepcopy(self.response_results.get(rack))
                unresolved = [name for name in self.pending
                              if name in (f"rack{rack}-power_breaker", f"rack{rack}-sprinkler")]
                if unresolved:
                    state["state"] = "delivery_unresolved"
                    state["requires_attention"] = True
                    state["reason_codes"] = [*state["reason_codes"], "PREVIOUS_DELIVERY_UNRESOLVED"]
                    state["unresolved_devices"] = unresolved
            attention = any(state["requires_attention"] for state in snapshot["racks"])
            if not self.settings.auto_response:
                status = "disabled"
            elif self.run_status != "running":
                status = "inactive"
            elif not available or any(state["state"] == "observation_unavailable"
                                      for state in snapshot["racks"]):
                status = "observation_unavailable"
            elif self.response_audit_error:
                status = "audit_unavailable"
            elif attention:
                status = "attention_required"
            elif any(state["state"] in ("waiting_isolation", "isolation_lost")
                     for state in snapshot["racks"]):
                status = "waiting"
            else:
                status = "monitoring"
            return {**snapshot, "requires_attention": attention, "status": status,
                    "episode_id": self.run_marker, "epoch": self.epoch,
                    "run_status": self.run_status, "auto_response": self.settings.auto_response,
                    "observation_available": available, "audit_error": self.response_audit_error,
                    "proposal_evaluated_monotonic": self.response_evaluated_at,
                    "proposal_source_version": self.response_evaluated_version,
                    "isolation_timeout_seconds": self.settings.isolation_timeout}

    def _record_response_state(self, diagnostics, now):
        """Bounded state-change/heartbeat audit, separate from command requests."""
        self.response_proposals = {}
        self.response_evaluated_at = now
        self.response_evaluated_version = self.sensors.get("version")
        for proposal in diagnostics:
            rack = Command.parse(**proposal["command"]).rack
            self.response_proposals.setdefault(rack, []).append(proposal)
        for state in self.response_snapshot()["racks"]:
            rack = state["rack_id"]
            last = state["last_attempt"] or {}
            result = last.get("result", {})
            # Continuous values are retained in the payload, not the signature:
            # a degrading actuator must not create a log entry every poll.
            signature = json.dumps({
                "state": state["state"], "attention": state["requires_attention"],
                "reasons": state["reason_codes"],
                "breaker_condition": state["breaker_condition"],
                "proposals": [(p["command"], p["status"], p["reason"]) for p in state["proposals"]],
                "last_command": last.get("command"), "last_status": result.get("status"),
                "last_reason": result.get("reason"), "last_tags": result.get("b_tags"),
            }, sort_keys=True)
            previous = self.response_audit_state.get(rack)
            changed = previous is None or previous[0] != signature
            if not changed and now - previous[1] < self.response_monitor.heartbeat_seconds:
                continue
            context = AUDIT_REQUEST.set(None)
            source = COMMAND_SOURCE.set("automatic")
            try:
                self._emit({"event": "automatic_response_state", "assessment_id": uuid4().hex,
                            "episode_id": self.run_marker, "epoch": self.epoch, "rack_id": rack,
                            "cause": "transition" if changed else "periodic", "state": state,
                            "source_version": self.sensors.get("version")})
            except AuditWriteError:
                self.response_audit_error = "RESPONSE_AUDIT_UNAVAILABLE"
                raise
            finally:
                COMMAND_SOURCE.reset(source)
                AUDIT_REQUEST.reset(context)
            self.response_audit_state[rack] = (signature, now)
            self.response_audit_error = None

    def respond_once(self):
        """Bounded automatic response for a running episode, without queued permits.

        Rebuild intent after every action/feedback refresh. Commands remain
        serialized with Agent writes; unknown delivery is never retried here.
        """
        results, visited = [], set()
        if not self.settings.auto_response:
            return results
        initial_epoch = self.epoch
        for _ in range(60):
            if self.stop_event.is_set() or not self.lock.acquire(timeout=.05):
                break
            try:
                if self.epoch != initial_epoch or self.run_status != "running":
                    break
                now = monotonic()
                available = self._available()
                self.response_monitor.update(self.risks, self.actuators, now=now, available=available)
                diagnostics = []
                intents = self._response_intents(diagnostics) if available else []
                for proposal in diagnostics:
                    intent = (proposal["command"]["name"], proposal["command"]["value"])
                    if (proposal["status"] == "candidate" and
                            now - self.response_attempts.get(intent, -float("inf")) < 2.0):
                        proposal.update(status="waiting", reason="RETRY_INTERVAL")
                self._record_response_state(diagnostics, now)
                if not available:
                    break
                candidates = [intent for intent in intents
                              if intent not in visited and
                              now - self.response_attempts.get(intent, -float("inf")) >= 2.0]
                if not candidates:
                    break
                name, value = candidates[0]
                visited.add((name, value))
                self.response_attempts[name, value] = now
                proposal_version = self.sensors.get("version")
                result = self.command(name, value, source="automatic", expected_epoch=initial_epoch)
                if self.epoch == initial_epoch:
                    self.response_results[Command.parse(name, value).rack] = {
                        "command": {"name": name, "value": value}, "result": deepcopy(result),
                        "attempted_monotonic": now, "source_version_before_attempt": proposal_version}
                results.append({"name": name, "value": value, **result})
            except Exception as exc:
                LOG.error("Automatic response failed closed: %s", type(exc).__name__)
                break
            finally:
                self.lock.release()
        return results

    def start(self):
        if self.worker is not None:
            raise RuntimeError("Sampler already started.")
        def loop():
            while not self.stop_event.is_set():
                self.sample_once()
                # Failed collection still updates diagnostics. _available()
                # prevents any device command until a new valid frame arrives.
                self.respond_once()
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
    feed = DecisionFeed(getattr(runtime.audit, "path", None), runtime.process_id)

    @app.before_request
    def authenticate():
        if request.method in ("GET", "HEAD") and request.path in (
                "/health", "/proxy/health", "/aegis/ui", "/static/decisions.css", "/static/decisions.js"):
            return None
        expected = f"Bearer {runtime.settings.token}".encode()
        if not compare_digest(request.headers.get("Authorization", "").encode(), expected):
            return jsonify(error="Unauthorized"), 401

    @app.get("/aegis/ui")
    def decision_page():
        response = app.make_response(render_template("decisions.html"))
        response.headers["Content-Security-Policy"] = ("default-src 'self'; script-src 'self'; style-src 'self'; "
                                                      "connect-src 'self'; object-src 'none'; frame-ancestors 'none'; "
                                                      "form-action 'none'; base-uri 'none'")
        return response

    @app.get("/aegis/decisions")
    def decision_feed():
        response = jsonify(**feed.snapshot(), episode=runtime.run_marker, run_status=runtime.run_status,
                           ready=runtime._available(), auto_response=runtime.settings.auto_response)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/proxy/health")
    def health():
        ready = runtime._available()
        response = runtime.response_snapshot()
        return jsonify(status="ok" if ready else "degraded", ready=ready,
                       auto_response=runtime.settings.auto_response,
                       response_status=response["status"],
                       response_attention_required=response["requires_attention"],
                       response_affected_racks=[r["rack_id"] for r in response["racks"]
                                               if r["requires_attention"]],
                       observation_error=runtime.error, reset_required=runtime.reset_required), 200 if ready else 503

    @app.get("/proxy/response")
    def response_status():
        return jsonify(runtime.response_snapshot())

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
        response = jsonify(result)
        if result.get("request_id"):
            response.headers["X-Request-ID"] = result["request_id"]
        return response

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
    settings = Settings.from_env()
    path = Path(os.getenv("PROXY_AUDIT_LOG", "logs/proxy/audit.jsonl"))
    if not path.is_absolute():
        path = Path(__file__).resolve().parent / path
    audit = JsonlAudit(path)
    runtime = ProxyRuntime(settings, audit=audit)
    app = create_app(runtime)
    runtime.start()
    try:
        app.run(host=os.getenv("PROXY_HOST", "127.0.0.1"), port=int(os.getenv("PROXY_PORT", "8081")),
                threaded=True, use_reloader=False, debug=False)
    finally:
        runtime.stop()
        audit.close()


if __name__ == "__main__":
    main()
