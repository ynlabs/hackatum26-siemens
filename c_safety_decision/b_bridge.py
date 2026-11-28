"""In-process A frame -> B command assessment -> C decision bridge.

No HTTP or device writes. The caller supplies real receipt times and run IDs.
Only the future unified executor may execute returned actions. Raw controller ages are ticks here;
C Evidence stores wall seconds. Never submit an already-normalized frame.
"""
from copy import deepcopy
from dataclasses import replace
from threading import RLock
from time import monotonic

from b_risk import BAssessment
from b_risk.risk_estimator import wall_age_seconds
from .kernel import Command, Evidence, number
from .reviewer import UnifiedReviewer


class AssessmentBridge:
    def __init__(self, *, epoch, controller_url, simulation_tick_hz, clock=monotonic, audit=None):
        if not number(simulation_tick_hz) or not controller_url:
            raise ValueError("Explicit controller URL and nonnegative simulation tick Hz required.")
        self.clock, self.url, self.hz = clock, controller_url.rstrip('/'), simulation_tick_hz
        self._lock = RLock()
        self.c = UnifiedReviewer(clock=clock, audit=audit)
        self.reset(epoch)

    def reset(self, epoch):
        with self._lock:
            self.c.reset(epoch)
            # Recreate B even when an epoch label is reused: no old history survives.
            self.b = BAssessment(clock=self.clock, simulation_tick_hz=self.hz)
            self.b.begin_run(epoch)
            self.epoch, self._frames = epoch, {}

    def publish_frame(self, sensors, actuators, *, sensor_received_at, actuator_received_at):
        """A calls once per complete raw frame; receipt clocks must share this process."""
        with self._lock:
            now = self.clock()
            if any(not number(t) or t > now for t in (sensor_received_at, actuator_received_at)):
                self.reset(self.epoch)
                raise ValueError("Missing/invalid receipt times; publication cleared.")
            version = sensors.get('version') if isinstance(sensors, dict) else None
            if type(version) is not int or version < 0:
                self.reset(self.epoch)
                raise ValueError("Frame requires a nonnegative integer version.")
            previous = next(iter(self._frames.values()), None)
            if previous and version <= previous.sensors['version']:
                if version == previous.sensors['version']:
                    return False  # A replay must not renew B/C freshness.
                self.reset(self.epoch)
                raise ValueError("Version regressed; explicitly reset with the new run ID.")
            try:
                raw, feedback = deepcopy(sensors), deepcopy(actuators)
                self.b.observe_many(range(1, 11), raw, feedback,
                                    sensor_received_at=sensor_received_at,
                                    actuator_received_at=actuator_received_at)
                normalized = deepcopy(raw)
                for quality in normalized.get('quality', {}).values():
                    quality['age_seconds'] = wall_age_seconds(quality.get('age_seconds'), self.hz)
                self._frames = {rack: Evidence(rack, self.epoch, normalized, feedback,
                                              sensor_received_at=sensor_received_at,
                                              actuator_received_at=actuator_received_at)
                                for rack in range(1, 11)}
            except Exception:
                self.reset(self.epoch)
                raise
            return True

    def review_command(self, command, *, controller_url, token, source_tick=None, world_tick=None):
        """A signature remains compatible; absent proposal/world ticks remain unknown."""
        with self._lock:
            try:
                cmd = Command.parse(command['name'], command['value'])
                if set(command) != {'name', 'value'}:
                    raise ValueError('Invalid command fields')
                evidence = self._frames.get(cmd.rack)
                if evidence is None:
                    raise ValueError('No A frame')
                card = self.b.review_command(cmd.name, cmd.value, source_tick=source_tick, world_tick=world_tick)
                risk = deepcopy(card['observation'])
                if (card.get('run_id') != self.epoch or card.get('rack_id') != cmd.rack
                        or card.get('actuator') != cmd.name
                        or card.get('supporting_values', {}).get('requested_value') != cmd.value
                        or type(card.get('block')) is not bool
                        or card.get('trust_level') not in ('TRUST_HIGH', 'TRUST_DEGRADED', 'TRUST_UNTRUSTED')):
                    raise ValueError('B command/run identity mismatch')
                if cmd.device == 'hvac' and cmd.value == 1 and card['block'] is False:
                    # B's airflow permission also depends on neighboring racks.
                    risk['command_cache_valid_until'] = min(
                        risk.get('command_cache_valid_until', 0), risk.get('neighbor_air_valid_until', 0))
                risk.update(command_review={'name': cmd.name, 'value': cmd.value,
                                            'block': card['block'], 'trust_level': card['trust_level'],
                                            'tags': card.get('tags', [])})
                # p_occ and occupancy_latched are heuristics, never clearance certificates.
                risk['occupancy'] = 'possibly_occupied'
                self.c.publish(risk, replace(evidence, personnel={'occupancy': 'possibly_occupied'}),
                               assessed_at=self.clock(), source_version=evidence.sensors['version'],
                               controller_url=self.url)
            except Exception:
                # Clear any prior approval so an exception cannot fall back to yesterday's B.
                self.c.reset(self.epoch)
            return self.c.review_command(command, controller_url=controller_url, token=token)
