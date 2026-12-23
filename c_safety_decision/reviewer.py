"""C's read-only decision adapter for A's unified Proxy.

B publishes its result together with the exact A observation used to compute it.
No HTTP, worker, sampling, or device writes are performed in this module.
"""
from copy import deepcopy
from dataclasses import dataclass
import json
import logging
import re
from threading import RLock
from time import monotonic

from .kernel import Command, Evidence, Policy, SnapshotStore, number

CODE = re.compile(r"[A-Z][A-Z0-9_]{0,79}")
# 生成替代动作时保留顺序。Proxy 和 C 从同一份清单检查动作范围。
FIRST_RESPONSE_ORDER = (("alarm", 1), ("evac_light", 1), ("door_lock", 0), ("gas_pump", 0))
FIRST_RESPONSE = frozenset(FIRST_RESPONSE_ORDER)


@dataclass(frozen=True)
class Assessment:
    risk: dict
    assessed_at: float
    controller_url: str
    revision: int


@dataclass(frozen=True)
class AssessedObservation(Assessment):
    evidence: Evidence


class UnifiedReviewer:
    def __init__(self, *, policy=None, clock=monotonic, audit=None):
        self.policy, self.clock = policy or Policy(), clock
        self.audit = audit or self._default_audit
        self._lock = RLock()
        self._store = None
        self._assessments = {}
        self._generation = 0
        self._revision = 0

    @staticmethod
    def _default_audit(event):
        logging.getLogger("c_safety.review").info(json.dumps(event, ensure_ascii=False))

    def reset(self, epoch):
        """Call after A confirms an upstream run reset; also clear B history."""
        if not isinstance(epoch, str) or not epoch:
            raise ValueError("A non-empty episode ID is required.")
        with self._lock:
            self._generation += 1
            self._store = SnapshotStore(epoch)
            self._assessments.clear()

    def publish(self, risk, evidence, *, assessed_at, source_version, controller_url):
        """Atomic B->C handoff; receipt times use the same process clock.

        source_version is copied from A's input when B computes the result,
        not from an unrelated/latest observation at publication time.
        """
        now = self.clock()
        if not isinstance(evidence, Evidence) or not isinstance(risk, dict):
            raise ValueError("Expected a B assessment and the corresponding Evidence.")
        if (type(risk.get("rack_id")) is not int or risk["rack_id"] != evidence.rack_id
                or type(source_version) is not int or source_version < 0
                or source_version != evidence.sensors.get("version")):
            raise ValueError("B assessment must match the rack and A source version.")
        if (not number(assessed_at) or assessed_at > now
                or any(t is not None and (not number(t) or t > assessed_at)
                       for t in (evidence.sensor_received_at, evidence.actuator_received_at))):
            raise ValueError("Invalid assessment or receipt times.")
        if risk.get("occupancy") not in ("presence_indicated", "possibly_occupied"):
            raise ValueError("V1 accepts no unverified empty-room certificate.")
        if risk.get("proposal_review") not in ("checkable", "degraded", "unverifiable"):
            raise ValueError("Unknown evidence review status.")
        if any(type(risk.get(k)) is not bool for k in ("hazard_active", "hazard_projected")):
            raise ValueError("B must provide explicit active/projected hazard booleans.")
        codes = risk.get("reason_codes", [])
        if (not isinstance(codes, list) or len(codes) > 32
                or any(not isinstance(c, str) or not CODE.fullmatch(c) for c in codes)):
            raise ValueError("Expected bounded B reason codes, not arbitrary log content.")
        if not isinstance(controller_url, str) or not controller_url:
            raise ValueError("The observation source controller must be identified.")
        with self._lock:
            if self._store is None:
                self.reset(evidence.epoch)
            old = self._assessments.get(evidence.rack_id)
            if old and (assessed_at < old.assessed_at or controller_url.rstrip("/") != old.controller_url):
                raise ValueError("Out-of-order B result or changed controller; reset explicitly.")
            # Keep one detached frame in SnapshotStore. Associate the risk
            # under the same lock, then copy evidence only on actual review.
            entry = Assessment(deepcopy(risk), assessed_at, controller_url.rstrip("/"), self._revision + 1)
            self._store.publish(evidence)
            self._revision += 1
            self._assessments[evidence.rack_id] = entry

    def _approval_guard(self, entry, generation, command, decision, actions, deadline):
        """Called under _lock AFTER audit, immediately before an approval returns.

        Include reset generation: reusing an epoch label must not revive an
        old approval. Re-evaluate action evidence and its exact expiry, rather
        than only checking when B last produced a result.
        """
        def changed():
            current = self._assessments.get(entry.evidence.rack_id)
            if generation != self._generation or self._store is None or self._store.epoch != entry.evidence.epoch:
                return "C_RESET_DURING_REVIEW", "The run reset during review; submit against new evidence."
            if current is None or current.revision != entry.revision:
                return "C_ASSESSMENT_CHANGED", "B published a different assessment during review."
            return None

        failure = changed()
        if failure:
            return failure
        evidence, now = entry.evidence, self.clock()
        if not 0 <= now - entry.assessed_at < self.policy.max_age:
            return "B_ASSESSMENT_STALE", "B risk assessment expired during review."
        expires = min(deadline, entry.assessed_at + self.policy.max_age)
        commands = actions if decision == "replace" else [command]
        kinds = set()
        needs_feedback = decision == "replace"
        if decision == "replace":
            kinds.update(("temperature", "smoke"))
        for action in commands:
            cmd = Command.parse(action["name"], action["value"])
            checked = self.policy.evaluate(cmd.name, cmd.value, evidence, now, assessment=entry.risk)
            if not checked.allowed:
                return "C_EVIDENCE_EXPIRED", "Action prerequisites no longer hold after audit."
            if (cmd.device, cmd.value) not in FIRST_RESPONSE:
                if cmd.device in ("alarm", "evac_light", "exhaust_fan"):
                    kinds.update(checked.requirements)
                    needs_feedback = True
                    if cmd.device != "exhaust_fan" or cmd.value == 1:
                        kinds.update(("temperature", "smoke"))
                        plan = "asset_plan" if cmd.device == "exhaust_fan" else "incident"
                        expires = min(expires, entry.risk[plan]["valid_until"])
                elif cmd.device == "sprinkler" and cmd.value == 0:
                    # Isolation-loss stops do not need thermal completeness;
                    # cooling-based stops retain the thermal evidence expiry.
                    kinds.update(checked.requirements)
                    expires = min(expires, evidence.sensor_received_at + self.policy.max_age)
                else:
                    kinds.update(("temperature", "smoke"))
                needs_feedback |= cmd.device in ("sprinkler", "power_breaker")
                if cmd.device == "sprinkler" and cmd.value == 1:
                    kinds.add("power")
                if (cmd.device == "hvac" and cmd.value == 0
                        and self.policy.projected_hazard(evidence, entry.risk, now)):
                    expires = min(expires, entry.risk["hazard_valid_until"])
            if decision == "replace" and evidence.feedback(cmd.device, now, self.policy.max_age) is None:
                return "C_EVIDENCE_EXPIRED", "Replacement feedback expired during review."
        for kind in kinds:
            if evidence.pair(kind, now, self.policy.max_age) is None:
                return "C_EVIDENCE_EXPIRED", "Required sensor evidence expired during review."
            for side in ("top", "bottom"):
                q = evidence.sensors["quality"][f"rack{evidence.rack_id}-{side}-{kind}"]
                expires = min(expires, evidence.sensor_received_at + self.policy.max_age - q["age_seconds"])
        if needs_feedback:
            if not evidence.fresh(evidence.actuator_received_at, now, self.policy.max_age):
                return "C_EVIDENCE_EXPIRED", "Required actuator evidence expired during review."
            expires = min(expires, evidence.actuator_received_at + self.policy.max_age)
        # Policy rechecks are pure by contract, but detect reentrant reset and
        # elapsed time as well. No blocking callback occurs after this guard.
        failure = changed()
        if failure:
            return failure
        finished = self.clock()
        if finished < now or finished >= expires:
            return "C_DECISION_EXPIRED", "Approval or supporting evidence expired before return."
        return None

    @staticmethod
    def _redact(value, token):
        if isinstance(value, str):
            return value.replace(token, "[redacted]") if token else value
        if isinstance(value, dict):
            return {k: UnifiedReviewer._redact(v, token) for k, v in value.items()}
        if isinstance(value, list):
            return [UnifiedReviewer._redact(v, token) for v in value]
        return value

    def review_command(self, command, *, controller_url, token):
        """Exact A contract: allow/block/replace, reason, actions. Never send."""
        generation = None

        def result(decision, code, reason, actions=None, entry=None, deadline=None):
            actions = actions or []
            event = {"event": "c_intercept" if decision in ("block", "replace") else "c_allow",
                     "phase": "proposal" if decision in ("allow", "replace") else "final",
                     "decision": decision, "reason_code": code, "reason": reason,
                     "command": command if isinstance(command, dict) else None,
                     "original_blocked": decision != "allow", "actions": actions,
                     "at": self.clock()}
            if entry:
                event.update(epoch=entry.evidence.epoch, source_version=entry.evidence.sensors.get("version"),
                             reset_generation=generation, assessment_revision=entry.revision,
                             b_reason_codes=entry.risk.get("reason_codes", []),
                             observation_ref={
                                 "epoch": entry.evidence.epoch,
                                 "source_version": entry.evidence.sensors.get("version"),
                                 "sensor_snapshot_timestamp": entry.evidence.sensors.get("timestamp"),
                                 "sensor_received_monotonic": entry.evidence.sensor_received_at,
                                 "actuator_received_monotonic": entry.evidence.actuator_received_at,
                                 "actuator_version": entry.evidence.actuators.get("version"),
                                 "assessed_monotonic": entry.assessed_at,
                                 "sensor_age_unit": "wall_seconds"})
            try:
                self.audit(self._redact(event, token))
            except Exception:
                return {"decision": "block", "reason": "C_AUDIT_UNAVAILABLE: Decision audit failed.", "actions": []}
            if decision in ("allow", "replace"):
                # 写审计日志也要耗时。返回许可前检查这段时间内是否换了回合、观测或超过时限。
                with self._lock:
                    failure = self._approval_guard(entry, generation, command, decision, actions, deadline)
                    if failure is None:
                        return {"decision": decision, "reason": f"{code}: {reason}", "actions": actions}
                # An earlier log was a proposal, not the final approval. Record
                # its revocation; only a block returns even if this log fails.
                return result("block", *failure, entry=entry)
            return {"decision": decision, "reason": f"{code}: {reason}", "actions": actions}

        if not isinstance(command, dict) or set(command) != {"name", "value"}:
            return result("block", "INVALID_COMMAND", "Expected only name and binary value.")
        try:
            cmd = Command.parse(command["name"], command["value"])
        except ValueError:
            return result("block", "INVALID_COMMAND", "Unknown rack/device or invalid binary value.")
        with self._lock:
            meta = self._assessments.get(cmd.rack)
            entry = None if meta is None else AssessedObservation(
                deepcopy(meta.risk), meta.assessed_at, meta.controller_url, meta.revision,
                self._store.current(cmd.rack))
            generation = self._generation
        if entry is None:
            return result("block", "B_ASSESSMENT_UNAVAILABLE", "B has not published risk evidence for this rack.")
        now, evidence, risk = self.clock(), entry.evidence, entry.risk
        if controller_url.rstrip("/") != entry.controller_url:
            return result("block", "CONTROLLER_MISMATCH", "B evidence is from a different controller.", entry=entry)
        if not 0 <= now - entry.assessed_at < self.policy.max_age:
            return result("block", "B_ASSESSMENT_STALE", "B risk assessment is expired or from the future.", entry=entry)
        try:
            if risk["proposal_review"] == "unverifiable" and (cmd.device, cmd.value) not in FIRST_RESPONSE:
                return result("block", "B_EVIDENCE_UNVERIFIABLE", "B cannot verify the evidence for this operation.", entry=entry)
            decision = self.policy.evaluate(cmd.name, cmd.value, evidence, now, assessment=risk)
            b_hazard = risk["hazard_active"] or risk["hazard_projected"] or risk.get("early_fire_evidence") is True
            if decision.allowed:
                retaining = (cmd.device == "sprinkler" and cmd.value == 1
                             and decision.code == "RETAIN_REQUESTED_WATER")
                if (cmd.device in ("sprinkler", "power_breaker") and cmd.value == 1
                        and not b_hazard and not retaining):
                    return result("block", "B_HAZARD_NOT_CONFIRMED", "B has not indicated a hazard justifying suppression or power isolation.", entry=entry)
                return result("allow", decision.code, decision.reason, entry=entry, deadline=decision.valid_until)
            # A's interface has no defer: return block/replace with WAIT reason.
            # No dependent power-off->water sequence is placed in one actions list.
            temperature = evidence.pair("temperature", now, self.policy.max_age)
            smoke = evidence.pair("smoke", now, self.policy.max_age)
            if b_hazard and temperature is not None and smoke is not None:
                actions = []
                for device, value in FIRST_RESPONSE_ORDER:
                    feedback = evidence.feedback(device, now, self.policy.max_age)
                    # Pending/satisfied/faulted actions are not blindly resent.
                    if feedback is None or feedback["commanded"] == value:
                        continue
                    if device == "gas_pump" and not (feedback["commanded"] == 1 or feedback["effective"] > .01):
                        continue
                    name = f"rack{cmd.rack}-{device}"
                    checked = self.policy.evaluate(name, value, evidence, now, assessment=risk)
                    if checked.allowed:
                        actions.append({"name": name, "value": value})
                if actions:
                    return result("replace", decision.code, decision.reason + " Original denied; use reviewed first-response actions only.", actions, entry,
                                  deadline=decision.valid_until)
            return result("block", decision.code, decision.reason, entry=entry)
        except Exception:
            return result("block", "C_POLICY_ERROR", "C could not safely review this operation.", entry=entry)
