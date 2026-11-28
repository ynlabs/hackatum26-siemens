"""A/B/C handoff for the Siemens optional command proxy template."""

from time import monotonic

from b_assessment import BAssessment
from safety_policy import DEVICE_NAME, command_allowed


# A and C import this module in the same proxy process and share one B cache.
_assessment = BAssessment()


def publish_observation(rack_id: int, sensor_snapshot: dict, actuator_snapshot: dict, *,
                        sensor_received_at: float, actuator_received_at: float | None) -> dict:
    # A hands over the Controller envelopes with `readings`, `quality`, and `details` intact.
    # Keep the original sample ticks and time-stamp each response in the proxy's monotonic clock.
    return _assessment.observe(
        rack_id, sensor_snapshot, actuator_snapshot,
        sensor_received_at=sensor_received_at, actuator_received_at=actuator_received_at,
    )


def sample_plant(plant) -> None:
    """Read one pair of snapshots in A's background sampling loop."""
    # A uses Plant.get so sensor quality and both response envelopes reach B.
    sensors = plant.get("sensors/readings")
    sensors_received_at = monotonic()
    actuators = plant.get("actuators")
    actuators_received_at = monotonic()
    for rack_id in range(1, 11):
        publish_observation(
            rack_id, sensors, actuators,
            sensor_received_at=sensors_received_at, actuator_received_at=actuators_received_at,
        )


def example_command_decision(actuator: str, value, plant) -> tuple[bool, str]:
    """Implement the template's command hook and return its allow/reason pair."""
    # C keeps the template's three arguments. Any plant reads belong in A's sampling loop.
    target = DEVICE_NAME.fullmatch(actuator)
    observation = _assessment.current(int(target["rack"])) if target else {}
    # C accepts the Agent's 0.0 and 1.0 while preserving the binary-number contract.
    if type(value) in (int, float) and value in (0, 1):
        value = int(value)
    decision = command_allowed(actuator, value, observation)
    # C makes the final decision. B's proposal_review describes the evidence for review.
    return decision.allowed, decision.reason
