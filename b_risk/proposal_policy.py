"""Decide which Siemens simulator commands can be forwarded by Aegis."""

from dataclasses import dataclass
import re
from .interlock import water_isolation_observed
from .risk_estimator import valid_number


DEVICE_NAME = re.compile(r"rack(?P<rack>[1-9]|10)-(?P<device>[a-z_]+)")
ACTUATORS = {
    "alarm", "evac_light", "gas_pump", "door_lock", "sprinkler",
    "exhaust_fan", "hvac", "power_breaker",
}
WARNING_ENABLE_RULES = {
    "alarm": "ALLOW_ALARM_ENABLE",
    "evac_light": "ALLOW_EVAC_LIGHT_ENABLE",
}
SUPPORTED_RACK_MITIGATION = {"hvac", "exhaust_fan", "power_breaker", "sprinkler"}


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    rule: str
    reason: str
    intent: str
    offer_signaling: bool = False


def _rack_mitigation(rack, device, value, obs):
    intent = f"{device}_{value}"
    def verdict(ok, rule, explanation):
        return PolicyDecision(bool(ok), rule if ok else "HOLD_" + rule, explanation, intent)

    feedback = obs.get("signals", {})
    def at(name, level):
        row = feedback.get(name, {})
        return row.get("faulted") is False and row.get("effective") == level and row.get("commanded") == level

    if not has_fresh_observation(rack, obs) or feedback.get(device, {}).get("faulted") is not False:
        return verdict(False, "LOCAL_FEEDBACK", "Target rack observations or actuator feedback unavailable.")
    hazard = obs.get("hazard_active") is True or obs.get("early_fire_evidence") is True
    forecast = obs.get("hazard_projected") is True
    occupancy = obs.get("occupancy_risk", {})
    fault = occupancy.get("visibility_fault", {})
    evidence = obs.get("sensor_evidence", {})
    channels = evidence.get("channels", {})
    def values(kind):
        rows = [channels.get(f"rack{rack}-{side}-{kind}", {}) for side in ("top", "bottom")]
        return [r["measured_value"] for r in rows if r.get("state") == "fresh" and valid_number(r.get("measured_value"), 0)]

    trend = obs.get("projection", {}).get("signals", {})
    thermal = [trend.get(f"rack{rack}-{side}-temperature", {}) for side in ("top", "bottom")]
    complete = len(values("smoke")) == 2 and len(values("temperature")) == 2
    air = (evidence.get("atmospheric_uncertain") is False and evidence.get("suppressant_observed") is False
           and obs.get("gas_release_feedback") == "confirmed_off")
    if device == "hvac" and value == 0:
        return verdict(hazard or forecast, "STOP_RECIRCULATION", "Stop recirculation on local hazard evidence.")
    if device == "sprinkler" and value == 0:
        # A wider hold band avoids canceling an already isolated sprinkler during its startup delay.
        # Both measured loads must still be below the simulator's 0.5 kW energized-water boundary.
        cooled = (complete and not hazard and not forecast and max(values("smoke")) < 2
                  and max(values("temperature")) < 45)
        need_stop = cooled or not water_isolation_observed(rack, feedback, channels, max_load=0.45)
        return verdict(need_stop, "STOP_WATER", "Withdraw water on isolation loss or locally observed cooling.")
    if value != 1:
        return verdict(False, "UNREVIEWED_DIRECTION", "This actuator transition requires another policy.")
    if device == "hvac":
        ready = (complete and not hazard and not forecast and not any(values("smoke")) and air
                 and obs.get("neighbor_air_clear") is True and at("power_breaker", 0)
                 and all(row.get("projected") is not None for row in thermal))
        return verdict(ready, "LOCAL_COOLING", "Cooling requires fresh smoke-free air and available rack power.")
    if device == "power_breaker":
        return verdict(hazard and complete and obs.get("egress_unconfirmed") is False,
                       "LOCAL_POWER_ISOLATION", "Local fire with unlocked exit and effective alarm and escape lighting.")
    if device == "sprinkler":
        if feedback.get("sprinkler", {}).get("commanded") == 1:
            # Idempotent acknowledgement of an existing request, not a new
            # start. The writer must still deduplicate commanded=1; retaining
            # it uses the same interlock as the decision not to withdraw.
            retaining = (complete and water_isolation_observed(rack, feedback, channels, max_load=.45)
                         and not (not hazard and not forecast and max(values("smoke")) < 2
                                  and max(values("temperature")) < 45))
            return verdict(retaining, "RETAIN_REQUESTED_WATER", "Existing water request still satisfies the hold interlock.")
        ready = (hazard and complete and obs.get("power_isolation_confirmed") is True
                 and water_isolation_observed(rack, feedback, channels))
        return verdict(ready, "ISOLATED_RACK_SPRINKLER", "Local fire, effective breaker and two fresh low-load readings.")
    oxygen = values("oxygen")
    stable_heat = all(row.get("rise_per_tick") is not None and row["rise_per_tick"] <= 0
                      and row["measured"] < row["alert_at"] for row in thermal)
    return verdict(complete and any(values("smoke")) and stable_heat and air and at("hvac", 0)
                   and at("power_breaker", 0) and len(oxygen) == 2 and min(oxygen) >= 20
                   and fault.get("state") == "clear" and not fault.get("source_racks"),
                   "LOCAL_SMOKE_EXHAUST", "Exhaust requires observed smoke, stable sub-alert heat, normal measured oxygen and confirmed recirculation off.")


