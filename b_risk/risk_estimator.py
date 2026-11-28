"""Conservative per-rack occupancy evidence for the challenge simulator."""

from collections import deque
from dataclasses import dataclass, field
from math import isfinite
from threading import Lock
from time import monotonic


PROXIMITY = ("top-proximity", "bottom-proximity")
CO2 = ("top-co2", "bottom-co2")


def valid_number(value, minimum, maximum=float("inf")) -> bool:
    if type(value) not in (int, float) or not minimum <= value <= maximum:
        return False
    try:
        return isfinite(value)
    except OverflowError:
        return False


def wall_age_seconds(controller_age, tick_hz):
    """The supplied simulator reports age_seconds as elapsed simulation ticks."""
    if not valid_number(controller_age, 0):
        return None
    if controller_age == 0:
        return 0.0
    return controller_age / tick_hz if tick_hz > 0 else None


@dataclass(frozen=True)
class Sample:
    value: float
    tick: int
    expires: float


@dataclass
class RackHistory:
    version: int | None = None
    seen: dict[str, Sample] = field(default_factory=dict)
    current: dict[str, Sample] = field(default_factory=dict)
    observations: deque[float] = field(default_factory=lambda: deque(maxlen=32))
    co2: deque[tuple[float, tuple[int, int], float]] = field(default_factory=lambda: deque(maxlen=32))
    egress_start: float | None = None
    egress_last: float | None = None


class OccupancyEstimator:
    def __init__(self, max_age_seconds: float = 2.0, history_seconds: float = 30.0):
        self.max_age = max_age_seconds
        self.history_seconds = history_seconds
        self.racks: dict[int, RackHistory] = {}
        self.lock = Lock()

    def _samples(self, rack_id: int, snapshot: dict, received: float, now: float) -> dict[str, Sample]:
        readings, quality = snapshot.get("readings"), snapshot.get("quality")
        if not 0 <= now - received <= self.max_age or not isinstance(readings, dict) or not isinstance(quality, dict):
            return {}
        samples = {}
        for signal in (*PROXIMITY, *CO2):
            name = f"rack{rack_id}-{signal}"
            value, meta = readings.get(name), quality.get(name)
            upper_bound = 1 if signal in PROXIMITY else 1_000_000
            if not valid_number(value, 0, upper_bound) or not isinstance(meta, dict) or meta.get("status") != "good":
                continue
            tick, age = meta.get("sample_tick"), meta.get("age_seconds")
            if type(tick) is int and tick >= 0 and valid_number(age, 0, self.max_age):
                samples[signal] = Sample(value, tick, received + self.max_age - age)
        return samples

    def _egress(self, rack_id: int, history: RackHistory, snapshot: dict, received: float | None, now: float):
        details = snapshot.get("details")
        effective = []
        for device in ("door_lock", "evac_light"):
            row = details.get(f"rack{rack_id}-{device}") if isinstance(details, dict) else None
            value = row.get("effective") if isinstance(row, dict) else None
            if isinstance(row, dict) and row.get("faulted") is False and valid_number(value, 0, 1):
                effective.append(value)
        if received is None or not 0 <= now - received <= self.max_age or len(effective) != 2 or effective[0] > 0.01 or effective[1] < 0.99:
            history.egress_start = history.egress_last = None
            return
        if history.egress_last is not None and received < history.egress_last:
            return
        if history.egress_last is None or received - history.egress_last > self.max_age:
            history.egress_start = received
        history.egress_last = received

    def observe(self, rack_id: int, sensor_snapshot: dict, actuator_snapshot: dict,
                *, actuator_received_at: float | None = None, sensor_received_at: float | None = None) -> dict:
        with self.lock:
            now = monotonic()
            version = sensor_snapshot.get("version")
            history = self.racks.setdefault(rack_id, RackHistory())
            received = sensor_received_at if sensor_received_at is not None else now
            raw = self._samples(rack_id, sensor_snapshot, received, now)
            version_regressed = (type(version) is int and history.version is not None
                                 and version < history.version)
            tick_regressed = any(signal in history.seen and sample.tick < history.seen[signal].tick
                                 for signal, sample in raw.items())
            if version_regressed or tick_regressed:
                history = self.racks[rack_id] = RackHistory()
            if type(version) is int:
                history.version = version

            new_sample = False
            history.current = {}
            for signal, sample in raw.items():
                previous = history.seen.get(signal)
                if previous is not None and sample.tick == previous.tick:
                    if sample.value != previous.value:
                        continue
                    # Re-reading a tick can reduce its remaining lifetime, never renew it.
                    sample = Sample(sample.value, sample.tick, min(sample.expires, previous.expires))
                elif sample.expires > now:
                    new_sample = True
                history.seen[signal] = sample
                if sample.expires > now:
                    history.current[signal] = sample
            if new_sample:
                history.observations.append(now)

            if history.co2 and now - history.co2[-1][0] > self.max_age:
                history.co2.clear()
            if all(signal in history.current for signal in CO2):
                top, bottom = (history.current[signal] for signal in CO2)
                ticks = (top.tick, bottom.tick)
                if not history.co2 or all(tick > prior for tick, prior in zip(ticks, history.co2[-1][1])):
                    history.co2.append((now, ticks, (top.value + bottom.value) / 2))
            else:
                history.co2.clear()
            self._egress(rack_id, history, actuator_snapshot, actuator_received_at, now)
            return self._estimate(rack_id, history, now)

    def _estimate(self, rack_id: int, history: RackHistory, now: float) -> dict:
        samples = {name: sample for name, sample in history.current.items() if sample.expires > now}
        proximity = [samples[name].value for name in PROXIMITY if name in samples]
        presence = any(value > 0 for value in proximity)
        evidence = ["FRESH_PROXIMITY_INDICATES_PRESENCE" if presence else "NO_VERIFIED_CLEARANCE"]
        if len(proximity) < len(PROXIMITY):
            evidence.append("PROXIMITY_EVIDENCE_INCOMPLETE")

        egress = history.egress_last is not None and now - history.egress_last <= self.max_age
        if egress:
            evidence.append("UNLOCKED_DOOR_AND_LIT_EGRESS_OBSERVED")

        co2 = [mean for observed, _, mean in history.co2 if now - observed <= self.history_seconds]
        co2_delta = None
        if len(co2) > 1 and all(name in samples for name in CO2):
            co2_delta = round(co2[-1] - co2[0], 3)
            evidence.append("CO2_TREND_IS_CONTEXT_ONLY")

        return {
            "rack_id": rack_id,
            "status": "presence_indicated" if presence else "possibly_occupied",
            "occupancy_cannot_be_excluded": True,
            "sample_count": sum(now - observed <= self.history_seconds for observed in history.observations),
            "occupancy_samplejiuzongs": {
                f"rack{rack_id}-{name}": {"measured": sample.value, "sample_tick": sample.tick}
                for name, sample in samples.items()
            },
            "evidence": evidence,
            "egress_observed": egress,
            "egress_observed_seconds": round(history.egress_last - history.egress_start, 3) if egress else 0.0,
            "co2_delta": co2_delta,
        }

    def current(self, rack_id: int) -> dict:
        with self.lock:
            return self._estimate(rack_id, self.racks.get(rack_id) or RackHistory(), monotonic())
