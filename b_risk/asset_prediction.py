"""Observation-only asset forecasts for the Siemens simulator. No command permissions.

One history per rack per B epoch. All horizons use independent simulator
sample ticks, not HTTP receipts. No evaluator state or episode labels.
"""
from collections import deque
from dataclasses import dataclass, field
from math import ceil, floor

from .risk_estimator import valid_number

BREAKER_LIMIT = .95
DAMAGE_TEMP = 80.
BREAKER_HORIZON = 10
SPREAD_HORIZON = 20
REHEAT_HORIZON = 60
HISTORY = 8


def _slope(series):
    """Least squares over a short, consecutive window. Ignore one-step noise."""
    if len(series) < 3:
        return None
    center = (len(series) - 1) / 2
    return sum((i - center) * v for i, v in enumerate(series)) / sum(
        (i - center) ** 2 for i in range(len(series)))


def _pair(view, kind, tick):
    channels = view["sensor_evidence"]["channels"]
    rows = (channels.get(f"rack{view['rack_id']}-{side}-{kind}", {}) for side in ("top", "bottom"))
    values = [r["measured_value"] for r in rows if r.get("state") == "fresh"
              and type(r.get("last_good_tick")) is int and r["last_good_tick"] == tick
              and valid_number(r.get("measured_value"), -20 if kind == "temperature" else 0)]
    return max(values) if len(values) == 2 else None


def _feedback(view, device):
    row = view["signals"].get(device, {})
    if (row.get("faulted") is False and valid_number(row.get("effective"), 0, 1)
            and valid_number(row.get("commanded"), 0, 1) and row["commanded"] in (0, 1)):
        return row
    return None


@dataclass
class History:
    tick: int | None = None
    levels: deque = field(default_factory=lambda: deque(maxlen=HISTORY))
    temperatures: deque = field(default_factory=lambda: deque(maxlen=HISTORY))
    last_wet: int | None = None
    heat_memory: float | None = None


def predict_breaker(history, view, new_tick):
    """Estimate time to *below* .95. Sudden outages have no predictable lead."""
    row = _feedback(view, "power_breaker")
    if row is None or row["commanded"] != 1 or row["effective"] < BREAKER_LIMIT:
        history.levels.clear()
        if row is None:
            status = "fault" if view["signals"].get("power_breaker", {}).get("faulted") is True else "unknown"
        else:
            status = "inactive" if row["commanded"] == 0 else "insufficient"
        return dict(status=status, ticks_left=None, warning=False)
    if new_tick:
        # Feedback, not the command target, establishes the isolation level.
        history.levels.append(row["effective"])
    slope = _slope(history.levels)
    eta = None
    if slope is not None and slope < -1e-6:
        eta = 1 + floor((row["effective"] - BREAKER_LIMIT) / -slope + 1e-8)
    warning = eta is not None and eta <= BREAKER_HORIZON
    status = "degrading" if warning else ("monitoring" if slope is not None else "learning")
    return dict(status=status, ticks_left=eta, warning=warning,
                drop_per_tick=None if slope is None else round(max(0., -slope), 6))


def predict_reignition(history, heat, slope, water, breaker, tick):
    """Compare the cooling and isolation windows after measured suppression."""
    if heat is None or history.heat_memory is None or water is None:
        return dict(status="unknown", warning=False, cooling_ticks=None)
    wet = water["effective"] >= .5
    if wet:
        history.last_wet = tick
    # 缓慢衰减的实测峰值是余热指标，不能当作材料真实温度。
    recent = history.last_wet is not None and tick - history.last_wet <= REHEAT_HORIZON
    cooling = 0 if heat < DAMAGE_TEMP else None
    if cooling is None and slope is not None and slope < -.05:
        cooling = 1 + floor((heat - DAMAGE_TEMP) / -slope)
    eta = breaker["ticks_left"]
    mismatch = heat >= DAMAGE_TEMP and (cooling is None or (eta is not None and cooling + 2 >= eta))
    rising = slope is not None and slope > .15
    hot = history.heat_memory >= DAMAGE_TEMP
    exposed = not wet or breaker["status"] in ("fault", "insufficient", "inactive", "unknown")
    warning = recent and hot and (mismatch or exposed or breaker["warning"] or rising)
    status = ("reheating" if warning and rising else "at_risk" if warning else
              "watch" if recent else "no_recent_water")
    return dict(status=status, warning=warning, cooling_ticks=cooling,
                heat_memory=round(history.heat_memory, 2), wet=wet,
                rise_per_tick=None if slope is None else round(slope, 3))


