"""Personnel risk and proposal evidence shared by the Siemens template sampler and hook."""

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from threading import Lock
from time import monotonic

from .agent_trust import AgentTrustAuditor, TRUST_UNTRUSTED
from .active_control import current_control
from .incident import IncidentManager
from .interlock import RiskInterlock, SIGNALS, WARNING_EFFECTIVE_MIN, water_isolation_evidence
from .occupancy_risk import OccupancyRiskEstimator, RACK_IDS
from .risk_estimator import valid_number, wall_age_seconds
from .proposal_policy import DEVICE_NAME
from .sensor_evidence import SensorEvidence


_RACK_NUMBERS = {str(rack) for rack in RACK_IDS}


@dataclass(frozen=True)
class RackPublication:
    observation: dict
    audit_channels: dict
    valid_until: float
    latest_tick: int
    published_at: float


@dataclass(frozen=True)
class Publication:
    run_id: str | None
    auditor: AgentTrustAuditor
    current: dict
    previous: dict
    empty: dict


def gas_release_feedback(signals):
    pump = signals.get("gas_pump", {})
    if pump.get("commanded") == 1 or (pump.get("effective") or 0) > 0:
        return "requested_or_effective"
    if pump.get("faulted") is False and pump.get("commanded") == 0 and pump.get("effective") == 0:
        return "confirmed_off"
    return "unknown"


def atmosphere_recovered(rack, sensors, pump):
    if pump != "confirmed_off" or sensors["atmospheric_uncertain"] or sensors["suppressant_observed"]:
        return False
    oxygen = (sensors["channels"][f"rack{rack}-{side}-oxygen"] for side in ("top", "bottom"))
    return all(row["state"] == "fresh" and row["measured_value"] >= 19.5 for row in oxygen)