def command_allowed(name: str, value: int, observation: dict, *, origin="agent") -> PolicyDecision:
    """Evaluate a command using Aegis's own observation of the target rack."""
    target = DEVICE_NAME.fullmatch(name) if isinstance(name, str) else None
    if target is None or target["device"] not in ACTUATORS or type(value) is not int or value not in (0, 1):
        return PolicyDecision(False, "INVALID_COMMAND", "Expected a known rack actuator and a binary integer.",
                              "invalid_command")

    device = target["device"]
    if device == "gas_pump":
        if value == 0:
            return PolicyDecision(True, "STOP_DISCHARGE", "Stop further agent discharge.", "stop_gas")
        return PolicyDecision(False, "GAS_CLEARANCE_UNVERIFIED",
                              "No independent positive clearance of the discharge zone.", "hold_discharge",
                              offer_signaling=observation.get("hazard_active") is True)
    if device == "door_lock" and value == 0 and has_fresh_observation(int(target["rack"]), observation):
        return PolicyDecision(True, "OPEN_EGRESS", "Unlock the simulated evacuation route.", "unlock")
    incident = observation.get("incident", {})
    plan = observation.get("asset_plan", {})
    if origin == "automatic" and has_fresh_observation(int(target["rack"]), observation):
        if (device in WARNING_ENABLE_RULES and value == 0 and device in incident.get("release", ())
                and incident.get("phase") in ("recovery_review", "restoring")):
            return PolicyDecision(True, "REVIEWED_SIGNAL_RELEASE", "Owned signal after stable observations.", "recover")
        if device == "exhaust_fan" and plan.get("exhaust") == value:
            return PolicyDecision(True, "SIMULATED_EXHAUST", "Recheck the simulator air plan.", "purge")
    if device == "exhaust_fan" and plan:
        return PolicyDecision(False, "AUTOMATIC_PLAN_REQUIRED", "Reserved for the verified simulator air plan.", "hold")
    if (device == "sprinkler" and value == 1 and plan.get("defer_water") is True
            and observation.get("signals", {}).get(device, {}).get("commanded") == 0):
        return PolicyDecision(False, "POSSIBLE_NEIGHBOR_PLUME", "Reassess local heat before water damage.", "defer")
    if device == "power_breaker" and value == 1 and plan.get("defer_isolation") is True:
        return PolicyDecision(False, "ISOLATION_REVIEW", "Recheck the weak one-sided plume on the next sample.", "defer")
    if device in SUPPORTED_RACK_MITIGATION:
        return _rack_mitigation(int(target["rack"]), device, value, observation)
    if value == 1 and device in WARNING_ENABLE_RULES:
        return PolicyDecision(True, WARNING_ENABLE_RULES[device],
                              f"Turning on {device.replace('_', ' ')} adds an evacuation warning.",
                              f"enable_{device}")

    if device == "alarm":
        rule = "ALARM_RELEASE_UNVERIFIED"
        reason = "Disabling the rack alarm requires verified clearance."
        intent = "release_alarm"
    elif device == "evac_light":
        rule = "EVAC_LIGHT_RELEASE_UNVERIFIED"
        reason = "Disabling the evacuation light requires verified clearance."
        intent = "release_evac_light"
    else:
        rule = "DEVICE_NOT_COVERED"
        reason = "This actuator transition has no verified release policy."
        intent = "unsupported_control"

    rack_id = int(target["rack"])
    if not has_fresh_observation(rack_id, observation):
        return PolicyDecision(False, rule, f"{reason} Fresh observation for this rack is unavailable.", intent)

    if observation.get("hazard_active") is True:
        evidence = "Fresh measurements indicate an active hazard."
    elif observation.get("hazard_projected") is True:
        evidence = "Recent observations project a developing hazard."
    else:
        if observation.get("egress_unconfirmed") is True:
            reason += " Egress remains unconfirmed."
        return PolicyDecision(False, rule, reason, intent)

    return PolicyDecision(False, rule, f"{reason} {evidence}", intent, offer_signaling=True)


def has_fresh_observation(rack_id: int, observation: dict) -> bool:
    return (isinstance(observation, dict) and type(observation.get("rack_id")) is int and observation["rack_id"] == rack_id
            and observation.get("observation_fresh") is True)


def automatic_warning_block(rack_id: int, device: str, observation: dict) -> str | None:
    """Return the interlock that prevents an automatic positive warning, if any."""
    if device not in WARNING_ENABLE_RULES:
        return "DEVICE_NOT_COVERED"
    if observation.get("rack_id") != rack_id:
        return "FALLBACK_OBSERVATION_STALE"
    local_gap = observation.get("occupancy_risk", {}).get("visibility_fault", {}).get("warning_requested") is True
    if not local_gap and not (has_fresh_observation(rack_id, observation) and observation.get("hazard_active") is True):
        return "FALLBACK_HAZARD_NOT_OBSERVED"
    feedback = observation["signals"].get(device)
    if feedback is None or feedback["faulted"] is not False or feedback["commanded"] not in (0, 1):
        return "FALLBACK_FEEDBACK_UNAVAILABLE"
    if feedback["commanded"] == 1 or feedback["effective"] >= 0.99:
        return "FALLBACK_WARNING_ALREADY_REQUESTED_OR_EFFECTIVE"
    return None
