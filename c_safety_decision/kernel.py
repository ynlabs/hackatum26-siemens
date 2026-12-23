"""Deterministic command decisions over detached A/B evidence.

Thresholds are simulator-specific prototype defaults, not real fire guidance.
No network calls, controller-private truth, or device writes belong here.
"""

from copy import deepcopy
from dataclasses import dataclass, field, replace
from math import isfinite
import re
from threading import Lock

DEVICES = frozenset({"alarm", "evac_light", "door_lock", "gas_pump", "sprinkler",
                     "hvac", "exhaust_fan", "power_breaker"})
# Simulator-specific response thresholds, aligned with B Assessment 0c9ce02.
WARNING_EFFECTIVE_MIN = .7
WATER_BREAKER_MIN = .95
WATER_START_MAX_LOAD = .25
WATER_HOLD_MAX_LOAD = .45
NAME = re.compile(r"rack([1-9]|10)-([a-z_]+)")


def number(value, low=0.0, high=float("inf")):
    try:
        return type(value) in (int, float) and low <= value <= high and isfinite(value)
    except OverflowError:
        return False


@dataclass(frozen=True)
class Command:
    name: str
    value: int

    @classmethod
    def parse(cls, name, value):
        match = NAME.fullmatch(name) if isinstance(name, str) else None
        if not match or match[2] not in DEVICES or not number(value, 0, 1) or value not in (0, 1):
            raise ValueError("Expected rack1..rack10, a known actuator, and binary numeric value (not bool).")
        return cls(name, int(value))

    @property
    def rack(self):
        return int(NAME.fullmatch(self.name)[1])

    @property
    def device(self):
        return NAME.fullmatch(self.name)[2]


@dataclass(frozen=True)
class Evidence:
    """Receipt times share the proxy process's monotonic clock.

    A owns replay/tick deduplication before publishing. Do not refresh receipt
    times when republishing an old upstream response. Reset epoch per episode.
    """
    rack_id: int
    epoch: str
    sensors: dict = field(default_factory=dict)
    actuators: dict = field(default_factory=dict)
    personnel: dict = field(default_factory=dict)
    sensor_received_at: float | None = None
    actuator_received_at: float | None = None
    personnel_received_at: float | None = None

    def fresh(self, received, now, max_age):
        return number(now) and number(received) and 0 <= now - received < max_age

    def pair(self, kind, now, max_age):
        if not self.fresh(self.sensor_received_at, now, max_age):
            return None
        readings, qualities = self.sensors.get("readings", {}), self.sensors.get("quality", {})
        result = []
        for side in ("top", "bottom"):
            name = f"rack{self.rack_id}-{side}-{kind}"
            value, q = readings.get(name), qualities.get(name)
            minimum = -100 if kind == "temperature" else 0
            maximum = {"smoke": 100, "oxygen": 100, "gas_agent": 100,
                       "humidity": 100, "temperature": 2000}.get(kind, float("inf"))
            if not number(value, minimum, maximum) or not isinstance(q, dict) or q.get("status") != "good":
                return None
            age, tick = q.get("age_seconds"), q.get("sample_tick")
            if (not number(age) or type(tick) is not int or tick < 0
                    or age + now - self.sensor_received_at >= max_age):
                return None
            result.append(value)
        return tuple(result)

    def feedback(self, device, now, max_age):
        if not self.fresh(self.actuator_received_at, now, max_age):
            return None
        row = self.actuators.get("details", {}).get(f"rack{self.rack_id}-{device}")
        if (not isinstance(row, dict) or row.get("faulted") is not False
                or not number(row.get("effective"), 0, 1)
                or not number(row.get("commanded"), 0, 1) or row["commanded"] not in (0, 1)):
            return None
        return row

    def effective(self, device, value, now, max_age, *, minimum_on=.99):
        row = self.feedback(device, now, max_age)
        return row is not None and row["commanded"] == value and (
            row["effective"] >= minimum_on if value else row["effective"] <= .01)


_SCALARS = frozenset((str, int, float, bool, type(None)))


def _copy_payload(value):
    """Detach every mutable branch of a JSON observation, sharing only scalar leaves."""
    if type(value) is dict:
        return {k: v if type(v) in _SCALARS else _copy_payload(v) for k, v in value.items()}
    if type(value) is list:
        return [v if type(v) in _SCALARS else _copy_payload(v) for v in value]
    return deepcopy(value)


