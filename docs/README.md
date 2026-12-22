# AEGIS experiments and recorded results

[Project overview](../README.md) · [Operator guide](OPERATIONS.md) · [逐场对照](ORIGINAL_VS_CURRENT_ZH.md)

Run commands from the repository root with the Python environment activated.
The offline drills use the project's Controller test double. The full scenario
benchmark requires the two official Siemens packages.

## Local checks

| Command | What to check |
|---|---|
| `python -B scripts/lock_lab.py` | A slow GET allows a health check, and a slow POST allows sampling. The comparison needs Git history including `f412362`. |
| `python -B scripts/readiness_lab.py` | An overdue writer degrades readiness while the process still responds. |
| `python -B scripts/recovery_lab.py` | A known pre-dispatch rejection and a lost acknowledgement require different handling. |
| `python -B scripts/restart_lab.py` | A deliberate child exit exercises SQLite recovery and feedback reconciliation. |
| `python -B scripts/telemetry_lab.py` | The local outbox survives an outage and deduplicates replayed summaries. |
| `python -B scripts/cloud_lab.py` | The [AWS consumer](../cloud/README.md) runs with a fake database client. No AWS resources are provisioned. |
| `python -B -m scripts.verify_safety` | Compare device decisions with explicitly defined expectations and detect four deliberately faulty policies. |

The [recorded verification](SAFETY_VERIFICATION.json) covers 180,000 decisions
across 11,250 states, 184 warning-release cases, 1,152 ventilation cases,
4,096 sequences and 245 proxy cases. These checks cover selected inputs.
The [dynamic suite](DYNAMIC_TEST_GUIDE_ZH.md) separately exercises a running
Controller and Agent.

## Reproduce the current simulation groups

The benchmark reads the simulator from
`../HackaTUM11-Datacenter-VM-Package/datacenter/code` and the proposal table from
`../HackaTUM11-Agent-VM-Package/agent_hermes/brain_ollama.py`.
Pass `--packages` with the common parent directory if they are elsewhere.
Use an environment with the simulator dependencies installed. Keep the
official packages and all runtime credentials outside Git.

```bash
mkdir -p logs/reproduction
python -B scripts/benchmark_incidents.py --workers 4 --asset-diagnostics > logs/reproduction/standard.json
python -B scripts/benchmark_incidents.py --workers 4 --asset-diagnostics --extra-fire-seeds > logs/reproduction/fire-4-5.json
python -B scripts/benchmark_incidents.py --workers 4 --asset-diagnostics --holdout-fire-seeds > logs/reproduction/fire-6-7.json
```

The runner advances after each action batch, without live HTTP or model
inference. It writes JSON to stdout and progress to stderr. Compare rows by
`scenario` and `seed`. The diagnostics split hardware losses into first-step
heat, later heat and the additional water penalty on each observed trajectory.
The optional `--try-low-smoke` switch runs an experimental policy. Leave it
off when reproducing the recorded groups.

| Group | Updated proxy | Competition baseline in [COMPETITION_REPLAY_40.json](COMPETITION_REPLAY_40.json) |
|---|---|---|
| 8 scenarios × seeds 1–3 | [ACTIVE_CONTROL_24.json](ACTIVE_CONTROL_24.json) | `groups.standard.competition` |
| 4 fire scenarios × seeds 4–5 | [ACTIVE_CONTROL_FIRE_8.json](ACTIVE_CONTROL_FIRE_8.json) | `groups.fire_4_5.competition` |
| 4 fire scenarios × seeds 6–7 | [ACTIVE_CONTROL_FIRE_6_7.json](ACTIVE_CONTROL_FIRE_6_7.json) | `groups.fire_6_7.competition` |

The competition replay used a driver adapted to the old proxy interface.
The commands above run the checked-out implementation. Each archived group
includes the SHA-256 digest of its paired current result file.

## What changed between experiments

Read [the 40-pair comparison](ORIGINAL_VS_CURRENT_ZH.md) for the full change
from the competition build. The phase reports below use different baselines.

| Report | Comparison |
|---|---|
| [Incident recovery](INCIDENT_RECOVERY_ZH.md) | [Earlier policy](INCIDENT_BASELINE_24.json) and [incident-aware policy](INCIDENT_24.json) |
| [Asset protection](ASSET_PROTECTION_ZH.md) | [Per-rack losses](ASSET_DIAGNOSTICS.json) and [policy trials](ASSET_POLICY_TRIALS.json) |
| [Forecasts](ASSET_PREDICTIONS_ZH.md) | Incident-aware policy and [forecast version](PREDICTION_24.json) |
| [Active control](ACTIVE_CONTROL_ZH.md) | Forecast version and current proxy. The extra cases tied the forecast version and regressed against the competition build. |

## Other references

- [Component handoff](C_UNIFIED_HANDOFF.md), [observation and assessment](ASSESSMENT_UPDATE_ZH.md), [command audit](TRACEABLE_LOGS_ZH.md).
- [Early fire proposal review](B_FIRE_PROPOSAL_REVIEW_ZH.md), [isolation feedback](ISOLATION_RESPONSE_ZH.md), [response policy](BC_RESPONSE_OPTIMIZATION_ZH.md) and [fire diagnostics](REMAINING_FIRE_ROOT_CAUSES_ZH.md).

## Earlier measurements and the sprinkler check

The recorded proposal and automatic-only studies below predate incident recovery. Running these scripts today uses the current policy and may yield different scores.

- **112 recorded proposals, 36 simulator runs.** Compare no action, direct replay,
  review with replacements, and review plus automatic response. The nine scenarios
  use seed 43 and 120 ticks. Every arm averaged 66.528 on safety. Mean asset scores
  were 92.124 for direct replay and 92.023 with the full proxy. This fixed trace
  cannot capture how a live Agent would adapt. [Per-scenario results](PROPOSAL_REPLAY.json)
  include both gains and losses. With the adjacent simulator installed, run
  `python -B scripts/replay_proposals.py --scenario early_fire` or omit the scenario for all nine.

- **One rule, 245 cases.** `python -B scripts/check_evidence.py` varies two load
  readings and breaker feedback in a fixed simulated early fire. All four positive
  cases sent the original start command. The other 241 sent no such command.
  The check inspects downstream writes, including replacement warnings.
- **27 paired scenarios, 54 runs.** `python -B scripts/compare_offline.py --workers 3`
  uses the adjacent official simulator, nine scenarios, seeds 1–3 and 400 ticks.
  With automatic response, mean asset score was 78.186 versus 51.640 for no action.
  Scores improved in 21 pairs, tied in four and fell in two (`cooling_failure`,
  seeds 2 and 3). Safety scores were identical in every pair. Both arms had
  fatalities in nine runs. Neither arm included an Agent, HTTP or real-time scheduling.
  These scores describe the earlier automatic response policy.
