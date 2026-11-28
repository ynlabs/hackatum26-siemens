"""Opt-in cache-only adapter. Does not replace team A/B code or start threads.

This pair-return hook ONLY intercepts; it cannot safely execute multi-step
alternatives. Integrating Coordinator requires an explicit proxy owner change.
"""
from time import monotonic

from .kernel import Command, Policy, SnapshotStore

store = SnapshotStore()
policy = Policy()


def example_command_decision(actuator, value, plant):
    try:
        cmd = Command.parse(actuator, value)
        decision = policy.evaluate(cmd.name, cmd.value, store.current(cmd.rack), monotonic())
        return decision.allowed, f"{decision.code}: {decision.reason}"
    except Exception:
        return False, "POLICY_ERROR: Invalid request or unavailable evidence; no forwarding."
