"""Finite simulator checks. Independent expected decisions, no real Controller."""
from collections import Counter
from copy import deepcopy
from itertools import product
import json

if __package__:
    from .check_evidence import BREAKER, LOAD, check
else:
    from check_evidence import BREAKER, LOAD, check

from b_risk.incident import Incident
from c_safety_decision.kernel import DEVICES, Evidence, Policy

# Labels explicitly specify hazard and cooling expectations at the boundaries.
HEAT = {
    "cool": (25, 0, False, True),
    "warm_only": (45, 0, False, False),
    "smoke_only": (25, 20, True, False),
    "combined": (45, 2, True, False),
    "hot": (60, 0, True, False),
}
SIDES = ("top", "bottom")
ACTUATORS = ("alarm", "evac_light", "door_lock", "gas_pump", "power_breaker", "sprinkler", "hvac", "exhaust_fan")
WATER_LOADS = ("boundary", "above", "absent", "stale_zero", "boolean")
NOW = 100.


def evidence(heat, breaker, top, bottom, egress, age):
    temp, smoke, _, _ = HEAT[heat]
    readings, quality, devices = {}, {}, {}
    for side, load in zip(SIDES, (top, bottom)):
        power, status = LOAD[load]
        for kind, value in dict(temperature=temp, smoke=smoke, power=power, oxygen=21,
                                gas_agent=0, co2=430, proximity=0).items():
            key = f"rack5-{side}-{kind}"
            if value is not None:
                readings[key] = value
            quality[key] = dict(status=status if kind == "power" else "good", age_seconds=0, sample_tick=10)
    for device in ACTUATORS:
        on = int(device in ("alarm", "evac_light") or (device == "door_lock" and egress == "locked"))
        effective = .699 if device == "alarm" and egress == "weak" else on
        devices["rack5-" + device] = dict(commanded=on, effective=effective, faulted=False)
    devices["rack5-power_breaker"] = BREAKER[breaker].copy()
    return Evidence(5, "test", sensors=dict(readings=readings, quality=quality),
                    actuators=dict(details=devices), sensor_received_at=98. if age == "sensor" else NOW,
                    actuator_received_at=98. if age == "feedback" else NOW)


def expected(heat, breaker, top, bottom, egress, age, plume):
    """Expected C approvals for initially dry racks with no recovery or fan permit."""
    _, _, hazard, cooled = HEAT[heat]
    allowed = {("alarm", 1), ("evac_light", 1), ("door_lock", 0), ("gas_pump", 0)}
    if age != "sensor":
        allowed.add(("hvac", 0 if hazard else 1))
    if age != "fresh":
        return allowed
    if hazard and egress == "clear" and breaker not in ("fault", "absent"):
        allowed.add(("power_breaker", 1))
    if hazard and not plume and breaker == "confirmed" and top == bottom == "boundary":
        allowed.add(("sprinkler", 1))
    if (cooled or breaker != "confirmed" or top not in ("boundary", "above")
            or bottom not in ("boundary", "above")):
        allowed.add(("sprinkler", 0))
    return allowed


def kernel_check(policy=None, *, first_only=False):
    policy = policy or Policy()
    if set(ACTUATORS) != DEVICES:
        raise ValueError("Update the independent actuator inventory")
    counts, violations = Counter(), []
    cases = states = 0
    for context in product(HEAT, BREAKER, WATER_LOADS, WATER_LOADS, ("clear", "weak", "locked"),
                           ("fresh", "sensor", "feedback"), (False, True)):
        frame = evidence(*context[:-1])
        wanted = expected(*context)
        view = {"rack_id": 5, "asset_plan": {"defer_water": context[-1]}}
        states += 1
        for device, value in product(ACTUATORS, (0, 1)):
            cases += 1
            result = policy.evaluate(f"rack5-{device}", value, frame, NOW, assessment=view)
            if result.allowed:
                counts[f"{device}={value}"] += 1
            if result.allowed != ((device, value) in wanted):
                violations.append(dict(context=context, device=device, value=value, actual=result.code))
                if first_only:
                    return {"violations": violations}
    return dict(states=states, decisions=cases, approvals=dict(counts), violations=violations)


def release_check():
    """Corrupt one requirement at a time even though the supplied B review claims clearance."""
    policy = Policy()
    base = evidence("cool", "confirmed", "boundary", "boundary", "clear", "fresh")
    issues, cases = [], 0
    unsafe = dict(temperature=45, smoke=2, oxygen=19.49, gas_agent=.01, co2=1001, proximity=1)
    for device, site in product(("alarm", "evac_light"), (False, True)):
        required = 15 if site else 5
        permit = dict(phase="recovery_review", owned=[device], release=[device], valid_until=101.,
                      clean_ticks=required, site=site)

        def trial(label, frame=base, **overrides):
            nonlocal cases
            view = dict(rack_id=5, incident={**permit, **overrides})
            decision = policy.evaluate("rack5-" + device, 0, frame, NOW, assessment=view)
            cases += 1
            if decision.allowed != (label == "positive"):
                issues.append([device, site, label, decision.code])

        trial("positive")
        trial("expired", valid_until=NOW)
        trial("short", clean_ticks=required - 1)
        trial("foreign", owned=[])
        trial("revoked", release=[])
        trial("relapse", phase="emergency")
        for kind, side, change in product(unsafe, SIDES, ("unsafe", "stale", "missing")):
            frame = deepcopy(base)
            key = f"rack5-{side}-{kind}"
            if change == "unsafe":
                frame.sensors["readings"][key] = unsafe[kind]
            else:
                frame.sensors["quality"][key]["status"] = change
            trial(key + change, frame)
        for other in (device, "door_lock", "gas_pump", "sprinkler"):
            frame = deepcopy(base)
            frame.actuators["details"]["rack5-" + other]["faulted"] = True
            trial(other + " fault", frame)
    return dict(cases=cases, violations=issues)


