"""Observe stalled fire responses without granting permits or writing devices.

The B policy remains the source of candidate permission; C and the Proxy still
review every actual command. A ``ready_to_suppress`` state is only a candidate,
never a claim that water was sent or that a fire was extinguished.
"""

from copy import deepcopy

from b_risk.interlock import water_isolation_observed
from b_risk.proposal_policy import command_allowed
from c_safety_decision.kernel import (
    WATER_BREAKER_MIN, WATER_HOLD_MAX_LOAD, WATER_START_MAX_LOAD, number,
)


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _feedback(value):
    row = _mapping(value)
    feedback = {
        "commanded": row.get("commanded") if number(row.get("commanded"), 0, 1)
        and row["commanded"] in (0, 1) else None,
        "effective": row.get("effective") if number(row.get("effective"), 0, 1) else None,
        "faulted": row.get("faulted") if type(row.get("faulted")) is bool else None,
    }
    if number(row.get("health"), 0, 1):
        feedback["health"] = row["health"]
    return feedback


def _breaker_condition(breaker, fresh):
    """Explain public feedback; never infer repair or grant a permit from health."""
    if not fresh:
        return "observation_unavailable"
    if breaker["faulted"]:
        return "faulted"
    if breaker["commanded"] != 1:
        return "not_requested"
    if breaker["effective"] >= WATER_BREAKER_MIN:
        return "effective"
    if "health" not in breaker:
        return "insufficient_health_unknown"
    if breaker["health"] < WATER_BREAKER_MIN:
        return "degraded"
    return "pending_or_unexplained"


