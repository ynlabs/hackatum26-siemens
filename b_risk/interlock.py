"""Rack evidence and short warning forecasts for the Siemens simulator."""

from dataclasses import dataclass, field
from threading import Lock
from time import monotonic

from .risk_estimator import OccupancyEstimator, valid_number


# These are alert levels for the simulator's dashboard. They are not a plant model.
ALERT_LEVEL = {"temperature": 60.0, "smoke": 20.0}
MAX_RISE_PER_TICK = {"temperature": 10.0, "smoke": 8.0}
SIGNALS = ("alarm", "evac_light", "door_lock")
HORIZON_TICKS = 3
EGRESS_WINDOW_SECONDS = 8.0
WARNING_EFFECTIVE_MIN = 0.7
# Engineering pre-alert margins, not official lethal or fire thresholds.
# These only request evacuation signals; they do not grant isolation or water.
EARLY_WARNING_LEVEL = {"temperature": 55.0, "smoke": 15.0}


def water_isolation_observed(rack, feedback, channels, *, max_load=0.25):
    return water_isolation_evidence(rack, feedback, channels, max_load=max_load)["confirmed"]


def water_isolation_evidence(rack, feedback, channels, *, max_load=0.25):
    """Explain every unmet electrical interlock using the same inputs as B.

    This is only an electrical check, not a complete sprinkler permission.
    Hazard, freshness, proposal history and C review remain required.
    """
    breaker = feedback.get("power_breaker", {})
    reasons = []
    if (breaker.get("faulted") is None or breaker.get("commanded") not in (0, 1)
            or not valid_number(breaker.get("effective"), 0, 1)):
        reasons.append("BREAKER_FEEDBACK_UNAVAILABLE")
    if breaker.get("faulted") is True:
        reasons.append("BREAKER_FAULTED")
    elif breaker.get("faulted") is not False and "BREAKER_FEEDBACK_UNAVAILABLE" not in reasons:
        reasons.append("BREAKER_FEEDBACK_UNAVAILABLE")
    if breaker.get("commanded") != 1:
        reasons.append("BREAKER_NOT_REQUESTED")
    if valid_number(breaker.get("effective"), 0, 1) and breaker["effective"] < .95:
        reasons.append("BREAKER_EFFECTIVE_LOW")
    power = {}
    for side in ("top", "bottom"):
        row = channels.get(f"rack{rack}-{side}-power", {})
        value = row.get("measured_value")
        fresh = row.get("state") == "fresh" and valid_number(value, 0)
        power[side] = {"state": row.get("state"), "measured_value": value,
                       "maximum": max_load, "satisfied": fresh and value <= max_load}
        if not fresh:
            reasons.append(f"POWER_{side.upper()}_UNAVAILABLE")
        elif value > max_load:
            reasons.append(f"POWER_{side.upper()}_TOO_HIGH")
    breaker_evidence = {key: breaker.get(key) for key in ("commanded", "effective", "faulted")}
    if valid_number(breaker.get("health"), 0, 1):
        breaker_evidence["health"] = breaker["health"]
    return {"confirmed": not reasons, "reason_codes": reasons,
            "breaker": breaker_evidence,
            "minimum_breaker_effective": .95, "power": power}


@dataclass(frozen=True)
class Reading:
    tick: int
    value: float
    received_at: float
    expires_at: float


@dataclass
class RackEvidence:
    version: int | None = None
    latest: dict[str, Reading] = field(default_factory=dict)
    prior: dict[str, Reading] = field(default_factory=dict)
    valid: set[str] = field(default_factory=set)
    actuators: dict = field(default_factory=dict)
    actuators_at: float | None = None
    egress_start: float | None = None
    egress_last: float | None = None