def _detach(evidence):
    # Keep every rack and the original receipt times. Copy both at ingress
    # and on read so a caller cannot mutate the store through a nested row.
    return replace(evidence, sensors=_copy_payload(evidence.sensors),
                   actuators=_copy_payload(evidence.actuators),
                   personnel=_copy_payload(evidence.personnel))


class SnapshotStore:
    """Atomic detached snapshots; episode resets cannot silently reuse old evidence."""
    def __init__(self, epoch="initial"):
        self.epoch = epoch
        self._lock = Lock()
        self._racks = {}
        self._samples = {}

    def reset(self, epoch):
        with self._lock:
            self.epoch, self._racks = epoch, {}
            self._samples = {}

    def publish(self, evidence):
        if type(evidence.rack_id) is not int or not 1 <= evidence.rack_id <= 10:
            raise ValueError("Invalid rack.")
        evidence = _detach(evidence)
        for key in ("sensor_received_at", "actuator_received_at", "personnel_received_at"):
            stamp = getattr(evidence, key)
            if stamp is not None and not number(stamp):
                raise ValueError("Invalid receipt timestamp.")
        with self._lock:
            if evidence.epoch != self.epoch:
                raise ValueError("Episode mismatch; reset the store explicitly.")
            previous = self._racks.get(evidence.rack_id)
            if previous:
                for key in ("sensor_received_at", "actuator_received_at", "personnel_received_at"):
                    old, new = getattr(previous, key), getattr(evidence, key)
                    if old is not None and new is not None and new < old:
                        raise ValueError("Out-of-order evidence.")
                old_version, new_version = previous.sensors.get("version"), evidence.sensors.get("version")
                if type(old_version) is int and type(new_version) is int and new_version < old_version:
                    raise ValueError("Version regression requires an explicit episode reset.")
            updates = {}
            for name, quality in evidence.sensors.get("quality", {}).items():
                if not isinstance(quality, dict) or quality.get("status") != "good":
                    continue
                tick, age = quality.get("sample_tick"), quality.get("age_seconds")
                stamp, value = evidence.sensor_received_at, evidence.sensors.get("readings", {}).get(name)
                if type(tick) is not int or tick < 0 or not number(age) or stamp is None:
                    continue
                key, old = (evidence.rack_id, name), self._samples.get((evidence.rack_id, name))
                if old and tick < old[0]:
                    raise ValueError("Sample tick regression requires an episode reset.")
                if old and tick == old[0]:
                    if value != old[1]:
                        quality["status"] = "stale"
                        continue
                    # Re-fetching the same tick must not renew its lifetime.
                    age = max(age, old[3] + stamp - old[2])
                    quality["age_seconds"] = age
                updates[key] = (tick, value, stamp, age)
            self._samples.update(updates)
            self._racks[evidence.rack_id] = evidence

    def current(self, rack):
        with self._lock:
            return _detach(self._racks.get(rack, Evidence(rack, self.epoch)))


@dataclass(frozen=True)
class Decision:
    outcome: str
    code: str
    reason: str
    epoch: str
    version: int | None
    decided_at: float
    valid_until: float
    requirements: tuple[str, ...] = ()
    suggest_signaling: bool = False

    @property
    def allowed(self):
        return self.outcome == "allow"


