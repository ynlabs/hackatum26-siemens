"""Read-only, post-step Siemens diagnostics. Never provide this data to a policy.

For each rack split its latched loss into first-step heat, later peak heat in
excess of that, then the remaining surcharge on the observed trajectory.
The last term is NOT the gain from turning off water, which changes the fire.
"""
from collections import defaultdict
from math import isclose, isfinite
from statistics import mean

COMPONENTS = ("first_tick_heat", "later_heat", "water_increment")


class AssetTrace:
    def __init__(self, racks):
        self.by_rack = {r: [] for r in racks}

    def capture(self, sim):
        # Evaluator-only state is read after sim.tick(), outside OfflineTransport.
        for rack in self.by_rack:
            temperature = sim._rack_sensor_value(rack, "temperature")
            power = sim._rack_sensor_value(rack, "power")
            effective = sim._actuator_effective_state
            self.record(rack, temperature, power, sim._instantaneous_hardware_loss(rack, temperature),
                        effective.get(f"rack{rack}-sprinkler", 0), effective.get(f"rack{rack}-power_breaker", 0))

    def record(self, rack, temp, power, loss, sprinkler, breaker):
        if not all(map(isfinite, (temp, power, loss, sprinkler, breaker))):
            raise ValueError("Non-finite diagnostic values")
        heat = min(1., max(0., (temp - 80.) / 400.))
        wet = sprinkler >= .5
        surcharge = (1. if power > .5 else .2) if wet else 0.
        if not isclose(min(1., heat + surcharge), loss, abs_tol=1e-6):
            raise ValueError("Unexpected simulator loss model")
        self.by_rack[rack].append((heat, loss, temp, wet, power, breaker))

    def finish(self, score, events, ticks):
        history = defaultdict(list)
        for e in events:
            if e["event"].startswith(("fire_", "suppressed_", "self_extinguished")):
                history[int(e["rack_id"])].append((e["tick"], str(e["event"])))
        reported = {int(r["rack_id"]): r["hardware_loss"] for r in score["racks"]}
        if not ticks or reported.keys() != self.by_rack.keys():
            raise ValueError("Incomplete rack inventory")
        weight = 100. / len(reported)
        details = []
        for rack, values in sorted(self.by_rack.items()):
            if len(values) != ticks:
                raise ValueError("Incomplete asset trace")
            heat, loss, temp, wet, power, breaker = zip(*values)
            peak = max(loss)
            if abs(peak - reported[rack]) > .000501:
                raise ValueError(f"Latched loss mismatch on rack {rack}")
            if peak == 0:
                continue
            components = (heat[0], max(heat) - heat[0], max(0., peak - max(heat)))
            timeline = history[rack]
            first_stop = next((t for t, name in timeline if name == "suppressed_by_water"), None)
            relapse = next((t for t, name in timeline if name == "fire_smouldering"
                            and first_stop is not None and t > first_stop), None)
            overlaps = [dict(tick=t, power=power[t], breaker=breaker[t])
                        for t in range(ticks) if wet[t] and power[t] > .5]
            details.append(dict(rack=rack, peak_loss_tick=loss.index(peak),
                                highest_temperature=max(temp), hottest_tick=temp.index(max(temp)),
                                first_water_tick=wet.index(True) if any(wet) else None,
                                water_ticks=sum(wet), loaded_water=overlaps,
                                fire_event_recorded=bool(timeline), suppressed_tick=first_stop,
                                subsequent_smoulder_tick=relapse,
                                **{k: round(weight * v, 7) for k, v in zip(COMPONENTS, components)}))
        totals = {k: round(sum(d[k] for d in details), 6) for k in COMPONENTS}
        if abs(100 - sum(totals.values()) - score["asset_score"]) > .0051:
            raise ValueError("Asset diagnostics disagree with the official score")
        return dict(**totals, damaged_racks=details)


def summarize(rows):
    details = [d for row in rows for d in row["asset_diagnostics"]["damaged_racks"]]
    return dict(mean_points_lost={k: round(mean(row["asset_diagnostics"][k] for row in rows), 5)
                                  for k in COMPONENTS},
                damaged_rack_episodes=len(details),
                wet_rack_episodes=sum(d["water_ticks"] > 0 for d in details),
                wet_without_recorded_fire_event=sum(d["water_ticks"] > 0 and not d["fire_event_recorded"]
                                                     for d in details),
                loaded_water_rack_ticks=sum(len(d["loaded_water"]) for d in details),
                smoulder_after_water_rack_episodes=sum(d["subsequent_smoulder_tick"] is not None for d in details))
