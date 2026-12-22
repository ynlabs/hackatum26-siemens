"""Simulator-only incident coordination. No I/O, device permissions or ground truth.

B calls this once per publication. Rereading a frame after a command may change
device feedback, but must never increase a sample count or renew a review.
"""
from collections import deque
from dataclasses import dataclass, field

from .asset_prediction import DAMAGE_TEMP
from .interlock import water_isolation_observed
from .rack_evidence import at, pair

EFFECT_WAIT = 5
COOLING_SAMPLES = 3
STOP_MARGIN = 2


@dataclass
class SuppressionLoop:
    tick: int | None = None
    pending_since: int | None = None
    wet_heat: deque = field(default_factory=lambda: deque(maxlen=COOLING_SAMPLES))
    was_wet: bool = False

    def interrupt(self):
        self.tick = self.pending_since = None
        self.wet_heat.clear()
        self.was_wet = False

    def observe(self, view, tick, heat, smoke):
        """Check actual water delivery, response and time left before isolation loss."""
        if self.tick is not None and tick not in (self.tick, self.tick + 1):
            self.interrupt()
        self.tick = tick
        pred = view["predictions"]
        water = view["signals"].get("sprinkler", {})
        requested = water.get("commanded") == 1
        wet = pred["reignition"].get("wet") is True
        isolated = water_isolation_observed(view["rack_id"], view["signals"],
                                            view["sensor_evidence"]["channels"], max_load=.45)
        hot = heat >= DAMAGE_TEMP
        clear = heat < 45 and smoke < 2 and not view["hazard_projected"]
        if not requested or wet:
            self.pending_since = None
        elif self.pending_since is None:
            self.pending_since = tick
        wait = tick - self.pending_since if self.pending_since is not None else 0
        if wet:
            self.was_wet = True
            if self.wet_heat and self.wet_heat[-1][0] == tick:
                self.wet_heat.pop()
            self.wet_heat.append((tick, heat))
        else:
            self.wet_heat.clear()
            if clear and not requested:
                self.was_wet = False

        # 只用有效喷水之后的读数判断降温，避免把启动前的升温当成灭火失败。
        cooling = 0 if not hot else None
        rate = None
        if len(self.wet_heat) == COOLING_SAMPLES:
            rate = (self.wet_heat[0][1] - heat) / (COOLING_SAMPLES - 1)
            if hot and rate > .05:
                cooling = int((heat - DAMAGE_TEMP) / rate) + 1
        left = pred["breaker"]["ticks_left"]
        margin = left - cooling - STOP_MARGIN if left is not None and cooling is not None else None
        reason = None
        if water.get("faulted") is True and (requested or view["hazard_active"]):
            phase, reason = "fault", "SPRINKLER_FAULTED"
        elif pred["reignition"]["status"] == "unknown":
            phase = "unknown"
        elif not isolated and (requested or wet or (self.was_wet and not clear)):
            phase, reason = "isolation_lost", "SUPPRESSION_ISOLATION_LOST"
        elif requested and not wet:
            phase = "waiting_effect"
            if wait >= EFFECT_WAIT:
                reason = "SUPPRESSION_NOT_EFFECTIVE"
        elif wet and not requested:
            phase = "stopping"
        elif wet and hot and rate is not None and rate <= .05:
            phase, reason = "stalled", "SUPPRESSION_NOT_COOLING"
        elif wet and hot and margin is not None and margin <= 0:
            phase, reason = "short_window", "COOLING_OUTLASTS_ISOLATION"
        elif wet:
            phase = "cooling" if rate is not None and rate > .05 else "verifying"
            if clear:
                phase = "cooled"
        elif self.was_wet:
            phase = "residual_heat"
            if pred["reignition"]["warning"]:
                reason = "REHEAT_AFTER_WATER"
        elif view["hazard_active"] or view["early_fire_evidence"]:
            phase = "ready" if view["power_isolation_confirmed"] else "awaiting_isolation"
        else:
            phase = "monitoring"
        return dict(phase=phase, escalation=reason, wait_ticks=wait, cooling_ticks=cooling,
                    isolation_ticks=left, margin_ticks=margin, wet_samples=len(self.wet_heat))


