"""Unified A->B->C handoff. C only decides; the future unified executor is the sole writer."""

from .reviewer import UnifiedReviewer
import json
import logging


def _audit(event):
    # Correlate C's refusal with A's HTTP request log without changing A's API.
    from flask import g, has_request_context
    if has_request_context():
        event = {**event, "request_id": getattr(g, "request_id", None)}
    logging.getLogger("c_safety.review").info(json.dumps(event, ensure_ascii=False))

_reviewer = UnifiedReviewer(audit=_audit)


def publish_risk_assessment(risk, observation, *, assessed_at, source_version, controller_url):
    """B publishes its judgment paired with the exact A observation it used."""
    return _reviewer.publish(risk, observation, assessed_at=assessed_at,
                             source_version=source_version, controller_url=controller_url)


def reset_assessments(epoch):
    """Invoke after the controller reset and A/B history reset are confirmed."""
    _reviewer.reset(epoch)

def review_command(command, *, controller_url, token):
    """Keep A's exact call signature; no sampling, no HTTP and no device writes."""
    return _reviewer.review_command(command, controller_url=controller_url, token=token)


def configure_b_assessment(*, epoch, controller_url, simulation_tick_hz):
    """Integration startup: returns bridge for A's background frame publisher.

    Pass its review_command to the unified executor, or use this module's hook.
    Configure once before serving requests; this does not start a sampler.
    """
    from .b_bridge import AssessmentBridge
    global _reviewer
    bridge = AssessmentBridge(epoch=epoch, controller_url=controller_url,
                              simulation_tick_hz=simulation_tick_hz, audit=_audit)
    _reviewer = bridge
    return bridge
