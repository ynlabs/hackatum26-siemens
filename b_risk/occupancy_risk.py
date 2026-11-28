"""Estimate conservative occupancy risk from Siemens simulator observations."""

from collections import deque
from .interlock import WARNING_EFFECTIVE_MIN
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from threading import Lock
from time import monotonic

from .risk_estimator import CO2, PROXIMITY, valid_number


RACK_IDS = range(1, 11)
CO2_TREND_SAMPLES = 10
CORROBORATION_SECONDS = 15.0
_CLOCK_CHANNELS = frozenset(
    f"rack{rack}-{side}-{kind}" for rack in RACK_IDS for side in ("top", "bottom")
    for kind in ("proximity", "co2", "temperature", "smoke", "oxygen")
)


@dataclass(frozen=True)
class _Sample:
    value: float
    tick: int
    expires_at: float


@dataclass
class _Visibility:
    # The plant clock advances independently of GET frequency. It is only an observation marker.
    tick: int | None = None
    tick_until: float = 0.0
    missing: tuple[str, ...] = PROXIMITY
    missing_ticks: int = 0
    gap_follows_good: bool = False
    paired_display: str | None = None
    paired_until: float = 0.0
    zero_side_until: float = 0.0
    peer_clear_until: float = 0.0
    flat_co2_until: float = 0.0
    prior_co2: tuple | None = None
    checked_tick: int | None = None
    window_start: float | None = None
    window_elapsed: float = 0.0
    window_co2: tuple = ()
    window_valid_until: float = 0.0

    def restart_window(self):
        self.window_start = None
        self.window_co2 = ()
        self.window_elapsed = self.window_valid_until = 0.0


@dataclass
class _RackEvidence:
    version: int | None = None
    seen: dict[str, _Sample] = field(default_factory=dict)
    co2_history: dict[str, deque[_Sample]] = field(default_factory=dict)
    last_indications: dict[str, _Sample] = field(default_factory=dict)
    sensor_received_at: float | None = None
    actuator_received_at: float | None = None
    observed_until: float = 0.0
    presence_until: float = 0.0
    co2_rise_until: float = 0.0
    egress_until: float = 0.0
    trusted_until: float = 0.0
    zero_ticks: int = 0
    zero_anchor: tuple[int | None, ...] = (None, None)
    evidence: tuple[str, ...] = ()
    visibility: _Visibility = field(default_factory=_Visibility)
    invalid_through: dict[str, int] = field(default_factory=dict)
    fire_context: bool | None = None


