"""Offline narrative demo: python -B -m c_safety.demo. Never uses HTTP."""
import json

from .execution import Coordinator, Plan
from .kernel import Evidence, Policy, SnapshotStore


def observation(now, *, lights=0, breaker=0, power=2):
    readings, quality = {}, {}
    for side in ("top", "bottom"):
        for kind, value in {"temperature": 70, "smoke": 25, "power": power}.items():
            name = f"rack5-{side}-{kind}"
            readings[name] = value
            quality[name] = {"status": "good", "sample_tick": int(now), "age_seconds": 0}
    details = {}
    for device, value in {"alarm": lights, "evac_light": lights, "door_lock": 0,
                          "power_breaker": breaker}.items():
        details[f"rack5-{device}"] = {"commanded": value, "effective": value, "faulted": False}
    return Evidence(5, "demo", {"version": int(now), "readings": readings, "quality": quality},
                    {"details": details}, {"occupancy": "possibly_occupied"}, now, now, now)


class FakeController:
    def __init__(self):
        self.sent = []

    def send(self, command):
        self.sent.append(command.name)
        return {"status": "applied"}  # Deliberately does NOT change feedback.


def main():
    now = [100.]
    store, policy, transport = SnapshotStore("demo"), Policy(), FakeController()
    store.publish(observation(now[0]))
    c = Coordinator(store, transport, policy=policy, clock=lambda: now[0], dry_run=False,
                    automatic_actions={("alarm", 1), ("evac_light", 1)})
    events = []

    def describe(label, outcome, code):
        row = {"case": label, "outcome": outcome, "reason_code": code}
        events.append(row)
        print(json.dumps(row, ensure_ascii=False))

    gas = policy.evaluate("rack5-gas_pump", 1, store.current(5), now[0])
    describe("人员可能在场，AI 请求放气", gas.outcome, gas.code)
    p = Plan.signaling("evacuate", store.current(5), gas)
    c.advance(p)
    describe("替代方案已发警报，但不能冒充实际生效", c.records["evacuate:0"].status,
             c.records["evacuate:0"].code)
    now[0] = 101.
    store.publish(observation(now[0], lights=1))
    c.advance(p)
    c.advance(p)
    now[0] = 102.
    store.publish(observation(now[0], lights=1))
    c.advance(p)
    describe("警报与疏散灯逐步确认，未自动重放放气", p.status, "SIGNALING_ONLY")
    d = policy.evaluate("rack5-sprinkler", 1, store.current(5), now[0])
    describe("未确认断电，请求喷水", d.outcome, d.code)
    now[0] = 103.
    store.publish(observation(now[0], lights=1, breaker=1, power=0))
    d = policy.evaluate("rack5-sprinkler", 1, store.current(5), now[0])
    describe("确认断电与低功率后，重新审核喷水", d.outcome, d.code)
    now[0] = 106.
    d = policy.evaluate("rack5-sprinkler", 1, store.current(5), now[0])
    describe("同一证据过期后，不再批准", d.outcome, d.code)
    print(json.dumps({"transport": "FAKE_ONLY", "sent": transport.sent}, ensure_ascii=False))
    assert transport.sent == ["rack5-alarm", "rack5-evac_light"]
    return events


if __name__ == "__main__":
    main()
