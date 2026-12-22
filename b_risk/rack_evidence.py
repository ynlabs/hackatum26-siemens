"""Read-only checks on the current B publication for the challenge simulator."""
from .risk_estimator import valid_number


def at(view, device, target, minimum=.99):
    row = view["signals"].get(device, {})
    value = row.get("effective")
    return (row.get("faulted") is False and valid_number(row.get("commanded"), 0, 1)
            and row["commanded"] == target and valid_number(value, 0, 1)
            and (value >= minimum if target else value <= .01))


def pair(view, kind):
    channels = view["sensor_evidence"]["channels"]
    rows = [channels.get(f"rack{view['rack_id']}-{side}-{kind}", {}) for side in ("top", "bottom")]
    if all(r.get("state") == "fresh" and valid_number(r.get("measured_value"), -20 if kind == "temperature" else 0)
           for r in rows):
        return tuple(r["measured_value"] for r in rows)
    return ()
