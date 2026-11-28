"""Regression for repeated sensor faults, actuator transitions and recovery at two tick rates."""

from collections import Counter
from contextlib import ExitStack
from random import Random
import unittest
from unittest.mock import patch

from b_risk.b_assessment import BAssessment


def exercise(seed, hz):
    rng = Random(seed)
    dimensions = {"temperature": 24, "smoke": 0, "oxygen": 20.9, "proximity": 0, "co2": 440, "gas_agent": 0}
    racks = range(1, 11)
    now = 100.0
    tick = 0
    counts = Counter()
    decisions = BAssessment(clock=lambda: now, simulation_tick_hz=hz)
    decisions.begin_run(f"fixture-{seed}-{hz}")
    events = ["clean"] * 14 + rng.choices(
        ["clean", "duplicate", "missing", "stale", "relock", "warning_ramp", "presence"], k=32
    ) + ["clean"] * 15
    with ExitStack() as mocks:
        for module in ("occupancy_risk", "risk_estimator", "interlock"):
            mocks.enter_context(patch(f"b_risk.{module}.monotonic", new=lambda: now))
        last, previous_frame = 0, None
        for event in events:
            counts[event] += 1
            if event == "duplicate":
                now += 0.05
                sensors, actuators = previous_frame
            else:
                tick += 1
                now += 1 / hz
                readings = {f"rack{rack}-{side}-{name}": value for rack in racks
                            for side in ("top", "bottom") for name, value in dimensions.items()}
                quality = {name: {"status": "good", "sample_tick": tick, "age_seconds": 0} for name in readings}
                signals = {f"rack{rack}-{kind}": {"commanded": value, "effective": value, "faulted": False}
                           for rack in racks for kind, value in (("door_lock", 0), ("alarm", 1), ("evac_light", 0))}
                channel = f"rack5-{rng.choice(('top', 'bottom'))}-proximity"
                if event in ("missing", "stale"):
                    quality[channel]["status"] = event
                elif event == "relock":
                    signals["rack5-door_lock"]["commanded"] = 1
                elif event == "warning_ramp":
                    signals["rack5-alarm"]["effective"] = 0.6
                elif event == "presence":
                    readings[channel] = 0.23
                sensors, actuators = {"readings": readings, "quality": quality, "version": tick}, {"details": signals}
                previous_frame = sensors, actuators
            rows = decisions.observe_many(racks, sensors, actuators, sensor_received_at=now, actuator_received_at=now)
            state = rows[5]["occupancy_risk"]
            if event == "duplicate":
                assert state["trusted_zero_ticks"] <= last, (seed, tick, event, state)
            elif event != "clean":
                assert state["p_occ"] == 1 and state["trusted_zero_ticks"] == 0, (seed, tick, event, state)
            if event == "presence":
                assert all(rows[peer]["occupancy_risk"]["neighbor_proximity_sources"] == [5] for peer in (4, 6))
            last = state["trusted_zero_ticks"]
        assert rows[5]["p_occ"] == 0 and rows[5]["clearance_verified"] is False, (seed, hz, rows[5])
    return counts


class SeededBTests(unittest.TestCase):
    def test_seeded_fault_and_clean_recovery(self):
        for seed in range(12):
            with self.subTest(seed=seed):
                exercise(seed, 0.5 if seed % 2 else 1.0)