class SuppressionMonitor:
    """Bounded, episode-local tracking of unavailable or inadequate isolation.

    Call under the Proxy lock. Call ``reset()`` on every episode change.
    ``available`` describes the caller's current observation availability, not
    permission to operate equipment. No automatic retry or recovery is issued.
    """

    def __init__(self, timeout_seconds=10.0, heartbeat_seconds=10.0):
        if not number(timeout_seconds, .001) or not number(heartbeat_seconds, .001):
            raise ValueError("Monitor timeout and heartbeat must be finite and positive.")
        self.timeout_seconds = float(timeout_seconds)
        self.heartbeat_seconds = float(heartbeat_seconds)
        self.reset()

    def reset(self):
        self._records = {}
        self._last_now = None

    def _time(self, now):
        if not number(now) or (self._last_now is not None and now < self._last_now):
            raise ValueError("Monitor requires a finite, nondecreasing monotonic time.")

    @staticmethod
    def _fresh_channels(rack, channels, kinds):
        return all(
            _mapping(channels.get(f"rack{rack}-{side}-{kind}")).get("state") == "fresh"
            and number(_mapping(channels.get(f"rack{rack}-{side}-{kind}")).get("measured_value"),
                       -100 if kind == "temperature" else 0)
            for side in ("top", "bottom") for kind in kinds
        )

    @staticmethod
    def _isolation_reasons(breaker, power, max_load):
        reasons = []
        if breaker["commanded"] is None or breaker["effective"] is None or breaker["faulted"] is None:
            reasons.append("BREAKER_FEEDBACK_UNAVAILABLE")
        if breaker["commanded"] != 1:
            reasons.append("BREAKER_NOT_REQUESTED")
        if breaker["faulted"] is True:
            reasons.append("BREAKER_FAULTED")
        if breaker["effective"] is not None and breaker["effective"] < WATER_BREAKER_MIN:
            reasons.append("BREAKER_EFFECTIVE_LOW")
        for side, value in power.items():
            if value is None:
                reasons.append(f"POWER_{side.upper()}_UNAVAILABLE")
            elif value > max_load:
                reasons.append(f"POWER_{side.upper()}_TOO_HIGH")
        return reasons

    def update(self, views, actuators, *, now, available):
        self._time(now)
        self._last_now = now
        views = _mapping(views)
        details = _mapping(_mapping(actuators).get("details"))
        for rack in range(1, 11):
            view = _mapping(views.get(rack))
            previous = self._records.get(rack)
            sprinkler = _feedback(details.get(f"rack{rack}-sprinkler"))
            measured = view.get("hazard_active") is True or view.get("early_fire_evidence") is True
            forecast = view.get("hazard_projected") is True
            warning = view.get("early_warning") is True
            # A breaker can degrade before the local fire threshold is reached.
            predictions = _mapping(view.get("predictions"))
            advisory = (predictions.get("alerts") and number(predictions.get("valid_until"))
                        and now < predictions["valid_until"])
            if not (previous or measured or forecast or warning or advisory or sprinkler["commanded"] == 1):
                continue
            breaker = _feedback(details.get(f"rack{rack}-power_breaker"))
            channels = _mapping(_mapping(view.get("sensor_evidence")).get("channels"))
            power = {}
            for side in ("top", "bottom"):
                channel = _mapping(channels.get(f"rack{rack}-{side}-power"))
                power[side] = channel.get("measured_value") if (
                    channel.get("state") == "fresh" and number(channel.get("measured_value"))) else None
            deadline = view.get("command_cache_valid_until")
            fresh = (available is True and view.get("rack_id") == rack
                     and view.get("observation_fresh") is True
                     and number(deadline) and deadline > now)
            reasons = []
            if not fresh:
                reasons.append("OBSERVATION_UNAVAILABLE")
            if not self._fresh_channels(rack, channels, ("temperature", "smoke")):
                reasons.append("HAZARD_EVIDENCE_INCOMPLETE")
                fresh = False
            if any(value is None for value in power.values()):
                reasons.append("POWER_EVIDENCE_INCOMPLETE")
                fresh = False
            signals = _mapping(view.get("signals"))
            for device, feedback in (("power_breaker", breaker), ("sprinkler", sprinkler)):
                if any(value is None for value in feedback.values()):
                    reasons.append(f"{device.upper()}_FEEDBACK_UNAVAILABLE")
                    fresh = False
                if feedback != _feedback(signals.get(device)):
                    reasons.append("ACTUATOR_FEEDBACK_MISMATCH")
                    fresh = False
            holding = sprinkler["commanded"] == 1
            limit = WATER_HOLD_MAX_LOAD if holding else WATER_START_MAX_LOAD
            isolation_reasons = self._isolation_reasons(breaker, power, limit)
            start_isolated = bool(fresh and water_isolation_observed(rack, signals, channels))
            hold_isolated = bool(fresh and water_isolation_observed(
                rack, signals, channels, max_load=WATER_HOLD_MAX_LOAD))
            # Calling this pure precheck never issues a command or bypasses C.
            policy = command_allowed(f"rack{rack}-sprinkler", 1, view) if fresh else None
            blocked_since = previous["blocked_since"] if previous else None
            requires_attention = False
            if not fresh:
                state = "observation_unavailable"
                requires_attention = bool(previous and previous["requires_attention"])
            elif (measured or holding) and not (hold_isolated if holding else start_isolated):
                blocked_since = now if blocked_since is None else blocked_since
                if now - blocked_since >= self.timeout_seconds:
                    state = "isolation_failed"
                else:
                    state = "isolation_lost" if holding else "waiting_isolation"
                requires_attention = (state in ("isolation_lost", "isolation_failed")
                                      or bool(previous and previous["requires_attention"]))
                reasons.extend(isolation_reasons)
            else:
                # Only fresh evidence can end the previous isolation wait.
                blocked_since = None
                if holding:
                    state = "suppression_requested"
                    if sprinkler["faulted"]:
                        reasons.append("SPRINKLER_FAULTED")
                        requires_attention = True
                elif measured and policy.allowed:
                    state = "ready_to_suppress"
                elif measured:
                    state = "suppression_blocked"
                    reasons.append(policy.rule)
                    requires_attention = True
                else:
                    state = "monitoring"
                    reasons.append("PROJECTED_HAZARD_ONLY" if forecast else
                                   "EARLY_WARNING_ONLY" if warning else "NO_HAZARD_OBSERVED")
            self._records[rack] = {
                "rack_id": rack, "state": state, "observed_at": now,
                "valid_until": deadline if number(deadline) else None,
                "observation_fresh": bool(fresh), "hazard_active": measured,
                "hazard_projected": forecast, "early_warning": warning, "blocked_since": blocked_since,
                "elapsed_seconds": round(max(0, now - blocked_since), 3) if blocked_since is not None else 0.0,
                "requires_attention": requires_attention,
                "reason_codes": list(dict.fromkeys(reasons)),
                "breaker": breaker, "sprinkler": sprinkler, "power": power,
                "breaker_condition": _breaker_condition(breaker, fresh),
                "isolation_start_confirmed": start_isolated,
                "isolation_hold_confirmed": hold_isolated,
                "start_policy_allowed": bool(policy and policy.allowed and start_isolated and measured),
                "start_policy_rule": policy.rule if policy else "OBSERVATION_UNAVAILABLE",
                "candidate_only": True,
            }
        return self.snapshot(now=now, available=available)

    def snapshot(self, *, now, available):
        self._time(now)
        racks = deepcopy(list(self._records.values()))
        for row in racks:
            if row["blocked_since"] is not None:
                row["elapsed_seconds"] = round(max(0, now - row["blocked_since"]), 3)
            if (available is not True or not row["observation_fresh"]
                    or not number(row["valid_until"]) or row["valid_until"] <= now):
                row["state"] = "observation_unavailable"
                row["observation_fresh"] = False
                row["start_policy_allowed"] = False
                row["start_policy_rule"] = "OBSERVATION_UNAVAILABLE"
                row["isolation_start_confirmed"] = row["isolation_hold_confirmed"] = False
                row["breaker_condition"] = "observation_unavailable"
                row["reason_codes"] = list(dict.fromkeys([*row["reason_codes"], "OBSERVATION_UNAVAILABLE"]))
        return {"racks": racks, "requires_attention": any(row["requires_attention"] for row in racks)}
