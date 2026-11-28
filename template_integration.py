"""Bridge A's observations and B's proposal audit into the official Siemens proxy."""

import json
import logging
from itertools import count
from time import monotonic, perf_counter_ns

from b_assessment import BAssessment
from occupancy_risk import RACK_IDS
from safety_policy import command_allowed


_assessment = BAssessment()
LOG = logging.getLogger("aegis.decisions")
# Local decision budget, independent of the Agent's inference or network latency.
DECISION_BUDGET_MS = 2.0
HOOK_BUDGET_MS = 5.0
_decision_ids = count(1)


def configure_startup(*, simulation_tick_hz):
    """Set the upstream simulator rate before starting either sampler or HTTP server."""
    global _assessment
    _assessment = BAssessment(simulation_tick_hz=simulation_tick_hz)


def begin_run(run_id):
    _assessment.begin_run(run_id)


def publish_observation(rack_id, sensor_snapshot, actuator_snapshot, *,
                        sensor_received_at, actuator_received_at):
    """A publishes one rack with its original quality, ticks and receipt times."""
    return _assessment.observe(rack_id, sensor_snapshot, actuator_snapshot,
                               sensor_received_at=sensor_received_at,
                               actuator_received_at=actuator_received_at)


def sample_plant(plant):
    """Read both official endpoints off the command path, publishing missing evidence on failure."""
    def read(path, key):
        try:
            response = plant.get(path)
            if isinstance(response, dict) and isinstance(response.get(key), dict):
                return response, monotonic()
        except Exception:
            # A failed GET must withdraw evidence; never log request credentials.
            pass
        LOG.debug("B sampler received no usable %s snapshot", path)
        return {}, None

    sensors, sensors_at = read("sensors/readings", "readings")
    actuators, actuators_at = read("actuators", "details")
    return _assessment.observe_many(RACK_IDS, sensors, actuators,
                                    sensor_received_at=monotonic() if sensors_at is None else sensors_at,
                                    actuator_received_at=actuators_at)


def example_command_decision(actuator: str, value, plant) -> tuple[bool, str]:
    """Official (actuator, value, plant) hook. Its decision uses only the shared local cache."""
    return evaluate_cached_command(actuator, value, started_ns=perf_counter_ns())


def _log_decision(event):
    LOG.info("%s", json.dumps(event, ensure_ascii=True, allow_nan=False, separators=(",", ":")),
             extra={"command_audit": True})


def evaluate_cached_command(actuator, value, *, started_ns):
    """Use the entry-point clock so the final permit covers readiness and audit admission."""
    decision_at = monotonic()
    binary = type(value) in (int, float) and value in (0, 1)
    normalized = int(value) if binary else value
    try:
        audit = _assessment.review_command(actuator, normalized, decision_at=decision_at)
        policy = command_allowed(actuator, normalized, audit["observation"])
        allowed = policy.allowed and not audit["block"]
        reason = policy.reason
        if audit["block"]:
            reason = f'{audit["trust_level"]}: {", ".join(audit["tags"])}. {reason}'
        event = {"trust_level": audit["trust_level"], "tags": audit["tags"],
                "supporting_values": audit["supporting_values"], "occupancy": audit["observation"].get("occupancy_risk"),
                "projection": audit["observation"].get("projection"), "rule": policy.rule,
                "run_id": audit["run_id"], "rack_id": audit["rack_id"]}
        if LOG.isEnabledFor(logging.INFO):
            channels = audit["observation"].get("sensor_evidence", {}).get("channels", {})
            event["degraded_channels"] = {name: row for name, row in channels.items() if row["state"] != "fresh"}
    except Exception as error:
        # The template routes still receive a structured block when B/C cannot evaluate.
        allowed = False
        reason = "B_CACHE_BUSY" if isinstance(error, TimeoutError) else "B_EVALUATION_FAILED"
        event = {"trust_level": "TRUST_UNTRUSTED", "tags": [reason], "rule": reason}
    evaluation_ms = (perf_counter_ns() - started_ns) / 1_000_000
    if evaluation_ms >= DECISION_BUDGET_MS:
        allowed = False
        reason = "B_DECISION_DEADLINE_EXCEEDED"
        event["trust_level"] = "TRUST_UNTRUSTED"
        event["tags"].append(reason)
        event["rule"] = reason
    logging_enabled = LOG.isEnabledFor(logging.INFO)
    if logging_enabled:
        event.update(event="proposal_decision", decision_id=next(_decision_ids),
                    phase="policy" if allowed else "final", actuator=actuator if isinstance(actuator, str) else None,
                    value=int(value) if binary else None, allowed=allowed,
                    evaluation_ms=round(evaluation_ms, 3), budget_ms=DECISION_BUDGET_MS)
        try:
            _log_decision(event)
        except Exception:
            return False, "B_AUDIT_UNAVAILABLE"
    if allowed:
        hook_ms = (perf_counter_ns() - started_ns) / 1_000_000
        if hook_ms >= HOOK_BUDGET_MS:
            reason = "B_HOOK_DEADLINE_EXCEEDED"
            if logging_enabled:
                # The terminal block supersedes the policy candidate with the same decision_id.
                event.update(phase="final", allowed=False, rule=reason, tags=[*event["tags"], reason],
                             trust_level="TRUST_UNTRUSTED", hook_ms=round(hook_ms, 3), hook_budget_ms=HOOK_BUDGET_MS)
                try:
                    _log_decision(event)
                except Exception:
                    pass  # The caller must receive the block even if the audit sink has failed.
            return False, reason
    return allowed, reason
