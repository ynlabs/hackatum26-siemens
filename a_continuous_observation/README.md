# A: Continuous Observation and Data Cleaning

A collects sensor readings and device feedback. By default, it reads all sensors
and actuators every 0.5 seconds and records a separate local monotonic receive
time for each response.

Each rack provides 20 sensors across its upper and lower levels, plus feedback for
eight device types: door lock, alarm, evacuation light, gas suppression pump,
power breaker, sprinkler, HVAC, and exhaust fan. A complete data center snapshot
has 80 device feedback entries.

A preserves the original quality status, sample tick, and age. It keeps up to
30 valid history entries per channel, without duplicate ticks.

## Use A through the team proxy

Run `python proxy_app.py` from the repository root. The proxy is the only sampling
scheduler. It calls `collector.collect(..., fetch=...)` using the shared timeout,
token, and HTTP connection settings. HTTP redirects are disabled.
It then calls `ObservationService.ingest()` and `latest_frame()` to get cleaned data.

**Do not call A's `start()` or launch A as a separate service in this mode.**

The proxy checks the Controller's episode and clock frequency. When it confirms a
new run, it calls `reset(run_id)` and clears the histories of A, B, and C together.
A's `max_age_seconds` uses the proxy's evidence lifetime setting.

Receive times still come from the original HTTP responses. Despite its name,
`quality.age_seconds` keeps the upstream age in simulation ticks. B converts it
internally. For C, the proxy converts a separate copy to seconds. This prevents
dividing by the tick frequency twice.

If the actuator request fails, A returns empty feedback and a `None` receive time.
The proxy blocks execution. It does not reuse an older complete observation as
the current result. An unexplained tick rollback still needs a run-boundary check.

## Use A as a standalone service with B

This example starts A's background service in the process that owns B.
Use it only outside the running team proxy.

Define `controller_url`, `controller_token`, and `controller_tick_hz` for your
Controller before running the example. Set B's simulation frequency to the actual
Controller frequency. The collection interval and simulation tick frequency are
separate settings.

```python
from a_continuous_observation.observation_service import ObservationService
from b_risk import BAssessment

assessment = BAssessment(simulation_tick_hz=controller_tick_hz)

def publish(run_id, **frame):
    assessment.begin_run(run_id)
    assessment.observe_many(**frame)

service = ObservationService(controller_url, controller_token, publish_frame=publish)
service.start()
# Call service.stop() when the process shuts down.
```

Each callback gives B snapshots for all 10 racks from the same collection cycle.
If reading actuators fails, it passes empty feedback and a `None` receive time.
A changes the run ID when the Controller version moves backwards. If your test
resets the Controller but its version keeps increasing, stop and restart A to keep
the two runs' histories separate.

## Preview, record, and test

Run from the repository root:

```sh
python3 -B -m a_continuous_observation.observation_service --preview-rack 5
python3 -B -m a_continuous_observation.record_observations for_b.jsonl
python3 -B -m unittest discover -s tests -v
```

Live collection and recording use `127.0.0.1:6060` by default. Set `CONTROLLER_URL`
to use another address. Enter the Controller token when prompted, or provide it
through the scripts' `AGENT_TOKEN` environment variable.
