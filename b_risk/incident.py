"""Incident lifecycle for the Siemens simulator. No transport and no stored approvals."""
from dataclasses import dataclass, field

from .active_control import RoomControl
from .asset_prediction import AssetPredictor
from .rack_evidence import at, pair
from .risk_estimator import valid_number

WARNINGS = ("alarm", "evac_light")
LOCAL_DWELL = 5
SITE_DWELL = 15
FAN_RESTART_TICKS = 30
ROOM = frozenset(range(1, 11))


def gas_emergency(view):
    """Distinguish a reported discharge or measured leak from detector noise."""
    gas = pair(view, "gas_agent")
    oxygen = pair(view, "oxygen")
    return (view["gas_release_feedback"] == "requested_or_effective" or
            bool(gas and (max(gas) >= 10 or (max(gas) > 0 and oxygen and min(oxygen) < 19.5))))


def clean_tick(view, sensors):
    """Only independent, coherent, measured observations count towards signal release."""
    if (view["occupancy_risk"]["visibility_fault"]["state"] != "clear"
            or view["occupancy"] == "presence_indicated" or not view["atmosphere_recovered"]
            or not all(at(view, d, 0) for d in ("gas_pump", "door_lock", "sprinkler"))):
        return None
    tests = {"temperature": lambda x: x < 45, "smoke": lambda x: x < 2,
             "oxygen": lambda x: x >= 19.5, "gas_agent": lambda x: x == 0,
             "proximity": lambda x: x == 0}
    ticks = set()
    for kind, test in tests.items():
        values = pair(view, kind)
        if not values or not all(map(test, values)):
            return None
        for side in ("top", "bottom"):
            ticks.add(view["sensor_evidence"]["channels"][f"rack{view['rack_id']}-{side}-{kind}"]["last_good_tick"])
    for side in ("top", "bottom"):
        name = f"rack{view['rack_id']}-{side}-co2"
        q = sensors.get("quality", {}).get(name)
        if (not isinstance(q, dict) or q.get("status") != "good" or q.get("age_seconds") != 0
                or not valid_number(sensors.get("readings", {}).get(name), 0, 1000)
                or type(q.get("sample_tick")) is not int):
            return None
        ticks.add(q["sample_tick"])
    if len(ticks) == 1:
        tick = ticks.pop()
        return tick if type(tick) is int and tick >= 0 else None
    return None


@dataclass
class Incident:
    phase: str = "normal"
    site: bool = False
    last_tick: int | None = None
    clean: int = 0
    owned: set = field(default_factory=set)
    withdrawing: set = field(default_factory=set)

    plume_since: int | None = None
    fan_sample: int | None = None
    fan_evidence: int = 0
    fan_restart: int = 0

    def interrupt(self):
        self.fan_evidence = 0
        self.clean = 0
        if self.phase != "normal":
            self.phase = "recovery_pending"

    def fan_ready(self, view, eligible):
        # 只累计不同帧。证据丢失立即撤回，重新启动则限频。
        channel = view["sensor_evidence"]["channels"].get(f"rack{view['rack_id']}-top-smoke", {})
        tick = channel.get("last_good_tick")
        if type(tick) is not int or not eligible:
            self.fan_evidence = 0
            return False
        if tick != self.fan_sample:
            self.fan_evidence = self.fan_evidence + 1 if self.fan_sample == tick - 1 else 1
            self.fan_sample = tick
        return tick >= self.fan_restart and self.fan_evidence >= 2

    def update(self, view, *, site, confirmed, tick, room_clear, frame_tick):
        # 只恢复自己在本回合成功开启的设备。外部目标改变时立即放弃控制权。
        for device in tuple(self.owned):
            row = view["signals"].get(device, {})
            if row.get("commanded") != 1 or row.get("faulted") is not False:
                self.owned.discard(device)
        waiting_signals = self.withdrawing.intersection(WARNINGS)
        for device in tuple(self.withdrawing):
            if at(view, device, 0) or view["signals"].get(device, {}).get("commanded") == 1:
                self.withdrawing.discard(device)
        local = view["occupancy_risk"]["visibility_fault"]["warning_requested"]
        if site or local:
            self.site |= site
            self.clean = 0
            self.last_tick = frame_tick
            self.phase = "emergency" if confirmed else "suspected"
        elif (waiting_signals and not (self.owned | self.withdrawing).intersection(WARNINGS)
              and all(at(view, d, 0) for d in waiting_signals)):
            self.phase, self.site, self.clean = "normal", False, 0
        elif self.phase != "normal":
            if tick is None or tick != frame_tick:
                self.interrupt()
                if frame_tick is not None:
                    self.last_tick = frame_tick
            elif self.last_tick is None or tick > self.last_tick:
                self.clean = self.clean + 1 if self.last_tick == tick - 1 else 1
                self.last_tick = tick
            required = SITE_DWELL if self.site else LOCAL_DWELL
            if self.clean < required or not room_clear:
                # 不在等待回读时仅因其他机柜的单帧缺失重发开启命令。
                # 新危险和本地可见性故障仍由上面的分支立即接管。
                self.phase = "restoring" if self.withdrawing.intersection(WARNINGS) else "recovery_pending"
            elif not (self.owned | self.withdrawing).intersection(WARNINGS):
                self.phase, self.site, self.clean = "normal", False, 0
            elif self.phase == "restoring" or self.withdrawing.intersection(WARNINGS):
                self.phase = "restoring"
            else:
                self.phase = "recovery_review"
        releasing = (self.phase in ("recovery_review", "restoring") and room_clear
                     and self.clean >= (SITE_DWELL if self.site else LOCAL_DWELL))
        return dict(phase=self.phase, site=self.site, clean_ticks=self.clean,
                    required_ticks=SITE_DWELL if self.site else LOCAL_DWELL,
                    owned=sorted(self.owned), waiting_feedback=sorted(self.withdrawing),
                    release=sorted(self.owned.intersection(WARNINGS)) if releasing else [],
                    signal=self.phase in ("suspected", "emergency", "recovery_pending"))


