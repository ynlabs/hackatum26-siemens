# AEGIS development archive

These files document earlier policies and experiment settings. For current
setup and results, see the [operator guide](../OPERATIONS.md) and
[paired comparison](../ORIGINAL_VS_CURRENT_ZH.md).

## What changed between experiments

Read [the 40-pair comparison](../ORIGINAL_VS_CURRENT_ZH.md) for the full change
from the competition build. The phase reports below use different baselines.

| Report | Comparison |
|---|---|
| [Incident recovery](experiments/INCIDENT_RECOVERY_ZH.md) | [Earlier policy](experiments/INCIDENT_BASELINE_24.json) and [incident-aware policy](experiments/INCIDENT_24.json) |
| [Asset protection](experiments/ASSET_PROTECTION_ZH.md) | [Per-rack losses](experiments/ASSET_DIAGNOSTICS.json) and [policy trials](experiments/ASSET_POLICY_TRIALS.json) |
| [Forecasts](experiments/ASSET_PREDICTIONS_ZH.md) | Incident-aware policy and [forecast version](experiments/PREDICTION_24.json) |
| [Active control](experiments/ACTIVE_CONTROL_ZH.md) | Forecast version and current proxy. The extra cases tied the forecast version and regressed against the competition build. |

## Competition integration

- [Component handoff](integration/C_UNIFIED_HANDOFF.md), [B/C alignment](integration/C_B_PROXY_ALIGNMENT.md), [observation and assessment](integration/ASSESSMENT_UPDATE_ZH.md), [command audit](../TRACEABLE_LOGS_ZH.md).
- [Early fire proposal review](integration/B_FIRE_PROPOSAL_REVIEW_ZH.md), [isolation feedback](integration/ISOLATION_RESPONSE_ZH.md), [response policy](integration/BC_RESPONSE_OPTIMIZATION_ZH.md) and [fire diagnostics](integration/REMAINING_FIRE_ROOT_CAUSES_ZH.md).

## Earlier measurements and the sprinkler check

The recorded proposal and automatic-only studies below predate incident recovery. Running these scripts today uses the current policy and may yield different scores.

- **112 recorded proposals, 36 simulator runs.** Compare no action, direct replay,
  review with replacements, and review plus automatic response. The nine scenarios
  use seed 43 and 120 ticks. Every arm averaged 66.528 on safety. Mean asset scores
  were 92.124 for direct replay and 92.023 with the full proxy. This fixed trace
  cannot capture how a live Agent would adapt. [Per-scenario results](../results/PROPOSAL_REPLAY.json)
  include both gains and losses. With the adjacent simulator installed, run
  `python -B scripts/replay_proposals.py --scenario early_fire` or omit the scenario for all nine.

- **One rule, 245 cases.** `python -B scripts/check_evidence.py` varies two load
  readings and breaker feedback in a fixed simulated early fire. All four positive
  cases sent the original start command. The other 241 sent no such command.
  The check inspects downstream writes, including replacement warnings.
- **27 paired scenarios, 54 runs.** [Recorded results](../results/OFFLINE_PAIRS.json) from `python -B scripts/compare_offline.py --workers 3`
  cover nine scenarios, seeds 1–3 and 400 ticks.
  With automatic response, mean asset score was 78.186 versus 51.640 for no action.
  Scores improved in 21 pairs, tied in four and fell in two (`cooling_failure`,
  seeds 2 and 3). Safety scores were identical in every pair. Both arms had
  fatalities in nine runs. Neither arm included an Agent, HTTP or real-time scheduling.
  These scores describe the earlier automatic response policy.
