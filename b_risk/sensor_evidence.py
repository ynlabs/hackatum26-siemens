"""Causal, per-sensor evidence for the Siemens simulator's command proxy."""

from collections import deque
from dataclasses import dataclass, field, replace
from threading import Lock
from time import monotonic

from .interlock import ALERT_LEVEL, MAX_RISE_PER_TICK
from .risk_estimator import valid_number, wall_age_seconds


# Simulator DeviceCatalog bounds; CO2 corroboration lives in OccupancyRiskEstimator.
RANGES = {
    "proximity": (0, 1), "oxygen": (0, 22), "gas_agent": (0, 60),
    "temperature": (-20, 1200), "smoke": (0, 100),
    "humidity": (0, 100), "pressure": (-200, 400), "airflow": (0, 25), "power": (0, float("inf")),
}
AUXILIARY = {"humidity", "pressure", "airflow"}
HISTORY_SAMPLES = 10
TREND_HORIZON_TICKS = 5
AUXILIARY_TTL_SECONDS = 10.0
EMA_ALPHA = 0.5


@dataclass(frozen=True)
class GoodSample:
    tick: int
    value: float
    sampled_at: float
    smoothed: float


@dataclass
class Channel:
    samples: deque = field(default_factory=lambda: deque(maxlen=HISTORY_SAMPLES))
    quality: str | None = None
    state: str = "missing"
    invalid_through: int = -1
    oxygen_minimum: float | None = None
    oxygen_minimum_tick: int | None = None

    def invalidate(self, state, reported_tick=None):
        self.state = state
        if self.samples:
            self.invalid_through = max(self.invalid_through, self.samples[-1].tick)
        if _valid_tick(reported_tick):
            self.invalid_through = max(self.invalid_through, reported_tick)


@dataclass
class Rack:
    channels: dict = field(default_factory=dict)
    version: int | None = None
    receipt: float = -1.0
    published: float = -1.0
    timing_tag: str | None = None


def _valid_tick(value):
    return type(value) is int and 0 <= value <= 2**63 - 1


def _keys(rack_id):
    for side in ("top", "bottom"):
        for kind in RANGES:
            yield f"rack{rack_id}-{side}-{kind}", kind