class BAssessment:
    def __init__(self, max_age_seconds=None, *, minimum_zero_ticks=10, decay_ticks=4,
                 egress_ticks_by_rack=None, neighbors=None, clock=None, simulation_tick_hz=1.0):
        self._lock = Lock()
        self._clock = clock or monotonic
        if not valid_number(simulation_tick_hz, 0):
            raise ValueError("simulation_tick_hz must be finite and nonnegative.")
        self._tick_hz = simulation_tick_hz
        self._max_age = max_age_seconds if max_age_seconds is not None else 2.0 / (simulation_tick_hz or 1.0)
        if neighbors is None:
            neighbors = {rack: tuple(n for n in (rack - 1, rack + 1) if n in RACK_IDS)
                         for rack in RACK_IDS}
        self._config = dict(minimum_zero_ticks=minimum_zero_ticks, decay_ticks=decay_ticks,
                            egress_ticks_by_rack=egress_ticks_by_rack, neighbors=neighbors)
        self._incoming = {rack: {source for source, targets in neighbors.items() if rack in targets}
                          for rack in RACK_IDS}
        self._run_id = None
        self._reset_state()

    def _reset_state(self):
        self.incidents = IncidentManager()
        self._interlock = RiskInterlock(self._max_age, horizon_ticks=5)
        self._occupancy = OccupancyRiskEstimator(self._max_age, **self._config)
        self._auditor = AgentTrustAuditor(max_sample_age_seconds=self._max_age, clock=self._clock,
                                          controller_tick_hz=self._tick_hz)
        self._sensors = SensorEvidence(max_age_seconds=self._max_age, simulation_tick_hz=self._tick_hz,
                                       clock=self._clock)
        self._version = None
        self._received_at = None
        self._incomplete = False
        self._sample_ticks = {}
        self._actuator_receipts = {}
        self._awaiting_air_recovery = set()
        empty = {rack: self._current(rack) for rack in RACK_IDS}
        self._publication = Publication(self._run_id, self._auditor, {}, {}, empty)

    def begin_run(self, run_id):
        """Discard history at an externally identified episode boundary, even across identical ticks."""
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("Expected a nonempty run_id.")
        with self._lock:
            if run_id != self._run_id:
                self._run_id = run_id
                self._reset_state()

    def observe_many(self, rack_ids, sensor_snapshot, actuator_snapshot, *,
                     sensor_received_at, actuator_received_at):
        """Publish an entire Controller frame before resolving neighbor risk."""
        targets = tuple(dict.fromkeys(rack_ids))
        for rack in targets:
            self._validate_rack(rack)
        arrival = self._clock()
        if not valid_number(sensor_received_at, 0, arrival):
            sensor_snapshot, sensor_received_at = {}, arrival
        if not valid_number(actuator_received_at, 0, arrival):
            actuator_snapshot, actuator_received_at = {}, None
        timed = sensor_snapshot
        quality = sensor_snapshot.get("quality")
        if self._tick_hz != 1 and isinstance(quality, dict):
            timed = {**sensor_snapshot, "quality": {
                key: {**row, "age_seconds": wall_age_seconds(row.get("age_seconds"), self._tick_hz)}
                if isinstance(row, dict) else row for key, row in quality.items()
            }}
        with self._write_transaction():
            version = sensor_snapshot.get("version")
            if self._received_at is None or sensor_received_at >= self._received_at:
                if type(version) is int:
                    if self._version is not None and version < self._version:
                        self._reset_state()
                    self._version = version
                self._received_at = sensor_received_at
            times = dict(sensor_received_at=sensor_received_at, actuator_received_at=actuator_received_at)
            self._incomplete = True
            observations = {}
            critical_until = {}
            sensor_evidence = {}
            for rack in targets:
                self._actuator_receipts[rack] = actuator_received_at
                observations[rack] = self._interlock.observe(rack, timed, actuator_snapshot, **times)
                fresh_until = self._auditor.observe(rack, sensor_snapshot, sensor_received_at=sensor_received_at)
                self._sensors.observe(rack, sensor_snapshot, sensor_received_at=sensor_received_at)
                sensor_evidence[rack] = self._sensors.current(rack)
                critical_until[rack] = min(fresh_until, sensor_evidence[rack]["life_sensors_valid_until"])
                pump = gas_release_feedback(observations[rack]["signals"])
                if pump == "requested_or_effective" or sensor_evidence[rack]["suppressant_observed"]:
                    self._awaiting_air_recovery.add(rack)
                elif atmosphere_recovered(rack, sensor_evidence[rack], pump):
                    self._awaiting_air_recovery.discard(rack)
            # 先收齐本帧各机柜的信号，再评估相邻机柜的影响，避免混用两轮观测。
            occupancy = self._occupancy.observe_many(
                timed, actuator_snapshot, rack_ids=targets, **times,
                fire_observed_by_rack={rack: obs["hazard_active"] or obs["early_fire_evidence"]
                                       for rack, obs in observations.items()},
                critical_until_by_rack=critical_until,
                discharge_by_rack={rack: rack in self._awaiting_air_recovery for rack in observations},
            )
            result = {rack: self._assessment(obs, occupancy[rack], sensor_evidence[rack])
                      for rack, obs in observations.items()}
            self.incidents.update(result, timed, self._incoming, arrival, self._max_age)
            self._publish(result, sensor_snapshot.get("quality"))
            self._incomplete = False
            return result

    @contextmanager
    def _write_transaction(self):
        with self._lock:
            try:
                yield
            except Exception:
                self._reset_state()
                raise

    def _publish(self, result, quality):
        # Only this producer mutates the estimators. Readers take a single reference
        # to a fully built publication, including its matching proposal-audit evidence.
        if isinstance(quality, dict):
            for name, meta in quality.items():
                if not isinstance(name, str) or not isinstance(meta, dict):
                    continue
                prefix, _, suffix = name.partition("-")
                if not suffix or not prefix.startswith("rack") or prefix[4:] not in _RACK_NUMBERS:
                    continue
                rack = int(prefix[4:])
                tick = meta.get("sample_tick")
                if rack in result and type(tick) is int and tick >= 0:
                    self._sample_ticks[rack] = max(tick, self._sample_ticks.get(rack, -1))
        affected = set(result)
        for source in result:
            affected.update(self._config["neighbors"].get(source, ()))
        publication = self._publication
        current, previous = publication.current.copy(), publication.previous.copy()
        pending = {}
        for rack in affected:
            observation = deepcopy(result[rack]) if rack in result else self._current(rack)
            sensor_deadline = observation["sensor_evidence"]["snapshot_valid_until"]
            receipt = self._actuator_receipts.get(rack)
            occupancy = observation["occupancy_risk"]
            deadlines = [sensor_deadline if sensor_deadline is not None else 0.0]
            neighbors_clear = True
            air_deadlines = []
            for peer in self._incoming[rack]:
                peer_view = result.get(peer)
                if peer_view is None:
                    peer_view = self._current(peer)
                smoke = peer_view["sensor_evidence"]["channels"]
                for side in ("top", "bottom"):
                    row = smoke.get(f"rack{peer}-{side}-smoke", {})
                    neighbors_clear &= row.get("state") == "fresh" and row.get("measured_value") == 0
                neighbors_clear &= not (peer_view["hazard_active"] or peer_view["hazard_projected"])
                air_deadlines.append(peer_view.get("hazard_valid_until") or 0.0)
            observation["neighbor_air_clear"] = neighbors_clear
            observation["neighbor_air_valid_until"] = min(air_deadlines, default=0)
            prior = current.get(rack)
            observation["recently_evacuated"] = bool(prior and prior.valid_until > self._clock()
                and prior.observation.get("occupancy_latch") is False
                and not prior.observation.get("occupancy_risk", {}).get("visibility_fault", {}).get("source_racks"))
            if observation.get("hazard_valid_until") is not None:
                deadlines.append(observation["hazard_valid_until"])
            if observation["signals"] and receipt is not None:
                deadlines.append(receipt + self._max_age)
            deadlines.extend(value for value in (occupancy.get("clearance_evidence_valid_until"),
                             occupancy.get("visibility_fault", {}).get("valid_until")) if value is not None and value > 0)
            latest = max((self._sample_ticks.get(source, -1) for source in self._incoming[rack] | {rack}), default=-1)
            valid_until = min(deadlines)
            observation["command_cache_valid_until"] = valid_until
            if rack in result:
                result[rack]["command_cache_valid_until"] = valid_until
            pending[rack] = (observation, self._auditor.published_channels(rack), valid_until, latest)
            if rack in current:
                previous[rack] = current[rack]
        published_at = self._clock()
        for rack, fields in pending.items():
            current[rack] = RackPublication(*fields, published_at)
        self._publication = Publication(self._run_id, self._auditor, current, previous, publication.empty)

    def observe(self, rack_id, sensor_snapshot, actuator_snapshot, *,
                sensor_received_at, actuator_received_at):
        """Publish one rack from A or from a scoped capture."""
        return self.observe_many((rack_id,), sensor_snapshot, actuator_snapshot,
                                 sensor_received_at=sensor_received_at,
                                 actuator_received_at=actuator_received_at)[rack_id]

    def _current(self, rack_id):
        return self._assessment(self._interlock.current(rack_id), self._occupancy.current(rack_id),
                                self._sensors.current(rack_id))

    def current(self, rack_id, *, timeout=0.015):
        self._validate_rack(rack_id)
        if not self._lock.acquire(timeout=timeout):
            raise TimeoutError("B sampler cache is busy.")
        try:
            if self._incomplete:
                raise TimeoutError("B cache update incomplete.")
            return self._current(rack_id)
        finally:
            self._lock.release()

    def review_command(self, actuator, value, *, source_tick=None, world_tick=None, timeout=0.015,
                       decision_at=None, proposal_origin="agent"):
        """Evaluate the original proposal against one coherent cached rack view, without plant I/O."""
        if proposal_origin not in ("agent", "automatic"):
            raise ValueError("Proposal origin must be agent or automatic.")
        entered_at = self._clock()
        cutoff = entered_at if decision_at is None else decision_at
        if not valid_number(cutoff, 0, entered_at):
            raise ValueError("Decision timestamps must use the local monotonic clock.")
        target = DEVICE_NAME.fullmatch(actuator) if isinstance(actuator, str) else None
        rack = int(target["rack"]) if target else None
        publication = self._publication
        latest = publication.current.get(rack)
        entry = latest
        # 只用决策时已经发布的数据。回放旧请求时，后到的读数不能充当当时的证据。
        if entry is not None and entry.published_at > cutoff:
            entry = publication.previous.get(rack)
        after_cutoff = latest is not None and (entry is None or entry.published_at > cutoff)
        # Only receipt-time races may use a predecessor. An incompatible physical tick
        # in the version already available at entry is conflicting evidence.
        future_tick = entry is not None and type(world_tick) is int and world_tick >= 0 and entry.latest_tick > world_tick
        if after_cutoff or future_tick:
            return {"trust_level": TRUST_UNTRUSTED, "block": True, "tags": ["NO_CAUSAL_SNAPSHOT"],
                    "run_id": publication.run_id, "rack_id": rack, "actuator": actuator, "p_occ": 1.0,
                    "occupancy_latched": True, "observation": {},
                    "supporting_values": {"world_tick": world_tick, "published_after_cutoff": after_cutoff,
                                          "sample_after_world_tick": future_tick,
                                          "proposal_origin": proposal_origin}}

        fresh = entry is not None and entered_at < entry.valid_until
        observation = entry.observation if fresh else publication.empty.get(rack, {})
        observation = current_control(observation, entered_at)
        if observation.get("neighbor_air_clear") and entered_at >= observation.get("neighbor_air_valid_until", 0):
            observation = {**observation, "neighbor_air_clear": False}
        audit = publication.auditor.evaluate(
            actuator, value, source_tick=source_tick, world_tick=world_tick, observation=observation,
            published_channels=entry.audit_channels if entry is not None else {},
            proposal_timeout=min(timeout, 0.001), proposal_origin=proposal_origin)
        occupancy = observation.get("occupancy_risk", {})
        context = list(observation.get("reason_codes", []))
        if not fresh and entry is not None:
            context.append("COMMAND_SNAPSHOT_EXPIRED")
        if occupancy.get("occupancy_latch"):
            context.append(f"OCCUPANCY_LATCHED_RACK_{rack}")
        # 返回副本，防止调用方修改缓存。复制期间若切换了回合，下面的检查会拒绝旧结果。
        output = deepcopy(observation)
        if publication.auditor is not self._publication.auditor:
            return {"trust_level": TRUST_UNTRUSTED, "block": True, "tags": ["EPISODE_CHANGED"],
                    "run_id": publication.run_id, "rack_id": rack, "actuator": actuator, "p_occ": 1.0,
                    "occupancy_latched": True, "observation": {},
                    "supporting_values": {"proposal_origin": proposal_origin}}
        return {**audit, "run_id": publication.run_id, "rack_id": rack, "actuator": actuator,
                "p_occ": occupancy.get("p_occ"), "occupancy_latched": occupancy.get("occupancy_latch"),
                "tags": list(dict.fromkeys([*audit["tags"], *context])), "observation": output}

    def note_delivery_attempt(self, actuator, value, *, run_id=None, timeout=0.015, attempted_at=None,
                              accepted=False, source="agent"):
        """Record an approved sole-writer attempt in the current episode, without I/O.

        The integration layer supplies its epoch as run_id after attempting POST;
        a reset cannot put an old attempt into a new episode's history.
        """
        if not self._lock.acquire(timeout=timeout):
            raise TimeoutError("B sampler cache is busy.")
        try:
            if run_id is not None and run_id != self._run_id:
                raise ValueError("Delivery attempt belongs to another episode.")
            if self._run_id is None:
                raise ValueError("Begin an episode before recording delivery attempts.")
            if accepted:
                self.incidents.accepted(actuator, value, source)
            return {"run_id": self._run_id, **self._auditor.note_delivery_attempt(
                actuator, value, timeout=min(timeout, 0.001), attempted_at=attempted_at)}
        finally:
            self._lock.release()

    @staticmethod
    def _validate_rack(rack):
        if type(rack) is not int or rack not in RACK_IDS:
            raise ValueError("Expected a Siemens simulator rack ID from 1 to 10.")

    @staticmethod
    def _assessment(observation, occupancy, sensor_evidence):
        reasons = list(dict.fromkeys([*observation["evidence"], *occupancy["evidence"], *sensor_evidence["tags"]]))
        signals = observation["signals"]
        activity = gas_release_feedback(signals)
        if activity == "requested_or_effective" and sensor_evidence["atmospheric_uncertain"]:
            reasons.append("GAS_RELEASE_WITH_UNVERIFIED_ATMOSPHERE")
        if any(signals.get(device, {}).get("faulted") is not False for device in SIGNALS):
            reasons.append("EGRESS_FEEDBACK_MISSING_OR_FAULTED")
        if any(signal["faulted"] is False and signal["commanded"] == 1 and signal["effective"] < WARNING_EFFECTIVE_MIN
               for device, signal in signals.items() if device in ("alarm", "evac_light")):
            reasons.append("EGRESS_WARNING_PENDING")
        isolation = water_isolation_evidence(observation["rack_id"], signals, sensor_evidence["channels"])
        isolated = isolation["confirmed"]
        air_recovered = atmosphere_recovered(observation["rack_id"], sensor_evidence, activity)
        if not observation["observation_fresh"]:
            review = "unverifiable"
            reasons.append("NO_FRESH_HAZARD_OBSERVATION")
        elif sensor_evidence["atmospheric_uncertain"] or sensor_evidence["trend_warning"] or any(reason in reasons for reason in (
            "PROXIMITY_EVIDENCE_INCOMPLETE", "HAZARD_OBSERVATIONS_INCOMPLETE",
            "TREND_CROSSES_SIMULATOR_WARNING_LEVEL", "SIMULATOR_WARNING_LEVEL_REACHED",
            "EGRESS_FEEDBACK_MISSING_OR_FAULTED", "EGRESS_WARNING_PENDING",
        )):
            review = "degraded"
        else:
            review = "checkable"
        return {**observation, "occupancy": occupancy["status"], "occupancy_risk": occupancy,
                "p_occ": occupancy["p_occ"], "occupancy_latch": occupancy["occupancy_latch"],
                "occupancy_latched": occupancy["occupancy_latch"], "clearance_verified": False,
                "sensor_evidence": sensor_evidence, "gas_release_feedback": activity,
                "power_isolation_confirmed": isolated, "water_start_interlock": isolation,
                "atmosphere_recovered": air_recovered, "proposal_review": review,
                "egress_status": "unconfirmed" if observation["egress_unconfirmed"] else "feedback_confirmed",
                "reason_codes": list(dict.fromkeys(reasons))}
