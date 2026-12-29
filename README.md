# AEGIS · Safety proxy for a simulated data center

AEGIS is a Python/Flask proxy between an AI agent and the Siemens hackaTUM
2026 data center simulator. It monitors 200 sensors and 80 actuators across
10 racks, checks proposed commands against recent observations and uses
device feedback to track whether each command takes effect.

**What if the controller accepts an alarm command but the reply never arrives?**
AEGIS records the intended change before sending it. After a restart, it checks
the controller's target and the alarm's actual state before allowing another
write to that alarm.

[Offline demo](#try-a-failure-offline) · [Architecture](#how-a-command-reaches-a-device) ·
[Results](#results-and-limitations) · [Operations](docs/OPERATIONS.md)

## Try a failure offline

Use Python 3.12 on macOS or Linux. Run these commands from the repository root.
After installation, the demo runs with an in-memory controller. You can try it
without the Siemens packages, a model or credentials.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -B scripts/restart_lab.py
```

The controller accepts the command to turn on the alarm at rack 5. The test
deliberately stops the proxy before it receives the reply. **Exit code 73 is
expected.** The supervisor restarts the proxy and the same proposal arrives again.

| Field in the final output | Expected | Meaning |
|---|---|---|
| `recovered` | `1` | The new process found one outstanding command. |
| `feedback` | `pending` | The controller had set the target, but the alarm had yet to respond. |
| `repeat` | `already_commanded` | The target was already set when the proposal arrived again. |
| `posts` | `1` | Only one write reached the simulated Controller in this drill. |
| `remaining` | `0` | Later feedback confirmed the effect. |

For a slow write, run `python -B scripts/readiness_lab.py`. Watch the process
stay live while readiness falls to 503 and then recovers. For rate limiting
and a lost reply, run `python -B scripts/recovery_lab.py`.

## How a command reaches a device

```mermaid
flowchart TD
    Controller["Simulated controller"] -->|Readings and feedback| A["A · Observe"]
    A --> B["B · Assess risks"]
    Agent["AI agent"] -->|Proposal| B
    Auto["Automatic response"] -->|Emergency action| B
    B --> C["C · Decide"]
    C -->|Block| Log["Local audit log"]
    C -->|Replace| Reassess["B · Assess each alternative"]
    Reassess --> Execute["Save intent and recheck"]
    C -->|Allow| Execute
    Execute -->|One writer| Controller
    Execute --> Log
```

- **[Observe](a_continuous_observation/observation_service.py)** cleans readings and preserves the age of repeated samples.
- **[Assess](b_risk/b_assessment.py)** evaluates risk to people and equipment. [Incident handling](b_risk/incident.py) tracks emergency and recovery phases.
- **[Decide](c_safety_decision/kernel.py)** can allow, block or propose an alternative. The original request stays blocked even if a replacement succeeds.
- **[Execute](proxy_app.py)** enforces B's veto, saves the [write intent](recovery_store.py) and rechecks the simulation episode, evidence deadline and C's decision before sending. It tracks [device feedback](delivery_watch.py) separately from the controller's acknowledgement.

## Results and limitations

### Simulator replay

The [40 paired runs](docs/README.md#evaluation) compare the competition code
(`f412362`) with a later revision (`ee9f783`). Both used the same local Siemens
simulator, a stepped clock, fixed proposals and 400 ticks per episode. The
standard set covers eight scenarios with seeds 1–3. The extra set covers four
fire scenarios with seeds 4–7. These runs used no live model.

| Metric | Competition replay | Updated proxy |
|---|---:|---:|
| Mean asset score, standard 24 | 75.98 | 80.44 |
| Mean safety score, standard 24 | 62.35 | 62.41 |
| Mean combined score, standard 24 | 65.08 | 66.02 |
| Device writes, standard 24 | 826 | 1,650 |
| Mean asset score, extra 16 fire cases | 63.82 | 60.10 |

On the standard set, average hardware loss fell by 18.6% and device writes
nearly doubled. The asset score fell on the extra fire cases.
See the [scenario breakdown · 中文](docs/ORIGINAL_VS_CURRENT_ZH.md).

### Concurrent HTTP requests

When the writer is busy, an agent proposal can [wait up to 100 ms by default](docs/OPERATIONS.md#contention-before-review)
before review. In the [local load test](docs/DYNAMIC_TEST_GUIDE_ZH.md#p0-3-并发优化),
each version handled 18,240 requests, including 6,750 control proposals.
**Busy rejections fell from 70.73% to 10.36%** of control proposals.

Waiting can increase latency. With eight clients sending only control requests,
p95 response time rose from 34.2 to 95.9 ms. Of 1,080 proposals in that test,
1,020 found the target already set after the change. Only 30 reached the
controller as writes. Run `python -B scripts/compare_http.py` to compare the
[baseline](docs/results/HTTP_LOAD.json) and [updated results](docs/results/HTTP_LOAD_P03.json).

## Verify the checkout

```bash
python -B -m unittest discover -s tests
python -B -m scripts.verify_safety
```

The [policy checks](docs/results/SAFETY_VERIFICATION.json) exercise 180,000
decisions across 11,250 simulated states. Their coverage is limited to the
tested inputs. Some integration tests skip without the adjacent Siemens package.
See [reproduction commands](docs/README.md#reproduce-the-current-simulation-groups)
and [local checks](docs/README.md#local-checks).

## Recovery and operator checks

To run [live scenarios with Hermes](docs/DYNAMIC_TEST_GUIDE_ZH.md), install
the Siemens packages locally and follow [role setup and verification](docs/OPERATIONS.md#start-the-proxy).
The agent submits proposals and reads simulator data through the proxy.
Operators can follow decisions in the [live monitor](docs/OPERATIONS.md#live-decision-monitor).
Only the proxy needs the controller credential for this command path.

This research prototype uses a local SQLite database and an optional
single-host supervisor. A missing reply can leave a device blocked pending
operator review. The design has no host failover or guarantee of exactly-once
execution. All device rules are specific to the simulator.

See [operator checks](docs/OPERATIONS.md#recovery-and-operator-checks) and
[component origins](docs/OPERATIONS.md#integration-sources).
