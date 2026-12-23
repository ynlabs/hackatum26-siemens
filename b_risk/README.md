# B: Risk Assessment

B checks risks to people and equipment, tracks evidence, and reviews proposed
commands. The team proxy sends B's results to C for a separate safety review.

## Files

| File | Purpose |
|---|---|
| `b_assessment.py` | Main interface: maintains rack risk snapshots and reviews commands |
| `occupancy_risk.py` | Human risk, evacuation evidence, and effects on nearby racks |
| `sensor_evidence.py` | Sensor quality, history, and handling of missing data |
| `interlock.py` | Temperature and smoke trends, plus device feedback |
| `risk_estimator.py` | Basic observation checks, occupancy evidence, and time conversion |
| `agent_trust.py` | Command checks for proposal delay, missing evidence, and repeated switching |
| `proposal_policy.py` | B's preliminary command rules; originally `safety_policy.py`. This is not C's final decision |
| `replay_b.py` | Reads JSONL offline and prints B's decisions without sending device commands |

## Basic usage

```python
from b_risk import BAssessment

b = BAssessment(simulation_tick_hz=1.0)
b.begin_run(run_id)
risk_by_rack = b.observe_many(
    range(1, 11), sensor_snapshot, actuator_snapshot,
    sensor_received_at=sensor_received_at,
    actuator_received_at=actuator_received_at,
)
card = b.review_command("rack5-alarm", 1)
```

A provides the observation variables. Both receive times must use the same
monotonic clock in the proxy process. Keep the full `readings`, `quality`,
`version`, and `details` fields.

Use `observe(rack_id, ...)` for a single rack. Checks involving nearby racks also
need observations from those racks.
Call `begin_run()` after confirming a new run. It clears B's history only when the
`run_id` changes.

## Tests and offline replay

Run from the repository root:

```bash
python -B -m unittest discover -s tests -v
python -B -m b_risk.replay_b tests/data/rack5-recorded.jsonl --tick-hz 1 --proposal rack5-alarm=1
```

`--tick-hz` must match the Controller frequency used during recording. The example
uses 1 Hz. Replay only prints decisions. `--proposal` supplies an offline test
command; it does not control the data center.

The recording comes from a teammate's branch. See the
[data README](../tests/data/README.md) for its source and limits.

## How B connects to C

- `observe/current` returns rack risk information, including `rack_id`,
  `occupancy`, `proposal_review`, `hazard_active`, `hazard_projected`, and
  `reason_codes`. When sending this to C, include the same underlying observations
  and original receive times that B used.
- `review_command` returns a review for one proposal, including `block`,
  `trust_level`, `tags`, and `observation`. **Do not pass this result directly as
  C's rack risk input.** C does not consume these command-level rejection fields.
  `proxy_app.py` enforces B's rejection and reviews each replacement from C separately.
- B uses `simulation_tick_hz` to convert upstream `quality.age_seconds` from ticks
  to seconds. C treats this field as seconds already. The proxy gives B the
  original data and C a separate converted copy. `PROXY_MAX_AGE_SECONDS` sets the
  same evidence lifetime for both. Standalone callers must handle these differences.
- `proposal_policy.py` keeps the rules B depends on. It does not replace
  `c_safety_decision/kernel.py`. B supports unlocking doors, stopping gas release,
  cutting power, and starting or stopping sprinklers when evidence allows it.
  C still checks the underlying observations independently. B's approval does not
  mean a command has been executed.

## Fire response rules

- Fresh temperature readings of at least 45°C and smoke readings of at least 2
  trigger `early_fire_evidence`.
- The fire evacuation window requires both the requested and reported door state
  to be unlocked. Alarm and evacuation light requests must both be 1, with
  effective values of at least 0.7. Missing evidence or a person returning
  interrupts the window.
- Starting sprinklers requires fresh temperature and smoke readings from the
  same rack, a breaker request of 1, a fault-free breaker effective value of at
  least 0.95, and fresh upper and lower load readings of at most 0.25 kW each.
  The sprinkler-stop rule uses a 0.45 kW hold threshold to avoid repeated
  cancellations during startup delays.
- After gas release, B must confirm that the pump is off, both agent concentration
  readings are zero, and both oxygen readings are at least 19.5% before restarting
  the human-risk decay window. Even `p_occ=0` is not independent proof that the area
  is empty, so starting gas release remains blocked.

These thresholds are for the challenge simulator. Scores from a teammate's
in-process tests are not test results for the integrated HTTP proxy.

## Repeated switching

B keeps the switching history and the `ACTUATOR_OSCILLATION` tag. If the local
policy already allows `sprinkler=0` or `gas_pump=0`, repeated switching alone does
not block that stop command.

Starting again is still subject to the repeated-switching check. Other reasons
can still block a stop command: policy rejection, missing or expired evidence,
an expired proposal, or inconsistent timing. The review's `oscillation_veto`
field shows whether repeated switching actually caused a rejection.

## Integration notes

Source: [Assessment commit 0c9ce02](https://github.com/ynlabs/hackatum26-siemens/commit/0c9ce0295500fe0ba2e688ced6f64f267eec49e3).
This updates the earlier `f3c2468` import: `b_assessment.py`, `interlock.py`,
`occupancy_risk.py`, and `safety_policy.py` (named `proposal_policy.py` here).
Imports were changed to work inside this package.

Integration also connected `agent_trust.py` to the unlock and gas-stop rules,
which the upstream reviewer did not call. Sensor evidence, freshness checks, and
repeated-switching checks remain in place.

The main `proxy_app.py` uses A's collection and cleaned frames, then routes actions
through B, C, and one shared execution and audit path. See the
[main README](../README.md) for startup and live validation.

Automatic response runs through `ProxyRuntime.respond_once()`. Do not also start
the teammate branch's `run_b_proxy.py`, old proxy, C copy, or standalone rescue
threads; they would create a separate path for device writes.

The merge with `jiaqi_Cpart@3937493` kept the sprinkler-stop and gas-stop switching
fixes above. See the [C/B alignment notes](../docs/archive/integration/C_B_PROXY_ALIGNMENT.md) for C's
independent rules.