class RiskInterlock:
    def __init__(self, max_age_seconds: float = 2.0, *, horizon_ticks: int = HORIZON_TICKS):
        if type(horizon_ticks) is not int or horizon_ticks < 1:
            raise ValueError("horizon_ticks must be a positive integer.")
        self.horizon_ticks = horizon_ticks
        self.max_age = max_age_seconds
        self.occupancy = OccupancyEstimator(max_age_seconds)
        self.racks: dict[int, RackEvidence] = {}
        self.lock = Lock()

    def _fresh(self, received_at: float | None, now: float) -> bool:
        return received_at is not None and 0 <= now - received_at < self.max_age

    def _readings(self, rack_id: int, snapshot: dict, received: float, now: float) -> dict[str, Reading]:
        readings, quality = snapshot.get("readings"), snapshot.get("quality")
        if not self._fresh(received, now) or not isinstance(readings, dict) or not isinstance(quality, dict):
            return {}
        found = {}
        for kind in ALERT_LEVEL:
            for side in ("top", "bottom"):
                name = f"rack{rack_id}-{side}-{kind}"
                meta, value = quality.get(name), readings.get(name)
                minimum = -100 if kind == "temperature" else 0
                if not isinstance(meta, dict) or meta.get("status") != "good" or not valid_number(value, minimum):
                    continue
                tick, age = meta.get("sample_tick"), meta.get("age_seconds")
                if type(tick) is int and tick >= 0 and valid_number(age, 0, self.max_age):
                    found[name] = Reading(tick, value, received, received + self.max_age - age)
        return found

    def _update_readings(self, rack: RackEvidence, found: dict[str, Reading], now: float) -> None:
        valid = set()
        for name, reading in found.items():
            previous = rack.latest.get(name)
            if previous is not None and previous.tick == reading.tick:
                if previous.value != reading.value:
                    rack.prior.pop(name, None)
                    continue
                reading = Reading(reading.tick, reading.value, previous.received_at,
                                  min(previous.expires_at, reading.expires_at))
            else:
                gap = reading.tick - previous.tick if previous is not None else 0
                if (previous is not None and name in rack.valid and 0 < gap <= 4
                        and reading.received_at - previous.received_at <= self.max_age):
                    rack.prior[name] = previous
                else:
                    rack.prior.pop(name, None)
            rack.latest[name] = reading
            if reading.expires_at > now:
                valid.add(name)
        rack.valid = valid

    def _feedback(self, rack_id: int, rack: RackEvidence, now: float) -> dict:
        if not self._fresh(rack.actuators_at, now):
            return {}
        details = rack.actuators.get("details")
        if not isinstance(details, dict):
            return {}
        feedback = {}
        for device in (*SIGNALS, "power_breaker", "gas_pump", "sprinkler", "hvac", "exhaust_fan"):
            row = details.get(f"rack{rack_id}-{device}")
            if not isinstance(row, dict):
                continue
            commanded, effective, faulted = row.get("commanded"), row.get("effective"), row.get("faulted")
            if not valid_number(effective, 0, 1) or type(faulted) is not bool:
                continue
            feedback[device] = {"commanded": commanded if valid_number(commanded, 0, 1) else None,
                                "effective": effective, "faulted": faulted}
            if valid_number(row.get("health"), 0, 1):
                feedback[device]["health"] = row["health"]
        return feedback

    @staticmethod
    def _egress_confirmed(feedback: dict) -> bool:
        if not all(device in feedback and not feedback[device]["faulted"] for device in SIGNALS):
            return False
        return (feedback["door_lock"]["commanded"] == 0 and feedback["door_lock"]["effective"] <= 0.01
                and all(feedback[d]["commanded"] == 1 and feedback[d]["effective"] >= WARNING_EFFECTIVE_MIN
                        for d in ("alarm", "evac_light")))

    def observe(self, rack_id: int, sensor_snapshot: dict, actuator_snapshot: dict, *,
                sensor_received_at: float | None = None, actuator_received_at: float | None = None) -> dict:
        with self.lock:
            now = monotonic()
            received = now if sensor_received_at is None else sensor_received_at
            rack = self.racks.setdefault(rack_id, RackEvidence())
            version = sensor_snapshot.get("version")
            found = self._readings(rack_id, sensor_snapshot, received, now)
            if ((type(version) is int and rack.version is not None and version < rack.version)
                    or any(name in rack.latest and reading.tick < rack.latest[name].tick
                           for name, reading in found.items())):
                rack = self.racks[rack_id] = RackEvidence()
            if type(version) is int:
                rack.version = version
            self._update_readings(rack, found, now)
            if actuator_received_at is None or (rack.actuators_at is None or actuator_received_at >= rack.actuators_at):
                rack.actuators, rack.actuators_at = actuator_snapshot, actuator_received_at
            occupancy = self.occupancy.observe(rack_id, sensor_snapshot, actuator_snapshot,
                                               sensor_received_at=received, actuator_received_at=actuator_received_at)
            if (occupancy["status"] != "possibly_occupied"
                    or "PROXIMITY_EVIDENCE_INCOMPLETE" in occupancy["evidence"]
                    or len(rack.valid) < 4
                    or any(rack.latest[name].value >= ALERT_LEVEL[name.rsplit("-", 1)[-1]] for name in rack.valid)
                    or not self._egress_confirmed(self._feedback(rack_id, rack, now))):
                rack.egress_start = rack.egress_last = None
            elif actuator_received_at is not None:
                evidence_at = min(received, actuator_received_at)
                if rack.egress_last is None or evidence_at - rack.egress_last > self.max_age:
                    rack.egress_start = evidence_at
                if rack.egress_last is None or evidence_at > rack.egress_last:
                    rack.egress_last = evidence_at
            return self._summary(rack_id, rack, occupancy, now)

    def _summary(self, rack_id: int, rack: RackEvidence, occupancy: dict, now: float) -> dict:
        conditions = {}
        for name in sorted(rack.valid):
            reading = rack.latest[name]
            if reading.expires_at <= now:
                continue
            kind = name.rsplit("-", 1)[-1]
            previous = rack.prior.get(name)
            projected = None
            rise = None
            if previous is not None and previous.tick < reading.tick:
                rise = (reading.value - previous.value) / (reading.tick - previous.tick)
                projected = round(reading.value + self.horizon_ticks * max(0, min(rise, MAX_RISE_PER_TICK[kind])), 3)
            conditions[name] = {"measured": reading.value, "projected": projected,
                                "rise_per_tick": rise, "alert_at": ALERT_LEVEL[kind], "sample_tick": reading.tick}
        active = any(row["measured"] >= row["alert_at"] for row in conditions.values())
        early_warning = any(row["measured"] >= EARLY_WARNING_LEVEL[name.rsplit("-", 1)[-1]]
                            for name, row in conditions.items())
        forecast = any(row["projected"] is not None and row["measured"] < row["alert_at"] <= row["projected"]
                       for row in conditions.values())
        # Earlier than a single alert threshold, but corroborated by two distinct instruments.
        smoke = [v for k, v in conditions.items() if k.endswith("-smoke")]
        heat = [v for k, v in conditions.items() if k.endswith("-temperature")]
        early_fire = (any(v["measured"] >= 2 for v in smoke)
                      and any(v["measured"] >= 45 for v in heat))
        feedback = self._feedback(rack_id, rack, now)
        egress_unconfirmed = not self._egress_confirmed(feedback)
        window = 0.0
        if (not egress_unconfirmed and self._fresh(rack.egress_last, now) and rack.egress_start is not None):
            window = round(rack.egress_last - rack.egress_start, 3)
        evidence = list(occupancy["evidence"])
        if len(conditions) < 4:
            evidence.append("HAZARD_OBSERVATIONS_INCOMPLETE")
        if active:
            evidence.append("SIMULATOR_WARNING_LEVEL_REACHED")
        if early_warning:
            evidence.append("EARLY_EVACUATION_WARNING")
        if forecast:
            evidence.append("TREND_CROSSES_SIMULATOR_WARNING_LEVEL")
        if egress_unconfirmed:
            evidence.append("EGRESS_EFFECTIVE_STATE_UNCONFIRMED")
        return {**occupancy, "evidence": evidence, "observation_fresh": bool(conditions),
                "hazard_active": active, "hazard_projected": forecast, "early_fire_evidence": early_fire,
                "early_warning": early_warning,
                "hazard_valid_until": min((rack.latest[k].expires_at for k in conditions), default=None),
                "feedback_valid_until": rack.actuators_at + self.max_age if feedback else None,
                "egress_unconfirmed": egress_unconfirmed, "signals": feedback,
                "occupancy_latch": (window < EGRESS_WINDOW_SECONDS or active or forecast or len(conditions) < 4
                                    or occupancy["status"] == "presence_indicated"
                                    or "PROXIMITY_EVIDENCE_INCOMPLETE" in occupancy["evidence"]),
                "egress_window_seconds": window,
                "projection": {"horizon_ticks": self.horizon_ticks, "signals": conditions}}

    def current(self, rack_id: int, *, timeout: float = 0.05) -> dict:
        if not self.lock.acquire(timeout=timeout):
            raise TimeoutError("Risk cache is busy.")
        try:
            return self._summary(rack_id, self.racks.get(rack_id) or RackEvidence(),
                                 self.occupancy.current(rack_id), monotonic())
        finally:
            self.lock.release()
