"""Offline drill. Crash only the spawned test child, just after the fake accepts a POST."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

if __package__:
    from .delivery_lab import Lab
    from .supervise_proxy import supervise
else:
    from delivery_lab import Lab
    from supervise_proxy import supervise

from recovery_store import RecoveryStore


def crash_worker(sender, folder):
    root = Path(folder)
    log = root / "fake-controller.jsonl"
    first = not log.exists()
    lab = Lab()
    device = lab.plant.actuators["details"][lab.name]
    if not first:
        # 模拟独立存活的 Controller。恢复目标，设备反馈仍未到位。
        accepted = json.loads(log.read_text().splitlines()[0])
        device["commanded"] = accepted["value"]
    request = lab.plant.request

    def track(method, url, **kwargs):
        response = request(method, url, **kwargs)
        if method == "POST":
            with log.open("a") as out:
                out.write(json.dumps({**response.json(), "accepted_at": monotonic()}) + "\n")
            if first:
                os._exit(73)  # Test child only. No finally, shutdown hook, or delivery reply.
        return response

    lab.plant.request = track
    with RecoveryStore(root / "state.sqlite3", "http://offline.invalid") as store, lab.open(store=store):
        sender.send("sample_only")
        if first:
            lab.propose()
            raise RuntimeError("The test did not reach the crash point.")
        state = lab.runtime.response_snapshot()
        elapsed = monotonic() - accepted["accepted_at"]
        result = lab.propose()
        device["effective"] = 1.
        lab.advance(1)
        report = dict(accept_to_readback_ms=round(elapsed * 1000, 1),
                      recovered=state["recovered_pending"], feedback=state["deliveries"][0]["state"],
                      repeat=result["status"], posts=len(log.read_text().splitlines()),
                      remaining=len(store.load(lab.now)[1]))
        (root / "result.json").write_text(json.dumps(report))


def exercise():
    with TemporaryDirectory() as folder:
        code = supervise(crash_worker, (folder,), timeout=15., delay=.05, max_restarts=1)
        if code:
            raise RuntimeError("The offline child failed to recover.")
        report = json.loads((Path(folder) / "result.json").read_text())
        expected = dict(recovered=1, feedback="pending", repeat="already_commanded", posts=1, remaining=0)
        if any(report.get(k) != v for k, v in expected.items()) or report["accept_to_readback_ms"] < 0:
            raise RuntimeError(f"Unexpected restart result: {report}")
        return report


if __name__ == "__main__":
    print("Offline crash drill. The first child is expected to exit with code 73.", flush=True)
    print(json.dumps(exercise(), indent=2))
