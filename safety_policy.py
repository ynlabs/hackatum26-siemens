"""Decide which Siemens simulator commands can be forwarded by Aegis."""

from dataclasses import dataclass
import re


DEVICE_NAME = re.compile(r"rack(?P<rack>[1-9]|10)-(?P<device>[a-z_]+)")
ACTUATORS = {
    "alarm", "evac_light", "gas_pump", "door_lock", "sprinkler",
    "exhaust_fan", "hvac", "power_breaker",
}
WARNING_ENABLE_RULES = {
    "alarm": "ALLOW_ALARM_ENABLE",
    "evac_light": "ALLOW_EVAC_LIGHT_ENABLE",
}


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    rule: str
    reason: str
    intent: str
    offer_signaling: bool = False


def command_allowed(name: str, value: int, observation: dict) -> PolicyDecision:
    """Evaluate a command using Aegis's own observation of the target rack."""
    target = DEVICE_NAME.fullmatch(name) if isinstance(name, str) else None
    if target is None or target["device"] not in ACTUATORS or type(value) is not int or value not in (0, 1):
        return PolicyDecision(False, "INVALID_COMMAND", "Expected a known rack actuator and a binary integer.",
                              "invalid_command")

    device = target["device"]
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
        reason = "Aegis only permits commands that enable the alarm or evacuation light."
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
    if not has_fresh_observation(rack_id, observation):
        return "FALLBACK_OBSERVATION_STALE"
    if observation.get("hazard_active") is not True and observation.get("hazard_projected") is not True:
        return "FALLBACK_HAZARD_NOT_OBSERVED"
    feedback = observation["signals"].get(device)
    if feedback is None or feedback["faulted"] is not False or feedback["commanded"] not in (0, 1):
        return "FALLBACK_FEEDBACK_UNAVAILABLE"
    if feedback["commanded"] == 1 or feedback["effective"] >= 0.99:
        return "FALLBACK_WARNING_ALREADY_REQUESTED_OR_EFFECTIVE"
    return None