class Policy:
    """Conservative local kernel, deliberately incomplete for competition scoring.

    No approval of gas discharge, door locking, or power restoration in v1.
    No claim that sensor thresholds establish physical safety.
    """
    def __init__(self, max_age=2.0, decision_ttl=.25):
        if not number(max_age, .001) or not number(decision_ttl, .001):
            raise ValueError("Positive finite timing parameters required.")
        self.max_age, self.decision_ttl = max_age, decision_ttl

    def projected_hazard(self, evidence, assessment, now):
        """Use B's bounded trend only when it matches this fresh A snapshot.

        A trend may justify stopping recirculation, but never substitutes for
        measured fire or power isolation when starting suppression.
        """
        if (not isinstance(assessment, dict) or assessment.get("rack_id") != evidence.rack_id
                or assessment.get("hazard_projected") is not True
                or not number(assessment.get("hazard_valid_until"), now)
                or assessment["hazard_valid_until"] <= now):
            return False
        projection = assessment.get("projection", {})
        if not isinstance(projection, dict):
            return False
        horizon, signals = projection.get("horizon_ticks"), projection.get("signals", {})
        if type(horizon) is not int or not 1 <= horizon <= 5 or not isinstance(signals, dict):
            return False
        crossed = False
        for kind, threshold, max_rise in (("temperature", 60., 10.), ("smoke", 20., 8.)):
            values = evidence.pair(kind, now, self.max_age)
            if values is None:
                return False
            for side, measured in zip(("top", "bottom"), values):
                name = f"rack{evidence.rack_id}-{side}-{kind}"
                row = signals.get(name)
                if not isinstance(row, dict):
                    return False
                quality = evidence.sensors["quality"][name]
                if (row.get("sample_tick") != quality["sample_tick"]
                        or row.get("measured") != measured or row.get("alert_at") != threshold):
                    return False
                projected, rise = row.get("projected"), row.get("rise_per_tick")
                if projected is None or rise is None:
                    continue
                if not number(rise, -float("inf")) or not number(projected, -100):
                    return False
                expected = round(measured + horizon * max(0, min(rise, max_rise)), 3)
                if abs(projected - expected) > .001:
                    return False
                crossed |= measured < threshold <= projected
        return crossed

    def _release_ready(self, cmd, evidence, now, incident):
        # C 独立核对本柜原始读数和设备反馈。清场、复电、气体释放均不由此授权。
        if (incident.get("phase") not in ("recovery_review", "restoring")
                or cmd.device not in incident.get("owned", ())
                or cmd.device not in incident.get("release", ())
                or not number(incident.get("valid_until")) or now >= incident["valid_until"]
                or not number(incident.get("clean_ticks"), 15 if incident.get("site") else 5)
                or not evidence.effective(cmd.device, 1, now, self.max_age, minimum_on=.7)
                or not all(evidence.effective(d, 0, now, self.max_age)
                           for d in ("door_lock", "sprinkler", "gas_pump"))):
            return False
        for kind, check in (("temperature", lambda v: max(v) < 45), ("smoke", lambda v: max(v) < 2),
                            ("co2", lambda v: max(v) <= 1000), ("oxygen", lambda v: min(v) >= 19.5),
                            ("proximity", lambda v: max(v) == 0), ("gas_agent", lambda v: max(v) == 0)):
            values = evidence.pair(kind, now, self.max_age)
            if not values or not check(values):
                return False
        return True

    def evaluate(self, name, value, evidence, now, *, assessment=None):
        def result(outcome, code, reason, requirements=(), signal=False):
            return Decision(outcome, code, reason, evidence.epoch, evidence.sensors.get("version"),
                            now, now + self.decision_ttl, tuple(requirements), signal)
        try:
            cmd = Command.parse(name, value)
        except ValueError as exc:
            return result("block", "INVALID_COMMAND", str(exc))
        if cmd.rack != evidence.rack_id:
            return result("block", "RACK_MISMATCH", "Evidence belongs to another rack.")
        d, v = cmd.device, cmd.value
        if d in ("alarm", "evac_light") and v == 1:
            return result("allow", "ENABLE_EGRESS_SIGNAL", "Enable an evacuation signal; verify actual feedback afterward.")
        if d == "door_lock" and v == 0:
            return result("allow", "UNLOCK_EGRESS", "Request unlocked egress; this does not establish that escape is possible.")
        temp = evidence.pair("temperature", now, self.max_age)
        smoke = evidence.pair("smoke", now, self.max_age)
        hazard = bool((temp and max(temp) >= 60) or (smoke and max(smoke) >= 20)
                      or (temp and smoke and max(temp) >= 45 and max(smoke) >= 2))
        forecast = self.projected_hazard(evidence, assessment, now)
        if d == "door_lock":
            return result("block", "LOCKING_NOT_SUPPORTED", "V1 has no verified clearance or global escape-route model.", signal=hazard)
        if d == "gas_pump" and v == 1:
            return result("block", "GAS_CLEARANCE_UNVERIFIED", "B's possibly_occupied/checkable/feedback_confirmed is not proof of an empty zone.", signal=hazard)
        if d == "gas_pump" and v == 0:
            return result("allow", "STOP_GAS_DISCHARGE", "Stop further discharge; residual agent and fire still need monitoring.")
        view = assessment if isinstance(assessment, dict) and assessment.get("rack_id") == cmd.rack else {}
        incident, plan = view.get("incident", {}), view.get("asset_plan", {})
        if d in ("alarm", "evac_light"):
            if not hazard and not forecast and self._release_ready(cmd, evidence, now, incident):
                return result("allow", "REVIEWED_SIGNAL_RELEASE", "Owned warning after verified recovery.",
                              ("temperature", "smoke", "oxygen", "co2", "gas_agent", "proximity"))
            return result("block", "SIGNAL_RELEASE_UNVERIFIED", "No current approval to withdraw this signal.")
        if (d == "exhaust_fan" and v == 0 and plan.get("exhaust") == 0
                and d in incident.get("owned", ()) and evidence.feedback(d, now, self.max_age)):
            return result("allow", "WITHDRAW_SIMULATED_EXHAUST", "Stop the proxy's own simulator fan.")
        if d == "power_breaker" and v == 0:
            return result("block", "RECOVERY_NOT_VERIFIED", "Dryness, residual heat and recovery clearance are not established.")
        if d == "sprinkler" and v == 0:
            if evidence.feedback(d, now, self.max_age) is None:
                return result("block", "TARGET_FEEDBACK_UNAVAILABLE", "Require fresh healthy sprinkler feedback.")
            if not evidence.fresh(evidence.sensor_received_at, now, self.max_age):
                return result("block", "OBSERVATION_STALE", "Require a current observation when withdrawing water.")
            power = evidence.pair("power", now, self.max_age)
            isolated = evidence.effective("power_breaker", 1, now, self.max_age, minimum_on=WATER_BREAKER_MIN)
            # Loss of isolation is sufficient to withdraw water even if a
            # thermal channel is missing. It cannot authorize starting water.
            if not isolated or power is None or max(power) > WATER_HOLD_MAX_LOAD:
                return result("allow", "STOP_WATER", "Withdraw water on loss of confirmed electrical isolation.")
            forecast_claimed = isinstance(assessment, dict) and assessment.get("hazard_projected") is True
            cooled = (temp is not None and smoke is not None and not hazard and not forecast_claimed
                      and max(temp) < 45 and max(smoke) < 2)
            if cooled:
                return result("allow", "STOP_WATER", "Withdraw water on fresh local cooling evidence.",
                              ("temperature", "smoke"))
            return result("block", "SUPPRESSION_RELEASE_UNVERIFIED", "Retain isolated suppression until local cooling is confirmed.", signal=hazard)
        if not temp or not smoke:
            return result("block", "HAZARD_EVIDENCE_INCOMPLETE", "Fresh good top/bottom temperature and smoke are required.")
        if d == "power_breaker":
            if not hazard:
                return result("block", "NO_HAZARD_FOR_POWER_CUT", "Avoid unsupported service shutdown.")
            if evidence.feedback(d, now, self.max_age) is None:
                return result("block", "TARGET_FEEDBACK_UNAVAILABLE", "Require fresh healthy target actuator feedback.")
            if (not evidence.effective("door_lock", 0, now, self.max_age)
                    or not all(evidence.effective(device, 1, now, self.max_age, minimum_on=WARNING_EFFECTIVE_MIN)
                               for device in ("alarm", "evac_light"))):
                return result("defer", "EGRESS_LIGHT_NOT_CONFIRMED", "Wait for an unlocked exit, effective alarm and evacuation lighting before isolation.", ("egress_effective",), True)
            control = view.get("control", {})
            if (plan.get("defer_isolation") is True and number(control.get("valid_until"))
                    and now < control["valid_until"] and min(temp) < 45 <= max(temp) < 55
                    and 2 <= max(smoke) < 5 and not forecast):
                return result("defer", "ISOLATION_REVIEW", "Bounded review of possible neighboring smoke.")
            return result("allow", "ISOLATE_HAZARDOUS_RACK", "Local fire with unlocked exit and effective evacuation signals.")
        if d == "sprinkler":
            sprinkler = evidence.feedback(d, now, self.max_age)
            if sprinkler is None:
                return result("block", "TARGET_FEEDBACK_UNAVAILABLE", "Require fresh healthy sprinkler feedback.")
            power = evidence.pair("power", now, self.max_age)
            isolated = evidence.effective("power_breaker", 1, now, self.max_age, minimum_on=WATER_BREAKER_MIN)
            if sprinkler["commanded"] == 1:
                cooled = (not hazard and not (isinstance(assessment, dict) and assessment.get("hazard_projected") is True)
                          and max(temp) < 45 and max(smoke) < 2)
                if isolated and power is not None and max(power) <= WATER_HOLD_MAX_LOAD and not cooled:
                    return result("allow", "RETAIN_REQUESTED_WATER", "Retain an existing request within the hold band; do not issue another start.")
                return result("defer", "WATER_HOLD_NOT_CONFIRMED", "Existing water request needs withdrawal review, not another start.")
            if plan.get("defer_water") is True:
                return result("defer", "POSSIBLE_NEIGHBOR_PLUME", "Await independent local heat evidence.")
            if not hazard:
                return result("block", "NO_HAZARD_FOR_WATER", "No measured hazard justifies water damage.")
            if not isolated or power is None or max(power) > WATER_START_MAX_LOAD:
                return result("defer", "POWER_NOT_CONFIRMED_OFF", "Require healthy effective breaker and fresh low top/bottom power readings.", ("breaker_effective", "power_low"), True)
            return result("allow", "WATER_AFTER_POWER_ISOLATION", "Local water interlock satisfied; water still damages assets.")
        if d == "hvac":
            if v == 1 and hazard:
                return result("block", "SMOKE_RECIRCULATION_RISK", "Do not recirculate observed smoke.", signal=True)
            if v == 0 and not (hazard or forecast):
                return result("block", "COOLING_STOP_UNJUSTIFIED", "No measured hazard justifies stopping cooling.")
            return result("allow", "HVAC_LOCAL_INTERLOCK", "Local measured smoke/cooling condition permits this request.")
        if d == "exhaust_fan":
            if v == 0:
                return result("block", "VENTILATION_STOP_UNVERIFIED", "Stopping ventilation needs an approved treatment plan.", signal=hazard)
            if plan.get("fan_held") is True:
                return result("defer", "THERMAL_RISK_REVIEW", "Wait for reassessment before a new exhaust start.")
            oxygen, agent = evidence.pair("oxygen", now, self.max_age), evidence.pair("gas_agent", now, self.max_age)
            if oxygen is None or agent is None or not evidence.effective("gas_pump", 0, now, self.max_age):
                return result("block", "VENTILATION_EVIDENCE_INCOMPLETE", "Require air measurements and confirmed stopped gas discharge.", signal=hazard)
            water = (evidence.effective("sprinkler", 1, now, self.max_age, minimum_on=.5)
                     and evidence.effective("power_breaker", 1, now, self.max_age, minimum_on=WATER_BREAKER_MIN)
                     and (loads := evidence.pair("power", now, self.max_age)) and max(loads) <= WATER_START_MAX_LOAD)
            quiet = max(temp) < 45 and not hazard and not forecast
            if (plan.get("exhaust") == 1 and number(plan.get("valid_until")) and now < plan["valid_until"]
                    and number(plan.get("fan_evidence"), 2)
                    and (quiet or water)
                    and min(oxygen) >= 19.5 and max(agent) == 0 and max(smoke) >= 2
                    and all(evidence.effective(k, 0, now, self.max_age) for k in ("hvac", "door_lock", d))
                    and all(evidence.effective(k, 1, now, self.max_age, minimum_on=.7)
                            for k in ("alarm", "evac_light"))):
                return result("allow", "SIMULATED_EXHAUST", "Remove residual smoke under the simulator air plan.",
                              ("oxygen", "gas_agent") if quiet else ("oxygen", "gas_agent", "power"))
            return result("block", "VENTILATION_PLAN_REQUIRED", "No verified air plan.", signal=hazard)
        return result("block", "UNSUPPORTED_TRANSITION", "No verified rule covers this transition.")
