# AEGIS · Safety proxy for a simulated data center

AEGIS reviews commands from an AI agent before they reach the Siemens
hackaTUM 2026 data center simulator. It can also propose emergency actions
when the agent is slow. Both paths use the same review, execution and
feedback checks.

[Architecture](#how-a-command-reaches-a-device) · [Operations](docs/OPERATIONS.md) ·
[Evaluation](docs/README.md#evaluation) · [AWS audit prototype](cloud/README.md)

## Try a failure offline

Use Python 3.12 on macOS or Linux. Run these commands from the repository root.
With the dependencies installed, these demos run locally without a Siemens VM,
an AI model, a token or a cloud account.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -B scripts/restart_lab.py
```

The simulated Controller accepts a command. The first proxy process then exits
with code **73** before receiving the reply. The supervisor starts a replacement
process that reads the saved intent and checks fresh device feedback.

| Field in the final output | Expected | Meaning |
|---|---|---|
| `recovered` | `1` | The new process found one outstanding command. |
| `repeat` | `already_commanded` | The target was already set when the proposal arrived again. |
| `posts` | `1` | Only one write reached the simulated Controller in this drill. |
| `remaining` | `0` | Later feedback confirmed the effect. |

For a slow write, run `python -B scripts/readiness_lab.py`. Watch the process
stay live while readiness falls to 503 and then recovers. For rate limiting
and a lost reply, run `python -B scripts/recovery_lab.py`.

## How a command reaches a device

```mermaid
flowchart TD
    Controller["Simulated Controller"] -->|Readings and feedback| A["A · Observe"]
    A --> B["B · Assess risks"]
    Agent["AI agent"] -->|Proposal| B
    B -->|Reviewed proposal or emergency action| C["C · Decide"]
    C -->|Block| Log["Decision and audit log"]
    C -->|Approve| Execute["Record intent and recheck"]
    Execute -->|One writer| Controller
    Execute --> Log
```

- **[Observe](a_continuous_observation/observation_service.py)** cleans readings and preserves the age of repeated samples.
- **[Assess](b_risk/b_assessment.py)** evaluates risk to people and equipment. [Incident handling](b_risk/incident.py) tracks emergency and recovery phases.
- **[Decide](c_safety_decision/kernel.py)** checks whether the proposed action is permitted. A rejected request can lead to a replacement that must pass review itself.
- **[Execute](proxy_app.py)** saves the [write intent](recovery_store.py), rechecks the episode and evidence deadline, and tracks [device feedback](delivery_watch.py). Missing replies require reconciliation before a repeated write.

## Results and limitations

Both versions ran against the same local Siemens simulator with a stepped
clock, table-driven proposals and 400 ticks per episode. The competition
baseline is a replay of commit `f412362`. The 24 standard pairs cover
eight scenarios with seeds 1–3. The extra 16 pairs cover four fire scenarios
with seeds 4–7.

| Metric | Competition replay | Updated proxy |
|---|---:|---:|
| Mean asset score, standard 24 | 75.98 | 80.44 |
| Mean safety score, standard 24 | 62.35 | 62.41 |
| Mean combined score, standard 24 | 65.08 | 66.02 |
| Device writes, standard 24 | 826 | 1,650 |
| Mean asset score, extra 16 fire cases | 63.82 | 60.10 |

Average hardware loss fell by 18.6% on the standard set. The extra fire
cases showed a regression, and exhaust fan switching contributed 677 writes
on the standard set. See the [40 paired runs · 中文实验对照](docs/ORIGINAL_VS_CURRENT_ZH.md)
before interpreting the averages.

The [HTTP load test](docs/DYNAMIC_TEST_GUIDE_ZH.md#http-并发压测) measures a separate
question. It records client latency, throughput, busy rejections and actual
Controller writes under concurrent requests. Compare the [baseline](docs/results/HTTP_LOAD.json)
and [updated results](docs/results/HTTP_LOAD_P03.json) with `python -B scripts/compare_http.py`.

## Verify the checkout

```bash
python -B -m unittest discover -s tests
python -B -m scripts.verify_safety
```

Some integration tests skip when the adjacent Siemens simulator package is
absent. See [reproduction commands](docs/README.md#reproduce-the-current-simulation-groups)
and [bounded verification](docs/README.md#local-checks).

## Recovery and operator checks

The local HTTP demo requires three distinct credentials and loopback listeners.
Follow [role setup and verification](docs/OPERATIONS.md#start-the-proxy) before
launching Hermes. The offline labs use disposable identities.

This research prototype uses a local SQLite database and an optional
single-host supervisor. A missing reply can leave a device blocked pending
operator review. The design has no host failover or guarantee of exactly-once
execution. All device rules are specific to the simulator.

See [operator checks](docs/OPERATIONS.md#recovery-and-operator-checks) and
[component origins](docs/OPERATIONS.md#integration-sources).
