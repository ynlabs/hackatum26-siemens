"""Reproduce the alarm example offline. No sockets, .env, model or live writes."""
import argparse
from contextlib import contextmanager, ExitStack
from pathlib import Path
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from proxy_app import ProxyRuntime, Settings, create_app
from test_proxy_app import FakeController


class Lab:
    name = "rack5-alarm"
    auth = {"Authorization": "Bearer lab-agent"}
    operator = {"Authorization": "Bearer lab-operator"}

    def __init__(self):
        self.now = 1000.
        self.plant = FakeController()
        self.events = []

    @contextmanager
    def open(self, *, store=None, **options):
        with ExitStack() as stack:
            for module in ("proxy_app", "b_risk.b_assessment", "b_risk.interlock",
                           "b_risk.risk_estimator", "b_risk.occupancy_risk",
                           "a_continuous_observation.observation_service"):
                stack.enter_context(patch(f"{module}.monotonic", new=lambda: self.now))
            settings = Settings(controller_url="http://offline.invalid", token="lab-controller",
                                agent_token="lab-agent", operator_token="lab-operator", **options)
            self.runtime = ProxyRuntime(settings, transport=self.plant, audit=self.events.append, store=store)
            self.runtime.c.clock = lambda: self.now
            self.client = create_app(self.runtime).test_client()
            self.advance(0)
            yield self

    def advance(self, seconds):
        self.now += seconds
        self.plant.sensors["version"] += seconds
        for row in self.plant.sensors["quality"].values():
            row["sample_tick"] += seconds
        if not self.runtime.sample_once():
            raise RuntimeError("The offline sample failed.")

    def propose(self):
        return self.client.post(f"/actuator/{self.name}/command", json={"value": 1},
                                headers=self.auth).get_json()

    def report(self, event, result=None):
        state = self.runtime.response_snapshot()
        watches = state.get("deliveries")
        if watches is None:
            current = "no tracker"
        elif not watches:
            current = "none"
        else:
            current = watches[0]["state"] + (" (overdue)" if watches[0]["overdue"] else "")
        result = result or {}
        print(f'{int(self.now-1000):>3}  {event:<17} {result.get("status", "-"):<19} '
              f'{result.get("feedback", "-"):<9} {current:<30} '
              f'{str(state["requires_attention"]):<9} {len(self.plant.writes):>3}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=["slow", "lost", "missing"], default="slow")
    args = parser.parse_args()
    with Lab().open() as lab:
        print("  s  event             reply               feedback  outstanding                    attention POST")
        lab.plant.timeout_write = args.case == "lost"
        lab.report("first proposal", lab.propose())
        lab.report("repeat", lab.propose())
        device = lab.plant.actuators["details"][lab.name]
        if args.case == "missing":
            device.pop("effective")
        lab.advance(1)
        lab.report("new sample")
        lab.advance(10)
        lab.report("still waiting")
        device["effective"] = 1.
        lab.advance(1)
        lab.report("effect observed", lab.propose())
        if len(lab.plant.writes) != 1 or lab.runtime.response_snapshot()["requires_attention"]:
            raise SystemExit("Unexpected delivery result. Inspect the trace.")


if __name__ == "__main__":
    main()
