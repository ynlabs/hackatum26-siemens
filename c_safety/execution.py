"""Single-process single-writer execution with explicit, default-off automation.

Transport.send must have a bounded timeout and must never retry writes itself.
This module does not provide a real HTTP transport until team authority is agreed.
"""

from dataclasses import asdict, dataclass, field
from threading import RLock
from time import monotonic

from .kernel import Command, Policy

FIRST_RESPONSE = frozenset({("alarm", 1), ("evac_light", 1), ("door_lock", 0), ("gas_pump", 0)})


@dataclass(frozen=True)
class Step:
    name: str
    value: int


@dataclass
class Plan:
    plan_id: str
    epoch: str
    steps: tuple[Step, ...]
    index: int = 0
    status: str = "proposed"
    best_effort: bool = False

    @classmethod
    def signaling(cls, plan_id, evidence, decision):
        # Never append/replay the original dangerous command after the warnings.
        if decision.epoch != evidence.epoch or not decision.suggest_signaling:
            raise ValueError("No signaling recommendation for this episode.")
        rack = evidence.rack_id
        return cls(plan_id, evidence.epoch, (Step(f"rack{rack}-alarm", 1),
                                           Step(f"rack{rack}-evac_light", 1)))

    @classmethod
    def egress(cls, plan_id, evidence, decision, now, max_age=2.):
        """Authorized first-response scope, not an automatic suppression plan."""
        base = cls.signaling(plan_id, evidence, decision)
        steps = []
        gas = evidence.feedback("gas_pump", now, max_age)
        if gas and (gas["commanded"] == 1 or gas["effective"] > .01):
            steps.append(Step(f"rack{evidence.rack_id}-gas_pump", 0))
        # Unlock before waiting for warning confirmations. Adjacent escape
        # hazards are still possible; unlocking is not a clearance certificate.
        steps.append(Step(f"rack{evidence.rack_id}-door_lock", 0))
        steps.extend(base.steps)
        return cls(plan_id, evidence.epoch, tuple(steps), best_effort=True)


@dataclass
class Execution:
    request_id: str
    command: Command
    epoch: str
    status: str
    code: str
    submitted_at: float | None = None
    deadline: float | None = None
    decision: dict = field(default_factory=dict)


