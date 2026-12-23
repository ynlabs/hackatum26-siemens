"""Hold a simulated Controller reply, poll both health endpoints, then release it."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

if __package__:
    from .delivery_lab import Lab
else:
    from delivery_lab import Lab


def exercise(**options):
    with Lab().open(**options) as lab:
        accepted, release = Event(), Event()
        original = lab.plant.request
        rows = []

        def hold_reply(method, url, **kwargs):
            result = original(method, url, **kwargs)
            if method == "POST":
                accepted.set()
                if not release.wait(5):
                    raise TimeoutError("Lab failed to release reply")
            return result

        def checkpoint(phase):
            health = lab.client.get("/proxy/health", headers=lab.operator)
            state = lab.client.get("/proxy/response", headers=lab.operator).get_json()
            feed = lab.client.get("/aegis/decisions", headers=lab.operator).get_json()
            rows.append(dict(phase=phase, second=int(lab.now - 1000),
                             live=lab.client.get("/proxy/live").status_code,
                             health=health.status_code, fresh=state["observation_available"],
                             status=health.get_json()["response_status"],
                             overdue=feed.get("writer_overdue"), writes=len(lab.plant.writes)))

        checkpoint("before")
        with patch.object(lab.plant, "request", side_effect=hold_reply), ThreadPoolExecutor(1) as pool:
            writer = pool.submit(lab.runtime.command, lab.name, 1)
            try:
                if not accepted.wait(2):
                    raise RuntimeError("No POST arrived")
                lab.advance(4)
                checkpoint("waiting")
                lab.advance(1)
                if lab.propose().get("reason") != "PROXY_BUSY_RETRY_WITH_NEW_PROPOSAL":
                    raise RuntimeError("Second proposal was not refused as busy")
                checkpoint("still busy")
            finally:
                release.set()
            result = writer.result(timeout=2)
            if result.get("feedback") != "pending":
                raise RuntimeError("Expected acceptance without effect")
        checkpoint("reply back")
        lab.plant.actuators["details"][lab.name]["effective"] = 1
        lab.advance(1)
        checkpoint("effective")
        return rows


if __name__ == "__main__":
    print("seconds  phase        fresh   live  health  status            POSTs")
    trace = exercise()
    for row in trace:
        print("{second:>7}  {phase:<11}  {fresh!s:<5}   {live}    {health}   {status:<17} {writes}".format(**row))
    if [row["health"] for row in trace] != [200, 200, 503, 200, 200]:
        raise SystemExit("Unexpected readiness while the only writer was busy")