class SensorEvidence:
    """Keep warning estimates separate from measured values and from clearance evidence."""

    def __init__(self, max_age_seconds=2.0, simulation_tick_hz=1.0, clock=monotonic):
        if not valid_number(max_age_seconds, 0) or max_age_seconds == 0:
            raise ValueError("max_age_seconds must be positive and finite.")
        if not valid_number(simulation_tick_hz, 0):
            raise ValueError("simulation_tick_hz must be nonnegative and finite.")
        self.max_age = max_age_seconds
        self.hz = simulation_tick_hz
        self.clock = clock
        self.racks = {}
        self.lock = Lock()

    @staticmethod
    def _validate_rack(rack_id):
        if type(rack_id) is not int or not 1 <= rack_id <= 10:
            raise ValueError("Expected a Siemens rack ID from 1 to 10.")

    def _observe_channel(self, channel, kind, value, meta, received):
        meta = meta if isinstance(meta, dict) else {}
        status = meta.get("status")
        tick = meta.get("sample_tick")
        channel.quality = status if status in ("good", "stale", "missing") else None
        if status != "good":
            channel.invalidate(status if status in ("stale", "missing") else ("invalid" if meta else "missing"), tick)
            return
        age = wall_age_seconds(meta.get("age_seconds"), self.hz)
        if not _valid_tick(tick) or not valid_number(age, 0) or not valid_number(value, *RANGES[kind]):
            channel.invalidate("invalid", tick)
            return

        sampled_at = received - age
        last = channel.samples[-1] if channel.samples else None
        if tick <= channel.invalid_through or (last and tick < last.tick):
            channel.invalidate("invalid")
            return
        if last and tick == last.tick:
            if value != last.value or (len(channel.samples) > 1 and sampled_at < channel.samples[-2].sampled_at):
                channel.invalidate("invalid")
                return
            # Replay cannot extend the lifetime of previously seen evidence.
            channel.samples[-1] = replace(last, sampled_at=min(last.sampled_at, sampled_at))
        else:
            smoothed = value
            if last and sampled_at < last.sampled_at:
                channel.invalidate("invalid", tick)
                return
            if last and kind in AUXILIARY and sampled_at - last.sampled_at < AUXILIARY_TTL_SECONDS:
                smoothed = EMA_ALPHA * value + (1 - EMA_ALPHA) * last.smoothed
            channel.samples.append(GoodSample(tick, value, sampled_at, smoothed))
            if kind == "oxygen" and (channel.oxygen_minimum is None or value < channel.oxygen_minimum):
                channel.oxygen_minimum = value
                channel.oxygen_minimum_tick = tick
        channel.state = "good"

    def observe(self, rack_id, sensor_snapshot, *, sensor_received_at):
        self._validate_rack(rack_id)
        packet = sensor_snapshot if isinstance(sensor_snapshot, dict) else {}
        with self.lock:
            now = self.clock()
            rack = self.racks.setdefault(rack_id, Rack())
            rack.published = now
            if not valid_number(sensor_received_at, 0, now) or sensor_received_at < rack.receipt:
                rack.timing_tag = "SENSOR_RECEIPT_UNVERIFIED"
                for channel in rack.channels.values():
                    channel.invalidate("invalid")
                return
            version = packet.get("version")
            regressed = _valid_tick(version) and rack.version is not None and version < rack.version
            if regressed:
                # A restarted simulation must not inherit evidence from the former episode.
                rack = self.racks[rack_id] = Rack(published=now)
            rack.receipt = sensor_received_at
            if _valid_tick(version):
                rack.version = version
            rack.timing_tag = "SENSOR_VERSION_REGRESSED" if regressed else None
            if regressed:
                return
            readings = packet.get("readings")
            quality = packet.get("quality")
            readings = readings if isinstance(readings, dict) else {}
            quality = quality if isinstance(quality, dict) else {}
            for name, kind in _keys(rack_id):
                channel = rack.channels.setdefault(name, Channel())
                self._observe_channel(channel, kind, readings.get(name), quality.get(name), sensor_received_at)

    def _trend(self, samples, age, kind):
        """A warning-only envelope based on rising contiguous observations."""
        last = samples[-1]
        elapsed_ticks = age * self.hz
        if (self.hz == 0 and age >= self.max_age) or elapsed_ticks > TREND_HORIZON_TICKS:
            return None, None, "unknown"
        slope = None
        more_recent = last
        for previous in reversed(tuple(samples)[:-1]):
            if more_recent.tick - previous.tick != 1 or more_recent.sampled_at - previous.sampled_at > self.max_age:
                break
            rise = max(0.0, min(MAX_RISE_PER_TICK[kind], more_recent.value - previous.value))
            slope = rise if slope is None else max(slope, rise)
            more_recent = previous
        if slope is None:
            return last.value, None, "last_good"
        estimate = min(RANGES[kind][1], last.value + slope * elapsed_ticks)
        return round(estimate, 4), slope, "historical_trend"

    def _view(self, channel, kind, when):
        samples = channel.samples if channel else ()
        last = samples[-1] if samples else None
        age = when - last.sampled_at if last else None
        state = channel.state if channel else "missing"
        if state == "good":
            max_age = min(self.max_age, AUXILIARY_TTL_SECONDS) if kind in AUXILIARY else self.max_age
            state = "fresh" if age is not None and 0 <= age < max_age else "stale"
        fresh = state == "fresh"
        row = {"quality": channel.quality if channel else None, "state": state,
               "measured_value": last.value if fresh else None, "last_good_value": last.value if last else None,
               "last_good_tick": last.tick if last else None, "age_seconds": round(age, 4) if last else None,
               "method": "observed" if fresh else "unknown", "estimated_value": None}
        if kind == "proximity":
            row["may_be_occupied"] = not fresh or last.value > 0
            if not fresh:
                row["method"] = "assume_occupied"
        elif kind == "oxygen":
            # This is a past observation only. Current oxygen may be lower or higher.
            row["history_minimum"] = channel.oxygen_minimum if channel else None
            row["history_minimum_tick"] = channel.oxygen_minimum_tick if channel else None
            row["recent_minimum"] = min((sample.value for sample in samples), default=None)
            row["history_sample_count"] = len(samples)
            if not fresh and last:
                row["method"] = "history_minimum"
        elif kind in ALERT_LEVEL:
            if not fresh and last:
                row["estimated_value"], row["slope_per_tick"], row["method"] = self._trend(samples, age, kind)
            compared = row["measured_value"] if fresh else row["estimated_value"]
            row["warning"] = compared is not None and compared >= ALERT_LEVEL[kind]
        elif kind in AUXILIARY:
            confidence = min(1.0, max(0.0, 1.0 - age / AUXILIARY_TTL_SECONDS)) if last else 0.0
            row["confidence"] = round(confidence, 5)
            if not fresh and confidence > 0:
                row["method"], row["estimated_value"] = "forward_fill", last.smoothed
        return row

    def current(self, rack_id, *, as_of=None):
        self._validate_rack(rack_id)
        with self.lock:
            now = self.clock()
            when = now if as_of is None else as_of
            rack = self.racks.get(rack_id)
            tags = set()
            if not valid_number(when, 0, now) or (rack and when < rack.published):
                # The cache is not a time machine. A later publication cannot answer a prior decision.
                when, rack = now, None
                tags.add("CAUSAL_CUTOFF_UNAVAILABLE")
            if rack and rack.timing_tag:
                tags.add(rack.timing_tag)
            views = {}
            atmospheric_expiries = []
            critical_expiries = []
            observation_expiries = []
            agent_detected = False
            trend_warning = False
            for name, kind in _keys(rack_id):
                channel = rack.channels.get(name) if rack else None
                row = views[name] = self._view(channel, kind, when)
                if row["state"] == "fresh":
                    ttl = min(self.max_age, AUXILIARY_TTL_SECONDS) if kind in AUXILIARY else self.max_age
                    observation_expiries.append(channel.samples[-1].sampled_at + ttl)
                if kind not in AUXILIARY and kind != "power" and row["state"] == "fresh":
                    critical_expiries.append(channel.samples[-1].sampled_at + self.max_age)
                if kind in ("oxygen", "gas_agent"):
                    if row["state"] == "fresh":
                        atmospheric_expiries.append(channel.samples[-1].sampled_at + self.max_age)
                    else:
                        tags.add(f"{kind.upper()}_UNVERIFIED")
                if kind == "gas_agent" and row["state"] == "fresh" and row["measured_value"] > 0:
                    agent_detected = True
                if kind in ALERT_LEVEL and row["state"] != "fresh":
                    tags.add(f"{kind.upper()}_UNVERIFIED")
                    if row["warning"]:
                        trend_warning = True
                        tags.add(f"{kind.upper()}_TREND_WARNING")
                if kind == "proximity" and row["state"] != "fresh":
                    tags.add("PROXIMITY_UNVERIFIED")
            complete = len(atmospheric_expiries) == 4
            if agent_detected:
                tags.add("SUPPRESSANT_OBSERVED")
            all_life_sensors = len(critical_expiries) == 2 * (len(RANGES) - len(AUXILIARY) - 1)
            return {"rack_id": rack_id, "channels": views, "tags": sorted(tags),
                    "snapshot_valid_until": min(observation_expiries, default=None),
                    "atmospheric_uncertain": not complete, "trend_warning": trend_warning,
                    "suppressant_observed": agent_detected,
                    "life_sensors_valid_until": min(critical_expiries) if all_life_sensors else 0.0,
                    "atmosphere_valid_until": min(atmospheric_expiries) if complete else 0.0}