class OccupancyRiskEstimator:
    """Track a heuristic occupancy risk, with stale evidence conservatively latched."""

    def __init__(self, max_age_seconds: float = 2.0, *, minimum_zero_ticks: int = 10,
                 decay_ticks: int = 4, egress_ticks_by_rack: Mapping[int, int] | None = None,
                 neighbors: Mapping[int, Iterable[int]] | None = None, co2_rise_ppm: float = 25.0,
                 rescue_window_seconds: float = 12.0):
        if not valid_number(max_age_seconds, 0) or max_age_seconds <= 0:
            raise ValueError("max_age_seconds must be finite and positive.")
        if not valid_number(co2_rise_ppm, 0) or co2_rise_ppm <= 0:
            raise ValueError("co2_rise_ppm must be finite and positive.")
        self.max_age = max_age_seconds
        self.minimum_zero_ticks = self._positive_ticks(minimum_zero_ticks)
        self.decay_ticks = self._positive_ticks(decay_ticks)
        self.co2_rise_ppm = co2_rise_ppm
        if not valid_number(rescue_window_seconds, 0) or rescue_window_seconds <= 0:
            raise ValueError("rescue_window_seconds must be finite and positive.")
        self.rescue_window_seconds = rescue_window_seconds
        self.egress_ticks = {self._rack_id(rack): self._positive_ticks(ticks)
                             for rack, ticks in (egress_ticks_by_rack or {}).items()}
        self.neighbors = {self._rack_id(source): frozenset(self._rack_id(target) for target in targets) - {source}
                          for source, targets in (neighbors or {}).items()}
        self.sources = {rack: sorted(source for source, targets in self.neighbors.items() if rack in targets)
                        for rack in RACK_IDS}
        self._racks: dict[int, _RackEvidence] = {}
        self._lock = Lock()

    @staticmethod
    def _rack_id(rack: int) -> int:
        if type(rack) is not int or rack not in RACK_IDS:
            raise ValueError("Expected a simulator rack ID from 1 to 10.")
        return rack

    @staticmethod
    def _positive_ticks(ticks: int) -> int:
        if type(ticks) is not int or ticks < 1:
            raise ValueError("Evidence windows must contain at least one tick.")
        return ticks

    def _receipt_fresh(self, received: float | None, now: float) -> bool:
        return valid_number(received, 0) and 0 <= now - received < self.max_age

    def _frame_marker(self, sensors, received, now):
        readings, qualities = sensors.get("readings"), sensors.get("quality")
        if not self._receipt_fresh(received, now) or not isinstance(readings, Mapping) or not isinstance(qualities, Mapping):
            return None, 0.0
        newest, deadline = None, 0.0
        for name, meta in qualities.items():
            if name not in _CLOCK_CHANNELS or not isinstance(meta, Mapping) or meta.get("status") != "good":
                continue
            tick, age = meta.get("sample_tick"), meta.get("age_seconds")
            if type(tick) is not int or tick < 0 or not valid_number(age, 0, self.max_age):
                continue
            if not valid_number(readings.get(name), -273.15) or received + self.max_age - age <= now:
                continue
            expiry = received + self.max_age - age
            if newest is None or tick > newest:
                newest, deadline = tick, expiry
            elif tick == newest:
                deadline = max(deadline, expiry)
        return newest, deadline

    def _read_samples(self, rack_id: int, snapshot: Mapping, received: float, now: float) -> dict[str, _Sample]:
        readings, quality = snapshot.get("readings"), snapshot.get("quality")
        if not self._receipt_fresh(received, now) or not isinstance(readings, Mapping) or not isinstance(quality, Mapping):
            return {}
        samples = {}
        for sensor in (*PROXIMITY, *CO2):
            key = f"rack{rack_id}-{sensor}"
            reading, meta = readings.get(key), quality.get(key)
            upper_bound = 1 if sensor in PROXIMITY else 1_000_000
            if not valid_number(reading, 0, upper_bound) or not isinstance(meta, Mapping) or meta.get("status") != "good":
                continue
            tick, age = meta.get("sample_tick"), meta.get("age_seconds")
            if type(tick) is int and tick >= 0 and valid_number(age, 0, self.max_age):
                expiry = received + self.max_age - age
                if expiry > now:
                    samples[sensor] = _Sample(reading, tick, expiry)
        return samples

    @staticmethod
    def _accept_samples(history: _RackEvidence, incoming: dict[str, _Sample],
                        now: float) -> tuple[dict[str, _Sample], set[str]]:
        fresh, changed = {}, set()
        for sensor, sample in incoming.items():
            old = history.seen.get(sensor)
            if old is not None and old.tick == sample.tick:
                expiry = min(old.expires_at, sample.expires_at)
                if old.value != sample.value:
                    expiry = min(expiry, now)
                sample = _Sample(old.value, sample.tick, expiry)
            else:
                changed.add(sensor)
            history.seen[sensor] = sample
            if sample.expires_at > now:
                fresh[sensor] = sample
        return fresh, changed

    def _egress_until(self, rack_id: int, snapshot: Mapping, received: float | None, now: float,
                      *, require_both=False) -> float:
        details = snapshot.get("details")
        if not self._receipt_fresh(received, now) or not isinstance(details, Mapping):
            return 0.0

        def effective(device: str, expected: int) -> bool:
            row = details.get(f"rack{rack_id}-{device}")
            if not isinstance(row, Mapping) or row.get("faulted") is not False:
                return False
            commanded, value = row.get("commanded"), row.get("effective")
            return (valid_number(commanded, 0, 1) and commanded == expected
                    and valid_number(value, 0, 1) and (value <= 0.01 if expected == 0 else value >= WARNING_EFFECTIVE_MIN))

        warnings = (effective("alarm", 1), effective("evac_light", 1))
        if effective("door_lock", 0) and (all(warnings) if require_both else any(warnings)):
            return received + self.max_age
        return 0.0

    def _update_co2(self, history: _RackEvidence, fresh: dict[str, _Sample], changed: set[str],
                    fire_observed: bool, now: float) -> None:
        if fire_observed != history.fire_context:
            history.co2_history.clear()
            history.fire_context = fire_observed
        for sensor in CO2:
            sample = fresh.get(sensor)
            if sample is None:
                history.co2_history.pop(sensor, None)
                continue
            if sensor not in changed:
                continue
            recent = history.co2_history.setdefault(sensor, deque(maxlen=CO2_TREND_SAMPLES))
            if recent and (sample.tick != recent[-1].tick + 1 or recent[-1].expires_at <= now):
                recent.clear()
            if not fire_observed and recent and sample.value - min(previous.value for previous in recent) >= self.co2_rise_ppm:
                history.co2_rise_until = max(history.co2_rise_until, sample.expires_at)
                history.last_indications[sensor] = sample
            recent.append(sample)

    @staticmethod
    def _reset_streak(history: _RackEvidence) -> None:
        history.zero_ticks = 0
        history.trusted_until = 0.0
        history.zero_anchor = tuple(history.seen[sensor].tick if sensor in history.seen else None
                                    for sensor in PROXIMITY)

    def _update_visibility(self, history, fresh, marker, now):
        state = history.visibility
        tick, until = marker
        previous, previously_fresh = state.tick, state.tick_until > now
        was_missing = bool(state.missing)
        missing = tuple(name for name in PROXIMITY if name not in fresh)
        state.missing = missing
        if tick is None or (previous is not None and tick < previous):
            state.tick_until = 0.0
            state.missing_ticks = 0
            state.gap_follows_good = False
            state.zero_side_until = state.peer_clear_until = state.flat_co2_until = 0.0
            state.restart_window()
            return
        if tick == previous:
            until = min(until, state.tick_until)
        state.tick, state.tick_until = tick, until
        if missing:
            if tick != previous:
                consecutive = previously_fresh and previous is not None and tick == previous + 1
                state.missing_ticks = state.missing_ticks + 1 if was_missing and consecutive else 1
                state.gap_follows_good = not was_missing and consecutive and state.paired_until > now
            elif not was_missing:
                # Withdraw permission immediately, but an extra poll is not another missing tick.
                state.missing_ticks = 1
                state.gap_follows_good = previously_fresh and state.paired_until > now
        else:
            state.missing_ticks = 0
            state.gap_follows_good = False
            state.paired_display = "presence_indicated" if any(fresh[n].value > 0 for n in PROXIMITY) else "no_presence_detected"
            state.paired_until = min(fresh[n].expires_at for n in PROXIMITY)
        zero_sides = [fresh[n] for n in PROXIMITY if n in fresh and fresh[n].tick == tick and fresh[n].value == 0]
        state.zero_side_until = max((s.expires_at for s in zero_sides), default=0.0)
        state.peer_clear_until = min((s.expires_at for s in zero_sides), default=0.0) if len(zero_sides) == 2 else 0.0
        if not all(n in fresh and fresh[n].tick == tick for n in CO2):
            state.flat_co2_until, state.prior_co2 = 0.0, None
        elif state.prior_co2 is None or state.prior_co2[0] != tick:
            values = tuple(fresh[n].value for n in CO2)
            prior = state.prior_co2
            stable = prior and prior[0] == tick - 1 and all(abs(a-b) < self.co2_rise_ppm for a,b in zip(prior[1], values))
            state.flat_co2_until = min(fresh[n].expires_at for n in CO2) if stable else 0.0
            state.prior_co2 = (tick, values)

    def _update_rescue_window(self, rack_id, now):
        history = self._racks[rack_id]
        state = history.visibility
        peers = self.neighbors.get(rack_id, ())
        until = min(state.tick_until, history.egress_until, state.zero_side_until, state.flat_co2_until)
        if (state.missing_ticks < 2 or not peers or history.presence_until > now
                or history.co2_rise_until > now or "EVACUATION_WINDOW_INTERRUPTED_BY_DISCHARGE" in history.evidence):
            until = 0.0
        for peer in peers:
            other = self._racks.get(peer)
            if (other is None or other.visibility.tick != state.tick or other.co2_rise_until > now
                    or other.presence_until > now):
                until = 0.0
                break
            until = min(until, other.visibility.peer_clear_until, other.visibility.tick_until)
        if until <= now:
            state.restart_window()
        elif state.checked_tick != state.tick:
            continuous = (state.checked_tick is not None and state.tick == state.checked_tick + 1
                          and state.window_valid_until > now and state.window_start is not None)
            values = state.prior_co2[1]
            ranges = tuple((min(lo, value), max(hi, value)) for (lo, hi), value in zip(state.window_co2, values))
            if any(hi - lo >= self.co2_rise_ppm for lo, hi in ranges):
                continuous = False
            if not continuous:
                state.window_start = now
            state.window_co2 = ranges if continuous else tuple((v, v) for v in values)
            state.window_elapsed = now - state.window_start
            state.window_valid_until = until
        else:
            state.window_valid_until = min(state.window_valid_until, until)
        state.checked_tick = state.tick

    @staticmethod
    def _extend_streak(history: _RackEvidence, pair: tuple[int, ...], expires_at: float, now: float) -> None:
        old = history.zero_anchor
        if any(tick is None for tick in old):
            if all(previous is None or current > previous for current, previous in zip(pair, old)):
                history.zero_ticks, history.zero_anchor = 1, pair
        else:
            steps = tuple(current - previous for current, previous in zip(pair, old))
            if all(step > 0 for step in steps):
                continuous = history.trusted_until > now and all(step == 1 for step in steps)
                history.zero_ticks = history.zero_ticks + 1 if continuous else 1
                history.zero_anchor = pair
            elif any(step > 1 for step in steps) or history.trusted_until <= now:
                history.zero_ticks, history.zero_anchor = 0, pair
        history.trusted_until = expires_at

    def _update_rack(self, rack_id: int, sensors: Mapping, actuators: Mapping, sensor_received: float,
                     actuator_received: float | None, fire_observed: bool, now: float,
                     critical_until: float, discharge_observed: bool, frame_marker) -> None:
        history = self._racks.setdefault(rack_id, _RackEvidence())
        sensor_receipt_fresh = self._receipt_fresh(sensor_received, now)
        sensor_out_of_order = (sensor_receipt_fresh and history.sensor_received_at is not None
                               and sensor_received < history.sensor_received_at)
        incoming = {} if sensor_out_of_order else self._read_samples(rack_id, sensors, sensor_received, now)
        version = sensors.get("version")
        version_known = type(version) is int and version >= 0 and not sensor_out_of_order
        regressed = ((version_known and history.version is not None and version < history.version)
                     or any(key in history.seen and sample.tick < history.seen[key].tick
                            for key, sample in incoming.items()))
        if regressed:
            history = self._racks[rack_id] = _RackEvidence()
        if version_known:
            history.version = version
        if sensor_receipt_fresh and not sensor_out_of_order:
            history.sensor_received_at = sensor_received
        # A good repeat of the last sample cannot repair an intervening lost observation.
        for sensor in PROXIMITY:
            if sensor not in incoming and sensor in history.seen:
                history.invalid_through[sensor] = history.seen[sensor].tick
            if sensor in incoming and incoming[sensor].tick <= history.invalid_through.get(sensor, -1):
                del incoming[sensor]
        fresh, changed = self._accept_samples(history, incoming, now)
        history.observed_until = sensor_received + self.max_age if sensor_receipt_fresh and not sensor_out_of_order else 0.0
        history.presence_until = max((fresh[name].expires_at for name in PROXIMITY
                                      if name in fresh and fresh[name].value > 0), default=0.0)
        for name in PROXIMITY:
            if name in changed and name in fresh and fresh[name].value > 0:
                history.last_indications[name] = fresh[name]
        egress_until = self._egress_until(rack_id, actuators, actuator_received, now, require_both=fire_observed)
        if self._receipt_fresh(actuator_received, now):
            if history.actuator_received_at is None or actuator_received > history.actuator_received_at:
                history.actuator_received_at = actuator_received
            elif actuator_received == history.actuator_received_at:
                egress_until = min(history.egress_until, egress_until)
            else:
                egress_until = 0.0
        history.egress_until = egress_until
        self._update_co2(history, fresh, changed, fire_observed, now)
        marker = frame_marker if version_known and not regressed and sensor_receipt_fresh else (None, 0.0)
        self._update_visibility(history, fresh, marker, now)
        evidence = []
        if discharge_observed:
            evidence.append("EVACUATION_WINDOW_INTERRUPTED_BY_DISCHARGE")
        if critical_until <= now:
            evidence.append("CRITICAL_SENSOR_EVIDENCE_INCOMPLETE")
        if regressed or sensor_out_of_order:
            evidence.append("OBSERVATION_CLOCK_REGRESSED")
        elif not version_known:
            evidence.append("OBSERVATION_VERSION_UNAVAILABLE")
        if history.presence_until > now:
            evidence.append("FRESH_PROXIMITY_INDICATES_PRESENCE")
        if any(name not in fresh for name in PROXIMITY):
            evidence.append("PROXIMITY_EVIDENCE_INCOMPLETE")
        if any(name not in fresh for name in CO2):
            evidence.append("CO2_EVIDENCE_INCOMPLETE")
        if history.co2_rise_until > now:
            evidence.append("UNATTRIBUTED_CO2_RISE")
        if history.egress_until <= now:
            evidence.append("EGRESS_EFFECTIVE_STATE_UNCONFIRMED")
        history.evidence = tuple(evidence + (["FIRE_OBSERVED"] if fire_observed else []))
        if evidence:
            self._reset_streak(history)
            return
        pair = tuple(fresh[name].tick for name in PROXIMITY)
        expires_at = min(history.egress_until, critical_until, *(sample.expires_at for sample in fresh.values()))
        self._extend_streak(history, pair, expires_at, now)

    def _neighbor_sources(self, rack_id: int, now: float) -> tuple[list[int], list[int]]:
        proximity, co2 = [], []
        for source, targets in self.neighbors.items():
            evidence = self._racks.get(source)
            if rack_id not in targets or evidence is None:
                continue
            if evidence.presence_until > now:
                proximity.append(source)
            if evidence.co2_rise_until > now:
                co2.append(source)
        return sorted(proximity), sorted(co2)

    def _summary(self, rack_id: int, now: float) -> dict:
        history = self._racks.get(rack_id) or _RackEvidence()
        proximity_peers, co2_peers = self._neighbor_sources(rack_id, now)
        trusted = history.trusted_until > now and not (proximity_peers or co2_peers)
        ticks = history.zero_ticks if trusted else 0
        required = max(self.minimum_zero_ticks, self.egress_ticks.get(rack_id, 0))
        p_occ = round(max(0.0, 1.0 - max(0, ticks - required) / self.decay_ticks), 6)
        evidence = ["NO_VERIFIED_CLEARANCE", *history.evidence]
        # Keep the latest independent positive indication per channel, including adjacent racks.
        # These entries can corroborate a blind spot but cannot establish that a person has left.
        corroboration = []
        for source, observation in sorted(self._racks.items()):
            if source != rack_id and rack_id not in self.neighbors.get(source, ()):
                continue
            for name, sample in sorted(observation.last_indications.items()):
                age = now - (sample.expires_at - self.max_age)
                if 0 <= age <= CORROBORATION_SECONDS:
                    corroboration.append({"sensor": f"rack{source}-{name}", "rack_id": source,
                                          "kind": "positive_proximity" if name in PROXIMITY else "unattributed_co2_rise",
                                          "sample_tick": sample.tick, "age_seconds": round(age, 3)})
        if corroboration and ("PROXIMITY_EVIDENCE_INCOMPLETE" in evidence or history.observed_until <= now):
            evidence.append("PRIOR_OCCUPANCY_EVIDENCE_DURING_BLIND_SPOT")
        if history.presence_until <= now and "FRESH_PROXIMITY_INDICATES_PRESENCE" in evidence:
            evidence.remove("FRESH_PROXIMITY_INDICATES_PRESENCE")
        if history.co2_rise_until <= now and "UNATTRIBUTED_CO2_RISE" in evidence:
            evidence.remove("UNATTRIBUTED_CO2_RISE")
        if history.observed_until <= now or (history.zero_ticks and history.trusted_until <= now):
            evidence.append("OCCUPANCY_OBSERVATION_STALE")
        if proximity_peers:
            evidence.append("NEIGHBOR_PROXIMITY_INDICATES_PRESENCE")
        if co2_peers:
            evidence.append("NEIGHBOR_UNATTRIBUTED_CO2_RISE")
        if ticks:
            evidence.append("INDEPENDENT_FRESH_ZERO_TICKS")
        v = history.visibility
        observed = v.tick_until > now
        sustained = observed and v.missing_ticks >= 2
        held = observed and v.missing_ticks == 1 and v.gap_follows_good and v.paired_until > now
        confirmed = sustained and v.window_valid_until > now and v.window_elapsed >= self.rescue_window_seconds
        sources = sorted(src for src, item in self._racks.items()
                         if (src == rack_id or rack_id in self.neighbors.get(src, ()))
                         and item.visibility.tick_until > now and item.visibility.missing)
        fault = {"state": ("unverified" if not observed else "sustained" if sustained else
                           "transient" if v.missing else "clear"),
                 "missing_ticks": v.missing_ticks, "held_previous": held,
                 "display_status": v.paired_display if held or (observed and not v.missing) else "possibly_occupied",
                 "source_racks": sources, "warning_requested": sustained,
                 "mitigation_stage": "corroborated_response" if confirmed else "warn" if sustained else
                                     "hold" if v.missing or not observed else "normal",
                 "corroborated": confirmed, "egress_elapsed_seconds": v.window_elapsed if v.window_valid_until > now else 0,
                 "egress_required_seconds": self.rescue_window_seconds,
                 "valid_until": min(v.tick_until, v.window_valid_until) if confirmed else v.tick_until}
        return {
            "visibility_fault": fault, "clearance_evidence_valid_until": history.trusted_until,
            "rack_id": rack_id,
            "status": "presence_indicated" if history.presence_until > now else "possibly_occupied",
            "p_occ": p_occ,
            "occupancy_latch": p_occ > 0,
            "occupancy_cannot_be_excluded": True,
            "clearance_verified": False,
            "trusted_zero_ticks": ticks,
            "required_zero_ticks": required,
            "egress_confirmed": history.egress_until > now,
            "evidence": evidence,
            "neighbor_proximity_sources": proximity_peers,
            "neighbor_co2_sources": co2_peers,
            "corroboration_window_seconds": CORROBORATION_SECONDS,
            "recent_indications": corroboration,
        }

    def observe_many(self, sensor_snapshot: Mapping, actuator_snapshot: Mapping, *, rack_ids: Iterable[int] | None = None,
                     sensor_received_at: float | None = None, actuator_received_at: float | None = None,
                     fire_observed_by_rack: Mapping[int, bool] | None = None,
                     critical_until_by_rack: Mapping[int, float] | None = None,
                     discharge_by_rack: Mapping[int, bool] | None = None) -> dict[int, dict]:
        """Ingest the entire frame before sharing positive evidence with configured neighbors."""
        targets = tuple(dict.fromkeys(self._rack_id(rack) for rack in (RACK_IDS if rack_ids is None else rack_ids)))
        fires = fire_observed_by_rack or {}
        sensors = sensor_snapshot if isinstance(sensor_snapshot, Mapping) else {}
        actuators = actuator_snapshot if isinstance(actuator_snapshot, Mapping) else {}
        with self._lock:
            now = monotonic()
            received = now if sensor_received_at is None else sensor_received_at
            marker = self._frame_marker(sensors, received, now)
            for rack_id in targets:
                self._update_rack(rack_id, sensors, actuators, received, actuator_received_at,
                                  fires.get(rack_id) is True, now,
                                  float("inf") if critical_until_by_rack is None else critical_until_by_rack.get(rack_id, 0.0),
                                  bool(discharge_by_rack and discharge_by_rack.get(rack_id)), marker)
            for rack_id in targets:
                self._update_rescue_window(rack_id, now)
            for source, neighbors in self.neighbors.items():
                history = self._racks.get(source)
                if history is not None and max(history.presence_until, history.co2_rise_until) > now:
                    for rack_id in neighbors:
                        self._reset_streak(self._racks.setdefault(rack_id, _RackEvidence()))
            return {rack_id: self._summary(rack_id, now) for rack_id in targets}

    def observe(self, rack_id: int, sensor_snapshot: Mapping, actuator_snapshot: Mapping, *,
                sensor_received_at: float | None = None, actuator_received_at: float | None = None,
                fire_observed: bool = False) -> dict:
        """Ingest a rack frame; use observe_many for same-frame neighbor results."""
        return self.observe_many(sensor_snapshot, actuator_snapshot, rack_ids=(rack_id,),
                                 sensor_received_at=sensor_received_at, actuator_received_at=actuator_received_at,
                                 fire_observed_by_rack={rack_id: fire_observed})[rack_id]

    def current(self, rack_id: int, *, timeout: float = 0.015) -> dict:
        """Read only cached evidence; observation expiry restores conservative risk."""
        self._rack_id(rack_id)
        if not self._lock.acquire(timeout=timeout):
            raise TimeoutError("Occupancy risk cache is busy.")
        try:
            return self._summary(rack_id, monotonic())
        finally:
            self._lock.release()
