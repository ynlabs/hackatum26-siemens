"""Team handoff point. The team's reviewer reads the Controller directly."""

def review_command(command, *, controller_url, token):
    """Replace this body with the team's agreed review entry point.

    Input: command={"name": "rack1-alarm", "value": 1}.
    The team uses controller_url and token for its own read-only observations.
    Output: decision=allow/block/replace, reason, and optional actions.
    See docs/integration.md. This placeholder does NOT implement safety rules.
    """
    return {
        "decision": "block",
        "reason": "Safety modules are not connected yet.",
        "actions": [],
    }