def predict_spread(rack, incoming, frames):
    """Estimate the next high-temperature exposure from connected hotter racks."""
    heat, smoke, slope = frames[rack]
    if heat is None or smoke is None or any(frames[n][0] is None for n in incoming):
        return dict(status="unknown", warning=False, sources=[])
    sources = sorted(n for n in incoming if frames[n][0] >= 60 and frames[n][0] >= heat + 15)
    gradient = max((frames[n][0] - heat for n in sources), default=0.)
    # 外部热源只用于估算相邻柜受热，不替代本柜的火情和隔离证据。
    rate = max(0., slope or 0.) + min(2., gradient * .01)
    eta = ceil((DAMAGE_TEMP - heat) / rate) if heat < DAMAGE_TEMP and rate > 0 else None
    warning = bool(sources and eta is not None and eta <= SPREAD_HORIZON and
                   (smoke >= 2 or (slope is not None and slope >= .5)))
    return dict(status="exposed" if heat >= DAMAGE_TEMP else "approaching" if warning else
                "neighbor_hot" if sources else "clear", warning=warning, sources=sources,
                ticks_to_80=eta if sources else None, projected_peak=round(heat + SPREAD_HORIZON * rate, 2))


class AssetPredictor:
    def __init__(self):
        self.history = {}

    def reset(self):
        self.history.clear()

    def update(self, views, neighbors, tick, now):
        frames, outputs, expiry = {}, {}, {}
        # 先读取同一帧的所有机柜，再计算邻柜影响，结果与遍历顺序无关。
        for rack, v in views.items():
            expires = min(v.get("hazard_valid_until") or 0, v.get("feedback_valid_until") or 0)
            expiry[rack] = expires
            if type(tick) is not int or tick < 0 or now >= expires:
                self.history.pop(rack, None)
                frames[rack] = (None, None, None)
                continue
            h = self.history.setdefault(rack, History())
            if h.tick is not None and tick not in (h.tick, h.tick + 1):
                h = self.history[rack] = History()
            new_tick = h.tick != tick
            h.tick = tick
            breaker = predict_breaker(h, v, new_tick)
            heat, smoke = _pair(v, "temperature", tick), _pair(v, "smoke", tick)
            if heat is None or smoke is None:
                h.temperatures.clear()
                h.heat_memory = None
                heat = None
            elif new_tick or h.heat_memory is None:
                h.temperatures.append(heat)
                h.heat_memory = max(heat, .97 * h.heat_memory + .03 * heat) if h.heat_memory is not None else heat
            slope = _slope(h.temperatures)
            reheat = predict_reignition(h, heat, slope, _feedback(v, "sprinkler"), breaker, tick)
            frames[rack] = (heat, smoke, slope)
            outputs[rack] = dict(tick=tick, breaker=breaker, reignition=reheat)

        for rack, v in views.items():
            if rack not in outputs:
                v["predictions"] = {}
                continue
            peers = neighbors[rack]
            result = outputs[rack]
            result["spread"] = predict_spread(rack, peers, frames)
            # A missing neighbor disables spread estimation, not local breaker telemetry.
            result["valid_until"] = (expiry[rack] if result["spread"]["status"] == "unknown"
                                     else min(expiry[n] for n in (*peers, rack)))
            result["alerts"] = [k for k in ("breaker", "reignition", "spread") if result[k]["warning"]]
            v["predictions"] = result
