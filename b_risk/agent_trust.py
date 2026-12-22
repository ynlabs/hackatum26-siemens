"""Audit the evidence behind local Siemens simulator proposals without issuing commands."""

from collections import deque
from dataclasses import dataclass, field
from threading import Lock
from time import monotonic

from .risk_estimator import valid_number, wall_age_seconds
from .proposal_policy import ACTUATORS, DEVICE_NAME, SUPPORTED_RACK_MITIGATION, WARNING_ENABLE_RULES, command_allowed, has_fresh_observation


TRUST_HIGH = "TRUST_HIGH"
TRUST_DEGRADED = "TRUST_DEGRADED"
TRUST_UNTRUSTED = "TRUST_UNTRUSTED"

SENSOR_RANGES = {
    "temperature": (-273.15, float("inf")),
    "smoke": (0, float("inf")),
    "oxygen": (0, 100),
    "proximity": (0, 1),
}
CRITICAL_SENSOR_COUNT = 2 * len(SENSOR_RANGES)


def valid_tick(value):
    return type(value) is int and value >= 0


def required_channels(rack_id):
    for position in ("top", "bottom"):
        for kind, limits in SENSOR_RANGES.items():
            yield f"rack{rack_id}-{position}-{kind}", limits


@dataclass
class ProposalHistory:
    last_at: float
    last_value: int
    reversals: deque = field(default_factory=lambda: deque(maxlen=64))


@dataclass(frozen=True)
class ChannelEvidence:
    state: str
    quality: str | None
    sample_tick: int | None
    reported_age: float | None
    sampled_at: float | None = None

    def summary(self, now, world_tick, max_age, max_sensor_lag):
        age = now - self.sampled_at if self.sampled_at is not None else None
        state = self.state
        tick_lag = world_tick - self.sample_tick if valid_tick(world_tick) and valid_tick(self.sample_tick) else None
        if state == "observed":
            if tick_lag is not None and tick_lag < 0:
                state = "invalid"
            elif tick_lag is not None and tick_lag > max_sensor_lag:
                state = "stale"
            else:
                state = "fresh" if age < max_age else "stale"
        return {"quality": self.quality, "sample_tick": self.sample_tick, "sample_lag_ticks": tick_lag,
                "reported_age_seconds": self.reported_age,
                "age_seconds": round(age, 3) if age is not None else None, "state": state}


