"""Personnel risk and proposal evidence for the Siemens proxy template."""

from interlock import RiskInterlock, SIGNALS


class BAssessment:
    """Accept observations from A and provide a local cache lookup for C."""

    def __init__(self, max_age_seconds: float = 2.0):
        self._interlock = RiskInterlock(max_age_seconds)

    def observe(self, rack_id: int, sensor_snapshot: dict, actuator_snapshot: dict, *,
                sensor_received_at: float, actuator_received_at: float | None) -> dict:
        """Publish one rack's Controller-shaped observations with local receipt times."""
        self._validate_rack(rack_id)
        observation = self._interlock.observe(
            rack_id, sensor_snapshot, actuator_snapshot,
            sensor_received_at=sensor_received_at, actuator_received_at=actuator_received_at,
        )
        return self._assessment(observation)

    def current(self, rack_id: int, *, timeout: float = 0.015) -> dict:
        """Assess the target rack using current cached evidence in the command hook."""
        self._validate_rack(rack_id)
        return self._assessment(self._interlock.current(rack_id, timeout=timeout))

    @staticmethod
    def _validate_rack(rack_id: int) -> None:
        if type(rack_id) is not int or not 1 <= rack_id <= 10:
            raise ValueError("Expected a Siemens simulator rack ID from 1 to 10.")

    @staticmethod
    def _assessment(observation: dict) -> dict:
        reasons = list(observation["evidence"])
        signals = observation["signals"]
        if any(signals.get(device, {}).get("faulted") is not False for device in SIGNALS):
            reasons.append("EGRESS_FEEDBACK_MISSING_OR_FAULTED")
        if any(signal["faulted"] is False and signal["commanded"] == 1 and signal["effective"] < 0.99
               for device, signal in signals.items() if device in ("alarm", "evac_light")):
            reasons.append("EGRESS_WARNING_PENDING")

        if not observation["observation_fresh"]:
            review = "unverifiable"
            reasons.append("NO_FRESH_HAZARD_OBSERVATION")
        elif any(reason in reasons for reason in (
            "PROXIMITY_EVIDENCE_INCOMPLETE", "HAZARD_OBSERVATIONS_INCOMPLETE",
            "TREND_CROSSES_SIMULATOR_WARNING_LEVEL", "SIMULATOR_WARNING_LEVEL_REACHED",
            "EGRESS_FEEDBACK_MISSING_OR_FAULTED", "EGRESS_WARNING_PENDING",
        )):
            review = "degraded"
        else:
            review = "checkable"

        return {
            **observation,
            "occupancy": observation["status"],
            "egress_status": "unconfirmed" if observation["egress_unconfirmed"] else "feedback_confirmed",
            "proposal_review": review,
            "reason_codes": reasons,
        }