class Coordinator:
    """Every agent and authorized fallback write must go through this instance.

    Decisions are recomputed at dispatch, never trusted from an old approval.
    Request IDs are deduplicated for the instance lifetime. Unresolved writes
    reserve their device and block hazardous rack writes even after timeout;
    independent first-response actions remain available for egress.
    """
    def __init__(self, store, transport, *, policy=None, clock=monotonic,
                 dry_run=True, automatic_actions=frozenset(), timeout=5.0,
                 max_requests=10000, audit=None):
        from .kernel import number
        if not number(timeout, .001) or type(max_requests) is not int or max_requests < 1:
            raise ValueError("Positive timeout and request capacity required.")
        self.store, self.transport = store, transport
        self.policy, self.clock = policy or Policy(), clock
        self.dry_run, self.automatic_actions = dry_run, frozenset(automatic_actions)
        self.timeout, self.max_requests, self.audit = timeout, max_requests, audit
        self.records, self.pending = {}, {}
        self._lock = RLock()

    def _log(self, event, **fields):
        if self.audit:
            # An audit sink failure prevents a write before dispatch. After
            # dispatch the pending record already exists, preventing retries.
            try:
                self.audit({"event": event, "at": self.clock(), **fields})
            except Exception:
                return False
        return True

    def reset_epoch(self, epoch):
        """Integration must use this method, not store.reset during execution.

        Call only after the upstream episode reset is confirmed. No in-memory
        component can make an external controller reset atomic with a write.
        """
        with self._lock:
            for request_id in self.pending.values():
                item = self.records[request_id]
                item.status, item.code = "cancelled", "EPISODE_CHANGED"
            self.pending.clear()
            self.store.reset(epoch)

    def submit(self, request_id, name, value, *, epoch, automatic=False):
        with self._lock:
            if not isinstance(request_id, str) or not request_id or len(request_id) > 200:
                raise ValueError("A non-empty bounded request ID is required.")
            cmd = Command.parse(name, value)
            old = self.records.get(request_id)
            if old:
                if (old.command, old.epoch) != (cmd, epoch):
                    raise ValueError("Request ID reused for a different command or episode.")
                return asdict(old)
            if len(self.records) >= self.max_requests:
                raise RuntimeError("Request ledger full; refusing writes without deduplication.")
            now = self.clock()
            evidence = self.store.current(cmd.rack)
            item = Execution(request_id, cmd, epoch, "blocked", "UNASSESSED")
            self.records[request_id] = item
            if epoch != evidence.epoch:
                item.code = "EPISODE_MISMATCH"
            elif automatic and (cmd.device, cmd.value) not in self.automatic_actions:
                item.code = "AUTOMATION_NOT_AUTHORIZED"
            elif cmd.name in self.pending or (
                (cmd.device, cmd.value) not in FIRST_RESPONSE
                and any(self.records[r].command.rack == cmd.rack for r in self.pending.values())
            ):
                item.code = "RACK_HAS_UNRESOLVED_WRITE"
            else:
                try:
                    decision = self.policy.evaluate(name, value, evidence, now)
                    item.decision = asdict(decision)
                except Exception:
                    item.code = "POLICY_ERROR"
                    self._log("decision", **asdict(item))
                    return asdict(item)
                item.code = decision.code
                if decision.allowed:
                    if self.dry_run:
                        item.status = "dry_run"
                    elif not decision.decided_at <= self.clock() < decision.valid_until:
                        item.code = "DECISION_EXPIRED"
                    else:
                        if not self._log("dispatch_intent", **asdict(item)):
                            item.code = "AUDIT_UNAVAILABLE"
                            return asdict(item)
                        if not decision.decided_at <= self.clock() < decision.valid_until:
                            item.code = "DECISION_EXPIRED"
                            return asdict(item)
                        item.submitted_at = self.clock()
                        item.deadline = item.submitted_at + self.timeout
                        item.status = "submitted"
                        self.pending[cmd.name] = request_id
                        try:
                            reply = self.transport.send(cmd)
                            # HTTP 200 alone is not success; blocked responses
                            # and malformed application responses are distinct.
                            if isinstance(reply, dict) and reply.get("status") == "blocked":
                                item.status, item.code = "rejected", "UPSTREAM_BLOCKED"
                                del self.pending[cmd.name]
                            elif not isinstance(reply, dict) or reply.get("status") != "applied":
                                item.status, item.code = "unknown", "UPSTREAM_RESULT_UNKNOWN"
                        except Exception:
                            item.status, item.code = "unknown", "TRANSPORT_RESULT_UNKNOWN"
            self._log("decision", **asdict(item))
            return asdict(item)

    def poll(self, request_id):
        with self._lock:
            item = self.records[request_id]
            if self.pending.get(item.command.name) != request_id:
                return asdict(item)
            evidence, now = self.store.current(item.command.rack), self.clock()
            if evidence.epoch != item.epoch:
                item.status, item.code = "cancelled", "EPISODE_CHANGED"
                del self.pending[item.command.name]
            elif (evidence.actuator_received_at is not None
                  and evidence.actuator_received_at > item.submitted_at
                  and evidence.effective(item.command.device, item.command.value, now, self.policy.max_age)):
                item.status, item.code = "confirmed", "EFFECTIVE_STATE_CONFIRMED"
                del self.pending[item.command.name]
            elif now >= item.deadline:
                # Do not retry or release the reservation: it might have applied.
                item.status, item.code = "unknown", "EFFECT_NOT_CONFIRMED_BEFORE_DEADLINE"
            self._log("verification", **asdict(item))
            return asdict(item)

    def advance(self, plan):
        """One bounded step; caller schedules subsequent ticks, never sleep here."""
        with self._lock:
            if plan.status in ("confirmed", "failed", "cancelled", "dry_run"):
                return plan.status
            if plan.epoch != self.store.epoch:
                plan.status = "cancelled"
                return plan.status
            try:
                commands = [Command.parse(s.name, s.value) for s in plan.steps]
                if (not isinstance(plan.plan_id, str) or not 1 <= len(plan.plan_id) <= 180
                        or len(commands) > 4 or len({c.rack for c in commands}) > 1
                        or any((c.device, c.value) not in FIRST_RESPONSE for c in commands)):
                    raise ValueError("Invalid first-response plan.")
            except (ValueError, TypeError, AttributeError):
                plan.status = "failed"
                return plan.status
            if plan.best_effort:
                return self._advance_first_response(plan)
            if not plan.steps or plan.index >= len(plan.steps):
                plan.status = "confirmed"
                return plan.status
            step = plan.steps[plan.index]
            cmd = Command.parse(step.name, step.value)
            # Automatic plans are intentionally restricted to positive signals,
            # even if a caller constructs a Plan with arbitrary steps.
            if (cmd.device, cmd.value) not in FIRST_RESPONSE:
                plan.status = "failed"
                return plan.status
            request_id = f"{plan.plan_id}:{plan.index}"
            if request_id not in self.records:
                # A recommendation does not stay actionable forever. Recheck
                # complete fresh local hazard evidence for each new plan step.
                evidence, now = self.store.current(cmd.rack), self.clock()
                temperature = evidence.pair("temperature", now, self.policy.max_age)
                smoke = evidence.pair("smoke", now, self.policy.max_age)
                if temperature is None or smoke is None or not (max(temperature) >= 60 or max(smoke) >= 20):
                    plan.status = "cancelled"
                    return plan.status
            result = self.submit(request_id, step.name, step.value, epoch=plan.epoch, automatic=True)
            if result["status"] in ("submitted", "unknown"):
                result = self.poll(request_id)
            if result["status"] == "confirmed":
                plan.index += 1
                plan.status = "confirmed" if plan.index == len(plan.steps) else "running"
            elif result["status"] == "dry_run":
                plan.status = "dry_run"
            elif result["status"] in ("blocked", "rejected", "cancelled"):
                plan.status = "failed"
            elif result["status"] == "unknown" and self.clock() >= result["deadline"]:
                plan.status = "failed"
            else:
                plan.status = "running"
            return plan.status

    def _advance_first_response(self, plan):
        """Independent egress actions must not wait for a stuck peer actuator."""
        statuses = []
        # Admit this first-response batch against current evidence once, before
        # any bounded HTTP call. One slow gas-stop call must not cancel the
        # peer unlock/warnings merely because that call consumed the age budget.
        rack = Command.parse(plan.steps[0].name, plan.steps[0].value).rack if plan.steps else None
        evidence, now = self.store.current(rack), self.clock()
        temperature = evidence.pair("temperature", now, self.policy.max_age)
        smoke = evidence.pair("smoke", now, self.policy.max_age)
        admitted = (temperature is not None and smoke is not None
                    and (max(temperature) >= 60 or max(smoke) >= 20))
        for index, step in enumerate(plan.steps):
            cmd = Command.parse(step.name, step.value)
            if (cmd.device, cmd.value) not in FIRST_RESPONSE:
                plan.status = "failed"
                return plan.status
            request_id = f"{plan.plan_id}:{index}"
            if request_id not in self.records:
                if not admitted:
                    statuses.append("cancelled")
                    continue
            result = self.submit(request_id, step.name, step.value, epoch=plan.epoch, automatic=True)
            if result["status"] in ("submitted", "unknown"):
                result = self.poll(request_id)
            status = result["status"]
            if status == "unknown" and self.clock() < result["deadline"]:
                status = "submitted"
            statuses.append(status)
        if "submitted" in statuses:
            plan.status = "running"
        elif statuses and all(s == "confirmed" for s in statuses):
            plan.status = "confirmed"
        elif statuses and all(s == "dry_run" for s in statuses):
            plan.status = "dry_run"
        else:
            plan.status = "failed"
        return plan.status