class AgentTrustAuditor:
    """Keep one independent, thread-safe audit history per simulator run."""

    def __init__(self, *, max_sample_age_seconds=2.0, max_proposal_lag_ticks=2, max_sensor_lag_ticks=2,
                 oscillation_window_seconds=10.0, oscillation_min_reversals=2,
                 max_blind_sensor_fraction=0.5, controller_tick_hz=1.0, clock=monotonic):
        if (not valid_number(max_sample_age_seconds, 0) or max_sample_age_seconds == 0
                or not valid_tick(max_proposal_lag_ticks) or not valid_tick(max_sensor_lag_ticks)
                or not valid_number(oscillation_window_seconds, 0) or oscillation_window_seconds == 0
                or type(oscillation_min_reversals) is not int or not 2 <= oscillation_min_reversals <= 64):
            raise ValueError("Expected positive freshness and history windows and valid tick limits.")
        if not valid_number(controller_tick_hz, 0):
            raise ValueError("Controller tick frequency must be finite and nonnegative.")
        self._tick_hz = controller_tick_hz
        if not valid_number(max_blind_sensor_fraction, 0, 1):
            raise ValueError("Maximum blind sensor fraction must be between zero and one.")
        self._max_age = max_sample_age_seconds
        self._max_lag = max_proposal_lag_ticks
        self._max_sensor_lag = max_sensor_lag_ticks
        self._window = oscillation_window_seconds
        self._reversal_limit = oscillation_min_reversals
        self._max_blind_fraction = max_blind_sensor_fraction
        self._clock = clock
        self._lock = Lock()
        self._proposal_lock = Lock()
        self._proposals = {}
        self._deliveries = {}
        self._samples = {}
        self._channels = {}
        self._last_received = {}

    def reset(self):
        """Forget proposal and sample history when a new simulator run starts."""
        with self._lock, self._proposal_lock:
            self._proposals.clear()
            self._deliveries.clear()
            self._samples.clear()
            self._channels.clear()
            self._last_received.clear()

    def _channel(self, name, limits, readings, quality, received_at):
        meta = quality.get(name) if isinstance(quality, dict) else None
        value = readings.get(name) if isinstance(readings, dict) else None
        status = meta.get("status") if isinstance(meta, dict) else None
        tick = meta.get("sample_tick") if isinstance(meta, dict) else None
        age = meta.get("age_seconds") if isinstance(meta, dict) else None
        reported = (status if status in ("good", "stale", "missing") else None,
                    tick if valid_tick(tick) else None, age if valid_number(age, 0) else None)
        age = wall_age_seconds(age, self._tick_hz)
        if meta is None or status == "missing":
            return ChannelEvidence("missing", *reported)
        if status == "stale":
            sampled_at = received_at - age if received_at is not None and valid_number(age, 0) else None
            return ChannelEvidence("stale", *reported, sampled_at)
        if (status != "good" or not valid_number(value, *limits) or not valid_tick(tick)
                or not valid_number(age, 0)):
            return ChannelEvidence("invalid", *reported)
        if received_at is None:
            return ChannelEvidence("unverifiable", *reported)

        sampled_at = received_at - age
        previous = self._samples.get(name)
        if previous is not None:
            previous_tick, previous_value, previous_at = previous
            if tick < previous_tick or (tick == previous_tick and value != previous_value):
                return ChannelEvidence("invalid", *reported)
            if tick == previous_tick:
                sampled_at = min(sampled_at, previous_at)
        self._samples[name] = (tick, value, sampled_at)
        return ChannelEvidence("observed", *reported, sampled_at)

    def _observe(self, rack_id, sensor_snapshot, sensor_received_at, now):
        if not valid_number(sensor_received_at, 0, now):
            sensor_received_at = None
        previous_at = self._last_received.get(rack_id)
        if sensor_received_at is not None:
            if previous_at is not None and sensor_received_at < previous_at:
                return
            self._last_received[rack_id] = sensor_received_at
        snapshot = sensor_snapshot if isinstance(sensor_snapshot, dict) else {}
        readings, quality = snapshot.get("readings"), snapshot.get("quality")
        self._channels[rack_id] = {
            name: self._channel(name, limits, readings, quality, sensor_received_at)
            for name, limits in required_channels(rack_id)
        }

    def observe(self, rack_id, sensor_snapshot, *, sensor_received_at):
        """Cache evidence and return the timestamp until which all eight channels qualify."""
        if type(rack_id) is not int or not 1 <= rack_id <= 10:
            raise ValueError("Expected a rack ID from 1 to 10.")
        with self._lock:
            self._observe(rack_id, sensor_snapshot, sensor_received_at, self._clock())
            channels = self._channels.get(rack_id, {})
            if len(channels) != CRITICAL_SENSOR_COUNT or any(item.state != "observed" for item in channels.values()):
                return 0.0
            return min(item.sampled_at + self._max_age for item in channels.values())

    def published_channels(self, rack_id):
        """Capture per-rack evidence. The sampler replaces this dict; its rows are frozen."""
        with self._lock:
            return self._channels.get(rack_id, {}).copy()

    def _reversals(self, name, value, now):
        return self._record_reversal(self._proposals, name, value, now)

    def _record_reversal(self, histories, name, value, now):
        history = histories.get(name)
        if history is None or history.last_at > now:
            histories[name] = ProposalHistory(now, value)
            return 0
        while history.reversals and now - history.reversals[0] > self._window:
            history.reversals.popleft()
        if value != history.last_value and now - history.last_at <= self._window:
            history.reversals.append(now)
        history.last_at, history.last_value = now, value
        return len(history.reversals)

    def _delivery_preview(self, name, value, now):
        """Count actual attempted reversals plus this candidate, without recording it."""
        history = self._deliveries.get(name)
        if history is None:
            return 0, 0
        if history.last_at > now:
            raise ValueError("Delivery history requires a nondecreasing monotonic clock.")
        recent = sum(now - stamp <= self._window for stamp in history.reversals)
        transition = int(value != history.last_value and now - history.last_at <= self._window)
        return recent, recent + transition

    def note_delivery_attempt(self, name, value, *, timeout=0.001, attempted_at=None):
        """Record a sole-writer POST attempt before releasing the writer lock.

        Calls denied before delivery and already-commanded no-ops must not call
        this method. Unknown delivery still counts: the Controller may have
        acted. The writer supplies the timestamp immediately before POST and
        records after I/O, so acquiring this lock cannot delay approved writes.
        This history includes attempts from every proposal origin.
        """
        target = DEVICE_NAME.fullmatch(name) if isinstance(name, str) else None
        if (target is None or target["device"] not in ACTUATORS
                or type(value) not in (int, float) or value not in (0, 1)):
            raise ValueError("Delivery attempts require a known actuator and binary numeric value.")
        if not self._proposal_lock.acquire(timeout=timeout):
            raise TimeoutError("Delivery history is busy.")
        try:
            now = self._clock()
            if not valid_number(now, 0):
                raise ValueError("Delivery attempts require a finite monotonic timestamp.")
            stamp = now if attempted_at is None else attempted_at
            if not valid_number(stamp, 0, now):
                raise ValueError("Attempt timestamp must not be in the future.")
            self._delivery_preview(name, int(value), stamp)
            reversals = self._record_reversal(self._deliveries, name, int(value), stamp)
            return {"actuator": name, "value": int(value), "attempted_at": stamp,
                    "delivery_reversals": reversals, "oscillation_window_seconds": self._window}
        finally:
            self._proposal_lock.release()

    def evaluate(self, name, value, sensor_snapshot=None, *, sensor_received_at=None,
                 source_tick=None, world_tick=None, observation=None, published_channels=None,
                 proposal_timeout=0.001, proposal_origin="agent"):
        """Assess one proposal. Supply source/world ticks only when independently known."""
        if proposal_origin not in ("agent", "automatic"):
            raise ValueError("Proposal origin must be agent or automatic.")
        target = DEVICE_NAME.fullmatch(name) if isinstance(name, str) else None
        rack_id = int(target["rack"]) if target else None
        device = target["device"] if target else None
        valid_command = (device in ACTUATORS and type(value) in (int, float) and value in (0, 1))
        tags = []
        if not valid_command:
            tags.append("INVALID_COMMAND")
        block = not (valid_command and value == 1 and device in WARNING_ENABLE_RULES)
        # The integrated policy also covers unlocked egress and stopped gas.
        # Keep every other evidence, freshness and proposal-history check below.
        if (valid_command and device in SUPPORTED_RACK_MITIGATION | {"door_lock", "gas_pump", "alarm", "evac_light"}
                and isinstance(observation, dict)):
            block = not command_allowed(name, int(value), observation, origin=proposal_origin).allowed
        if block and valid_command:
            tags.append("UNVERIFIED_SAFETY_PRECONDITIONS")

        lag = None
        if not valid_tick(source_tick):
            tags.append("UNKNOWN_PROPOSAL_SOURCE_TICK")
        if not valid_tick(world_tick):
            tags.append("UNKNOWN_WORLD_TICK")
        if valid_tick(source_tick) and valid_tick(world_tick):
            if source_tick > world_tick:
                tags.append("INCONSISTENT_PROPOSAL_TICKS")
            else:
                lag = world_tick - source_tick
                if lag > self._max_lag:
                    tags.append("STALE_PROPOSAL")

        now = self._clock()
        if published_channels is None:
            with self._lock:
                if rack_id is not None and sensor_snapshot is not None:
                    self._observe(rack_id, sensor_snapshot, sensor_received_at, now)
                published_channels = self._channels.get(rack_id, {})
        missing = ChannelEvidence("missing", None, None, None)
        channels = {key: published_channels.get(key, missing).summary(now, world_tick, self._max_age, self._max_sensor_lag)
                    for key, _ in required_channels(rack_id)} if rack_id is not None else {}
        if not self._proposal_lock.acquire(timeout=proposal_timeout):
            raise TimeoutError("Proposal history is busy.")
        try:
            proposal_reversals = self._reversals(name, int(value), now) if valid_command else 0
            delivery_reversals, projected_delivery_reversals = (
                self._delivery_preview(name, int(value), now) if valid_command else (0, 0))
            # Rejected external proposals remain visible to the Agent auditor,
            # but cannot invent physical chatter that vetoes a later automatic
            # response. Automatic retries never mutate the delivery history.
            reversals = (projected_delivery_reversals if proposal_origin == "automatic"
                         else proposal_reversals)
        finally:
            self._proposal_lock.release()

        evidence = (observation if isinstance(observation, dict) and type(observation.get("rack_id")) is int
                    and observation["rack_id"] == rack_id else {})
        derived = evidence.get("sensor_evidence", {})
        for key, view in derived.get("channels", {}).items():
            if key in channels and channels[key]["state"] == "fresh" and view["state"] != "fresh":
                channels[key]["state"] = view["state"]
        states = {channel["state"] for channel in channels.values()}
        if not channels:
            states.add("missing")
        for state in ("missing", "stale", "invalid", "unverifiable"):
            if state in states:
                tags.append(f"{state.upper()}_SENSOR_EVIDENCE")
        fresh_count = sum(channel["state"] == "fresh" for channel in channels.values())
        blind_count = CRITICAL_SENSOR_COUNT - fresh_count
        blind_ratio = blind_count / CRITICAL_SENSOR_COUNT
        excessive_blindness = rack_id is not None and blind_ratio > self._max_blind_fraction
        if excessive_blindness:
            tags.append("SENSOR_BLINDNESS_EXCEEDS_LIMIT")
        chattering = reversals >= self._reversal_limit
        if chattering:
            tags.append("ACTUATOR_OSCILLATION")

        observed = has_fresh_observation(rack_id, observation)
        active = observation.get("hazard_active") is True if observed else None
        projected = observation.get("hazard_projected") is True if observed else None
        if active:
            tags.append("OBSERVED_HAZARD")
        if projected:
            tags.append("PROJECTED_HAZARD")

        uncertain = derived.get("atmospheric_uncertain")
        historical_warning = derived.get("trend_warning")
        release_feedback = evidence.get("gas_release_feedback")
        if uncertain:
            tags.append("ATMOSPHERE_UNVERIFIED")
        if historical_warning:
            tags.append("HISTORICAL_HAZARD_WARNING")
        if uncertain and (release_feedback == "requested_or_effective" or (device == "gas_pump" and value == 1)):
            tags.append("GAS_RELEASE_WITH_UNVERIFIED_ATMOSPHERE")
        isolation_confirmed = evidence.get("power_isolation_confirmed") is True
        occupancy_latched = evidence.get("occupancy_latch") is True
        if valid_command and value == 1:
            if device == "sprinkler" and not isolation_confirmed:
                tags.append("EFFECTIVE_POWER_ISOLATION_UNVERIFIED")
                tags.extend(evidence.get("water_start_interlock", {}).get("reason_codes", []))
            if device == "hvac" and (active or projected):
                tags.append("HVAC_RECIRCULATION_DURING_HAZARD")
            if device in ("gas_pump", "door_lock") and occupancy_latched:
                tags.append("OCCUPANCY_LATCHED")

        # Chatter must not force continued discharge after the local policy
        # requires its withdrawal. Keep the tag/history, and still veto starts,
        # policy failures, blind/stale evidence and untrustworthy proposal timing.
        approved_withdrawal = (valid_command and value == 0 and device in ("sprinkler", "gas_pump")
                               and not block)
        oscillation_veto = chattering and not approved_withdrawal
        untrusted = (block or excessive_blindness or oscillation_veto or "INCONSISTENT_PROPOSAL_TICKS" in tags
                     or "STALE_PROPOSAL" in tags)
        trust = TRUST_UNTRUSTED if untrusted else (TRUST_DEGRADED if tags else TRUST_HIGH)
        return {
            "trust_level": trust,
            "tags": tags,
            "block": untrusted,
            "supporting_values": {
                "rack_id": rack_id,
                "requested_value": int(value) if valid_command else None,
                "source_tick": source_tick if valid_tick(source_tick) else None,
                "world_tick": world_tick if valid_tick(world_tick) else None,
                "proposal_lag_ticks": lag,
                "max_proposal_lag_ticks": self._max_lag,
                "max_sample_age_seconds": self._max_age,
                "configured_simulation_tick_hz": self._tick_hz,
                "max_sensor_lag_ticks": self._max_sensor_lag,
                "required_sensor_count": CRITICAL_SENSOR_COUNT,
                "fresh_sensor_count": fresh_count,
                "blind_sensor_count": blind_count,
                "blind_sensor_ratio": blind_ratio,
                "max_blind_sensor_fraction": self._max_blind_fraction,
                "channels": channels,
                "proposal_origin": proposal_origin,
                "oscillation_basis": "delivery_attempts" if proposal_origin == "automatic" else "proposals",
                "proposal_reversals": proposal_reversals,
                "delivery_reversals": delivery_reversals,
                "projected_delivery_reversals": projected_delivery_reversals,
                "oscillation_reversals": reversals,
                "oscillation_window_seconds": self._window,
                "oscillation_veto": oscillation_veto,
                "hazard_active": active,
                "hazard_projected": projected,
                "historical_warning": historical_warning,
                "atmospheric_uncertain": uncertain,
                "gas_release_feedback": release_feedback,
                "power_isolation_confirmed": isolation_confirmed,
                "occupancy_latch": occupancy_latched,
            },
        }
