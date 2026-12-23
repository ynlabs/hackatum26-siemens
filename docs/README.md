# AEGIS documentation

| Goal | Start here |
|---|---|
| Run the crash recovery demo | [Offline quick start](../README.md#try-a-failure-offline) |
| Understand the design | [Command path](../README.md#how-a-command-reaches-a-device) and [implementation](OPERATIONS.md#how-the-components-work-together) |
| Configure the simulator or diagnose a fault | [Operations](OPERATIONS.md) |
| Compare the original and updated proxy | [40 paired runs · 中文](ORIGINAL_VS_CURRENT_ZH.md) and [raw results](results/) |
| Run a live episode or trace one request | [动态测试](DYNAMIC_TEST_GUIDE_ZH.md) · [审计日志](TRACEABLE_LOGS_ZH.md) |
| Measure HTTP throughput, latency and command contention | [并发压测](DYNAMIC_TEST_GUIDE_ZH.md#p0-3-并发优化) · [Before](results/HTTP_LOAD.json) · [After](results/HTTP_LOAD_P03.json) |

## Evaluation

Each row compares a replay of the competition code (`f412362`) with the
updated proxy (`ee9f783`) using the same scenario and seed. Average hardware
loss fell 18.6% in the standard set. The additional fire scenarios showed
mixed results. Keep the two sets separate when reporting performance.

| Scenario group | Pairs | Mean asset score, old → new | Results |
|---|---:|---:|---|
| Eight scenarios, seeds 1–3 | 24 | 75.98 → 80.44 | [Standard](results/ACTIVE_CONTROL_24.json) |
| Four fire scenarios, seeds 4–5 | 8 | 65.27 → 56.81 | [Extra](results/ACTIVE_CONTROL_FIRE_8.json) |
| Four fire scenarios, seeds 6–7 | 8 | 62.36 → 63.40 | [Holdout](results/ACTIVE_CONTROL_FIRE_6_7.json) |

The [competition replay](results/COMPETITION_REPLAY_40.json) stores the baseline
rows under `groups.standard.competition`, `groups.fire_4_5.competition` and
`groups.fire_6_7.competition`. Each group records the SHA-256 digest of its
paired result file. The legacy driver adapted the old proxy interface.
The commands below run the checked-out version.

## Reproduce the current simulation groups

Run from the repository root with the simulator dependencies installed.
The default package locations are
`../HackaTUM11-Datacenter-VM-Package/datacenter/code` and
`../HackaTUM11-Agent-VM-Package/agent_hermes/brain_ollama.py`.
Use `--packages` to specify another common parent directory.

```bash
mkdir -p logs/reproduction
python -B scripts/benchmark_incidents.py --workers 4 --asset-diagnostics > logs/reproduction/standard.json
python -B scripts/benchmark_incidents.py --workers 4 --asset-diagnostics --extra-fire-seeds > logs/reproduction/fire-4-5.json
python -B scripts/benchmark_incidents.py --workers 4 --asset-diagnostics --holdout-fire-seeds > logs/reproduction/fire-6-7.json
```

The simulator advances after each action batch for 400 ticks. A fixed proposal
table replaces live model calls. Compare rows by `scenario` and `seed`.
Diagnostics separate initial heat, later heating and the extra water penalty.
The runner sends JSON to stdout and progress to stderr. Leave the experimental
`--try-low-smoke` switch off for these runs.

## Local checks

With the [project dependencies](../requirements.txt) installed, these checks
run without a live Controller, VM or cloud account.

| Command | What to check |
|---|---|
| `python -B scripts/lock_lab.py` | A slow GET allows a health check, and a slow POST allows sampling. The comparison needs Git history including `f412362`. |
| `python -B scripts/readiness_lab.py` | An overdue writer degrades readiness while the process still responds. |
| `python -B scripts/recovery_lab.py` | A known pre-dispatch rejection and a lost acknowledgement require different handling. |
| `python -B scripts/restart_lab.py` | A deliberate child exit exercises SQLite recovery and feedback reconciliation. |
| `python -B scripts/telemetry_lab.py` | The local outbox survives an outage and deduplicates replayed summaries. |
| `python -B scripts/cloud_lab.py` | The [AWS consumer](../cloud/README.md) runs with a fake database client. No AWS resources are provisioned. |
| `python -B -m scripts.verify_safety` | Compare device decisions with explicitly defined expectations and detect four deliberately faulty policies. |

The [recorded verification](results/SAFETY_VERIFICATION.json) covers 180,000 decisions
across 11,250 states, 184 warning-release cases, 1,152 ventilation cases,
4,096 sequences and 245 proxy cases. These checks cover selected inputs.

The two regression tests for [automatic response](../tests/test_offline_comparisons.py)
and [proposal replay](../tests/test_proposal_replay.py) read
[OFFLINE_PAIRS.json](results/OFFLINE_PAIRS.json) and
[PROPOSAL_REPLAY.json](results/PROPOSAL_REPLAY.json) respectively.
See the [development archive](archive/README.md) for phase comparisons,
earlier baselines and component handoffs.