class IncidentManager:
    """One tracker per rack and epoch. B's publication lock serializes changes."""
    def __init__(self):
        self.racks = {rack: Incident() for rack in ROOM}
        self.predictor = AssetPredictor()
        self.control = RoomControl(ROOM)

    def accepted(self, name, value, source):
        prefix, _, device = name.partition("-")
        if device not in (*WARNINGS, "exhaust_fan"):
            return
        state = self.racks[int(prefix[4:])]
        if value == 1:
            state.withdrawing.discard(device)
            if source == "automatic":
                state.owned.add(device)
            else:
                state.owned.discard(device)
        elif device in state.owned:
            state.owned.remove(device)
            state.withdrawing.add(device)
            if device in WARNINGS:
                state.phase = "restoring"
            elif device == "exhaust_fan":
                state.fan_restart = (state.fan_sample or 0) + FAN_RESTART_TICKS
                state.fan_evidence = 0

    def interrupt(self):
        self.predictor.reset()
        self.control.interrupt()
        for state in self.racks.values():
            state.interrupt()

    def update(self, views, sensors, neighbors, now, max_age):
        if views.keys() != ROOM:
            self.interrupt()
            return
        confirmed = any(v["hazard_active"] or v["early_fire_evidence"] for v in views.values())
        # 仅用测量值，不依赖模拟器的事故标签或内部人员状态。
        for v in views.values():
            v["gas_emergency"] = gas_emergency(v)
            confirmed |= v["gas_emergency"]
        site = confirmed or any(v["early_warning"] or v["hazard_projected"] for v in views.values())
        ticks = {r: clean_tick(v, sensors) for r, v in views.items()}
        frame_tick = max((q["sample_tick"] for q in sensors.get("quality", {}).values()
                          if isinstance(q, dict) and type(q.get("sample_tick")) is int), default=None)
        self.predictor.update(views, neighbors, frame_tick, now)
        room_clear = not site and frame_tick is not None and set(ticks.values()) == {frame_tick}
        deadlines = {r: min(v["sensor_evidence"]["life_sensors_valid_until"],
                            v["feedback_valid_until"] or 0, now + max_age) for r, v in views.items()}
        for rack, view in views.items():
            state = self.racks[rack]
            incident = state.update(view, site=site, confirmed=confirmed, tick=ticks[rack],
                                    room_clear=room_clear, frame_tick=frame_tick)
            incident["valid_until"] = min(deadlines.values()) if room_clear else 0.
            view["incident"] = incident
            plan = asset_plan(view, views, neighbors[rack], state, deadlines, frame_tick)
            # 预测只能暂缓新操作，不能放行命令、取消停水或跳过 B/C。
            pred = view["predictions"]
            plan["fan_held"] = bool(plan["exhaust"] == 1 and pred.get("alerts")
                                    and now < pred["valid_until"])
            if plan["fan_held"]:
                plan["exhaust"] = None
            view["asset_plan"] = plan
        self.control.update(views, neighbors, frame_tick, now)


def asset_plan(view, views, neighbors, state, deadlines, frame_tick):
    """Discourage water damage on cooler racks exposed to a hotter neighbor's plume.

    Only the simulator's exhaust actuator is considered for smoke removal. It can
    vent suppressant, so gas evidence and feedback in adjacent racks matter too.
    """
    group = [view, *(views[n] for n in neighbors)]
    heat, smoke = pair(view, "temperature"), pair(view, "smoke")
    air_ok = all(v["atmosphere_recovered"] and at(v, "gas_pump", 0) for v in group)
    clear = bool(heat and smoke and air_ok and at(view, "hvac", 0))
    plume = bool(heat and smoke and max(smoke) >= 2 and max(heat) < 60 and max(smoke) < 20 and any(
        pair(v, "temperature") and max(pair(v, "temperature")) >= max(heat) + 25
        and v["hazard_active"] for v in group[1:]))
    # 只有单侧升温且仍在早期预警区间才给烟雾扩散假设留出最多三个 tick。
    # 两侧同时升温、超过独立报警阈值或已经有喷淋请求时，不再暂缓。
    uncertain = (plume and min(heat) < 45 <= max(heat) and frame_tick is not None
                 and at(view, "sprinkler", 0))
    if not uncertain:
        state.plume_since = None
    elif state.plume_since is None:
        state.plume_since = frame_tick
    defer = uncertain and 0 <= frame_tick - state.plume_since < 3
    water = at(view, "sprinkler", 1, .5) and view["power_isolation_confirmed"]
    quiet = bool(heat and max(heat) < 45 and not view["hazard_projected"] and not view["hazard_active"])
    # No intervention on uncontained heat. An existing automatic fan can be withdrawn
    # immediately on lost prerequisites. Only a new observation can authorize a restart.
    fan_ok = clear and (quiet or water) and not view["egress_unconfirmed"]
    ready = state.fan_ready(view, fan_ok and max(smoke) >= 2)
    fan = None
    if "exhaust_fan" in state.owned:
        if not fan_ok or max(smoke) < .5:
            fan = 0
    elif ready and at(view, "exhaust_fan", 0):
        fan = 1
    return dict(defer_water=defer, neighbor_plume=plume, exhaust=fan, water_effective=water,
                fan_evidence=state.fan_evidence,
                valid_until=min(deadlines[v["rack_id"]] for v in group))
