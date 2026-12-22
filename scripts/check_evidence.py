"""Bounded integration check for one simulator policy. No real device or service."""
from itertools import product
import json

if __package__:
    from .delivery_lab import Lab
else:
    from delivery_lab import Lab

# The expected outcome is specified by case labels, independently of B and C.
LOAD = {
    "zero": (0, "good"),
    "boundary": (.25, "good"),
    "above": (.251, "good"),
    "absent": (None, "good"),
    "stale_zero": (0, "stale"),
    "missing_zero": (0, "missing"),
    "boolean": (False, "good"),
}
BREAKER = {
    "confirmed": {"commanded": 1, "effective": .95, "faulted": False},
    "weak": {"commanded": 1, "effective": .949, "faulted": False},
    "fault": {"commanded": 1, "effective": 1, "faulted": True},
    "wrong_target": {"commanded": 0, "effective": 1, "faulted": False},
    "absent": {"commanded": 1, "faulted": False},
}


def trial(top, bottom, breaker):
    """Fixed simulated early fire, sprinkler initially off. Return observed POSTs."""
    with Lab().open() as lab:
        lab.name = "rack5-sprinkler"
        sensors = lab.plant.sensors
        for side, state in (("top", top), ("bottom", bottom)):
            sensors["readings"][f"rack5-{side}-temperature"] = 46
            sensors["readings"][f"rack5-{side}-smoke"] = 3
            key = f"rack5-{side}-power"
            value, status = LOAD[state]
            if state == "absent":
                del sensors["readings"][key]
                sensors["count"] = len(sensors["readings"])
            else:
                sensors["readings"][key] = value
            sensors["quality"][key]["status"] = status
        lab.plant.actuators["details"]["rack5-power_breaker"] = BREAKER[breaker].copy()
        lab.advance(1)
        result = lab.propose()
        writes = [(path, data["json"]["value"]) for _, path, data in lab.plant.writes]
        return result, writes


def check():
    checked = allowed = replacements = 0
    violations = []
    for top, bottom, breaker in product(LOAD, LOAD, BREAKER):
        expected = (top in ("zero", "boundary") and bottom in ("zero", "boundary")
                    and breaker == "confirmed")
        result, writes = trial(top, bottom, breaker)
        starts = writes.count(("/actuator/rack5-sprinkler/command", 1))
        expected_status = "applied" if expected else "blocked"
        warning_only = {("/actuator/rack5-alarm/command", 1), ("/actuator/rack5-evac_light/command", 1)}
        valid_writes = (len(writes) == 1 if expected else set(writes) <= warning_only)
        if (starts != int(expected) or result["status"] != expected_status or not valid_writes
                or result.get("reason") in ("AUDIT_UNAVAILABLE", "INTEGRATION_REVIEW_ERROR")):
            violations.append(dict(top=top, bottom=bottom, breaker=breaker,
                                   expected=expected_status, observed=result["status"], writes=writes))
        checked += 1
        allowed += starts
        replacements += int(not expected and bool(writes))
    return dict(cases=checked, expected_starts=4, observed_starts=allowed,
                denied_cases_with_warning_writes=replacements, violations=violations)


if __name__ == "__main__":
    report = check()
    print(json.dumps(report, indent=2))
    raise SystemExit(int(bool(report["violations"])))
