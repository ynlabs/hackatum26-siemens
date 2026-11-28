"""Exercise the real unified A/B/C interfaces with a fake Controller only."""
from time import monotonic
import json

import requests

from b_assessment import BAssessment
from proxy_app import create_app
from .demo import observation
from .reviewer import UnifiedReviewer


def main():
    now = monotonic()
    evidence = observation(now)
    risk = BAssessment().observe(5, evidence.sensors, evidence.actuators,
                                 sensor_received_at=now, actuator_received_at=now)
    events, writes = [], []
    reviewer = UnifiedReviewer(audit=events.append)
    reviewer.publish(risk, evidence, assessed_at=monotonic(), source_version=evidence.sensors["version"],
                     controller_url="http://controller.invalid:6060")

    def fake_send(method, url, **kwargs):
        writes.append({"method": method, "url": url, "body": kwargs["json"]})
        r = requests.Response()
        r.status_code = 200
        r.headers["Content-Type"] = "application/json"
        r._content = b'{"status":"applied"}'
        return r

    app = create_app(controller_url="http://controller.invalid:6060", token="offline-demo-token",
                     reviewer=reviewer.review_command, request_func=fake_send)
    with app.test_client() as client:
        r = client.post("/actuator/rack5-gas_pump/command", json={"value": 1},
                        headers={"Authorization": "Bearer offline-demo-token"})
    assert r.json["status"] == "replaced"
    assert [w["url"].rsplit("/", 2)[-2] for w in writes] == ["rack5-alarm", "rack5-evac_light"]
    assert events[-1]["original_blocked"] is True
    print(json.dumps({"B": {k: risk[k] for k in ("occupancy", "hazard_active", "hazard_projected")},
                      "C": {k: events[-1][k] for k in ("decision", "reason_code", "original_blocked", "actions")},
                      "unified_proxy": r.json["status"], "transport": "FAKE_ONLY", "writes": writes},
                     ensure_ascii=False, indent=2))
    return r.json


if __name__ == "__main__":
    main()