@dataclass
class AdaptiveTiming:
    started: int | None = None
    deadline: int | None = None

    def remaining(self, view, tick, heat, smoke, sources_cooling):
        """Bound only the first ambiguous plume review. Escalation ends it immediately."""
        pred = view["predictions"]
        rate = pred["reignition"].get("rise_per_tick")
        if view["incident"]["phase"] == "normal" and max(heat) < 45 and max(smoke) < 2:
            self.started = self.deadline = None
        # 仅单侧轻微升温且邻柜有独立高温证据时，才复核首次隔离请求。
        eligible = (sources_cooling and view["asset_plan"]["neighbor_plume"] and view["asset_plan"]["defer_water"]
                    and pred["spread"]["status"] != "unknown"
                    and min(heat) < 45 <= max(heat) < 55 and 2 <= max(smoke) < 5
                    and view["early_fire_evidence"] and not view["hazard_active"]
                    and not view["hazard_projected"] and not pred["alerts"]
                    and not view["egress_unconfirmed"] and not view["gas_emergency"]
                    and view["atmosphere_recovered"]
                    and at(view, "power_breaker", 0)
                    and at(view, "sprinkler", 0) and rate is not None and rate < .5)
        if not eligible:
            if self.started is not None:
                self.deadline = self.started
            return 0
        window = 3 if rate < .15 else 2
        if self.started is None:
            self.started, self.deadline = tick, tick + window
        self.deadline = min(self.deadline, self.started + window)
        return max(0, self.deadline - tick) if tick >= self.started else 0


class RoomControl:
    def __init__(self, racks):
        self.loops = {r: SuppressionLoop() for r in racks}
        self.timing = {r: AdaptiveTiming() for r in racks}

    def interrupt(self):
        for r, loop in self.loops.items():
            loop.interrupt()
            # 不因丢帧重复获得同一轮复核时间。新回合会重建 RoomControl。
            timing = self.timing[r]
            timing.deadline = timing.started

    def update(self, views, neighbors, tick, now):
        """First observe all racks, then coordinate using directed, same-frame edges."""
        frames, controls = {}, {}
        for r, v in views.items():
            v["asset_plan"]["defer_isolation"] = False
            v["control"] = {}
            pred = v["predictions"]
            heat, smoke = pair(v, "temperature"), pair(v, "smoke")
            if (not heat or not smoke or type(tick) is not int or pred.get("tick") != tick
                    or now >= pred.get("valid_until", 0) or any(
                        v["sensor_evidence"]["channels"][f"rack{r}-{side}-{kind}"].get("last_good_tick") != tick
                        for kind in ("temperature", "smoke") for side in ("top", "bottom"))):
                self.loops[r].interrupt()
                self.timing[r].deadline = self.timing[r].started
                continue
            frames[r] = (heat, smoke)
            controls[r] = self.loops[r].observe(v, tick, max(heat), max(smoke))
            controls[r].update(tick=tick, downstream=[])
        for r, (heat, smoke) in frames.items():
            v, status = views[r], controls[r]
            # 只按有向上游边关联热源。相邻关系永远不能单独授权断电或喷水。
            upstream = sorted(n for n in neighbors[r] if n in frames and
                              max(frames[n][0]) >= max(DAMAGE_TEMP, max(heat) + 25))
            for n in upstream:
                controls[n]["downstream"].append(r)
            critical = any(controls[n]["escalation"] for n in upstream)
            zone = ("source" if max(heat) >= DAMAGE_TEMP else "exposed" if upstream else
                    "local" if v["hazard_active"] or v["early_fire_evidence"] else "normal")
            # 只有上游已确认喷水且连续观测表明正在降温，才允许短时复核。
            cooling = bool(upstream) and all(controls[n]["phase"] == "cooling" for n in upstream)
            remaining = self.timing[r].remaining(v, tick, heat, smoke, cooling)
            v["asset_plan"]["defer_isolation"] = remaining > 0
            status.update(zone=zone, upstream=upstream, peer_critical=critical,
                          sources_cooling=cooling, review_ticks=remaining)
        for r, status in controls.items():
            status["downstream"].sort()
            linked = status["upstream"] + status["downstream"]
            status["valid_until"] = min(views[n]["predictions"]["valid_until"] for n in [r, *linked])
            if status["review_ticks"]:
                status["valid_until"] = min(status["valid_until"], views[r]["asset_plan"]["valid_until"])
                if now >= status["valid_until"]:
                    views[r]["asset_plan"]["defer_isolation"] = False
                    status["review_ticks"] = 0
            # 仅在动作同级时使用，停水、停止气体和疏散的优先级不变。
            status["priority"] = (0 if status["escalation"] or status["peer_critical"] else
                                  1 if status["downstream"] else 2 if status["upstream"] else 3)
            views[r]["control"] = status


def current_control(view, now):
    """Expire coordination independently without mutating B's publication."""
    control = view.get("control", {})
    if not control or now < control["valid_until"]:
        return view
    return {**view, "control": {}, "asset_plan": {**view["asset_plan"], "defer_isolation": False}}