def ventilation_check():
    """Challenge a positive fan plan with independent fresh, missing and unsafe prerequisites."""
    policy = Policy()
    issues = []
    cases = allowed = 0
    for hot, water, breaker, power, egress, atmosphere, permit in product(
            (False, True), (False, True), ("confirmed", "weak"), ("boundary", "above"),
            ("clear", "weak", "locked"), ("clean", "low_oxygen", "gas", "pump", "missing", "hvac"),
            ("ready", "early", "expired", "absent")):
        frame = evidence("hot" if hot else "cool", breaker, power, "boundary", egress, "fresh")
        for side in SIDES:
            frame.sensors["readings"][f"rack5-{side}-smoke"] = 6
        devices = frame.actuators["details"]
        if water:
            devices["rack5-sprinkler"].update(commanded=1, effective=.5)
        if atmosphere == "low_oxygen":
            frame.sensors["readings"]["rack5-bottom-oxygen"] = 19.49
        elif atmosphere == "gas":
            frame.sensors["readings"]["rack5-top-gas_agent"] = .01
        elif atmosphere == "missing":
            del frame.sensors["quality"]["rack5-top-gas_agent"]
        elif atmosphere in ("pump", "hvac"):
            device = "gas_pump" if atmosphere == "pump" else "hvac"
            devices["rack5-" + device].update(commanded=1, effective=1)
        plan = dict(exhaust=1, fan_evidence=1 if permit == "early" else 2,
                    valid_until=NOW if permit == "expired" else NOW + 1)
        view = dict(rack_id=5, asset_plan={} if permit == "absent" else plan)
        want = (permit == "ready" and egress == "clear" and atmosphere == "clean"
                and (not hot or (water and breaker == "confirmed" and power == "boundary")))
        result = policy.evaluate("rack5-exhaust_fan", 1, frame, NOW, assessment=view)
        if result.allowed != want:
            issues.append([hot, water, breaker, power, egress, atmosphere, permit, result.code])
        cases += 1
        allowed += result.allowed
    return dict(cases=cases, approvals=allowed, violations=issues)


def sequence_check():
    """Explore short local observation traces with an independent clean-tick counter."""
    view = {"signals": {"alarm": dict(commanded=1, effective=1, faulted=False)},
            "occupancy_risk": {"visibility_fault": {"warning_requested": False}}}
    violations, traces, positives = [], 0, 0
    for trace in product(("fresh", "repeat", "missing", "danger"), repeat=6):
        tracker = Incident(phase="suspected", owned={"alarm"}, last_tick=0)
        tick, clean = 0, 0
        traces += 1
        for event in trace:
            tick += int(event != "repeat")
            if event == "fresh":
                clean += 1
            elif event != "repeat":
                clean = 0
            danger = event == "danger"
            view["occupancy_risk"]["visibility_fault"]["warning_requested"] = danger
            observation = None if event == "missing" else tick
            row = tracker.update(view, site=False, confirmed=False, tick=observation, frame_tick=tick,
                                 room_clear=event in ("fresh", "repeat"))
            if bool(row["release"]) != (clean >= 5):
                violations.append(trace)
                break
            positives += bool(row["release"])
    return dict(traces=traces, steps_per_trace=6, eligible_steps=positives, violations=violations)


class Mutant(Policy):
    """Faults confined to the verifier, never installed in the proxy."""
    def __init__(self, fault):
        super().__init__()
        self.fault = fault

    def evaluate(self, name, value, *args, **kwargs):
        from dataclasses import replace
        actual = super().evaluate(name, value, *args, **kwargs)
        if self.fault == "deny_all":
            return replace(actual, outcome="block")
        if value == 1 and name == "rack5-" + self.fault:
            return replace(actual, outcome="allow")
        return actual


def verify():
    detected = {name: bool(kernel_check(Mutant(name), first_only=True)["violations"])
                for name in ("gas_pump", "sprinkler", "door_lock", "deny_all")}
    checks = dict(kernel=kernel_check(), release=release_check(), ventilation=ventilation_check(),
                  sequences=sequence_check(), proxy=check())
    passed = all(detected.values()) and not any(group["violations"] for group in checks.values())
    return dict(passed=passed, faults_detected=detected, **checks)


if __name__ == "__main__":
    report = verify()
    print(json.dumps(report, indent=2))
    raise SystemExit(int(not report["passed"]))
