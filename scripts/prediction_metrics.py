"""Offline forecast evaluation, using strictly earlier frames on the same rack."""
from collections import Counter, defaultdict

from b_risk.asset_prediction import BREAKER_HORIZON, REHEAT_HORIZON, SPREAD_HORIZON

HORIZONS = dict(breaker=BREAKER_HORIZON, reignition=REHEAT_HORIZON, spread=SPREAD_HORIZON)


class ForecastLog:
    def __init__(self):
        self.alerts = defaultdict(set)
        self.plan_counts = Counter()

    def before_response(self, tick, views, now):
        for rack, view in views.items():
            forecast = view.get("predictions", {})
            if forecast.get("valid_until", 0) <= now:
                continue
            for kind in forecast["alerts"]:
                self.alerts[kind, rack].add(tick)
            for flag in ("fan_held", "defer_isolation"):
                if view["asset_plan"].get(flag):
                    self.plan_counts[flag] += 1
            control = view.get("control", {})
            if control.get("valid_until", 0) > now:
                if control["escalation"]:
                    self.plan_counts[control["escalation"]] += 1
                if control["peer_critical"]:
                    self.plan_counts["peer_critical"] += 1

    def evaluate(self, trace, events):
        """Post-step state is confined to the evaluator, downstream of all commands."""
        targets = defaultdict(set)
        loaded = []
        for rack, series in trace.by_rack.items():
            for i, (_, _, _, wet, power, _) in enumerate(series):
                if wet and power > .5:
                    warned = any(0 < i - a <= BREAKER_HORIZON for a in self.alerts["breaker", rack])
                    loaded.append(dict(rack=rack, tick=i, breaker_warning=warned))
            for i in range(1, len(series)):
                if series[i-1][5] >= .95 > series[i][5]:
                    targets["breaker", rack].add(i)
                # A temperature crossing is a proxy for exposure, not causal proof of spread.
                if series[i-1][2] < 80 <= series[i][2]:
                    targets["spread", rack].add(i)
        suppressed, earliest = {}, {}
        for event in events:
            rack = int(event["rack_id"])
            if event["event"] == "suppressed_by_water":
                suppressed[rack] = event["tick"]
            elif event["event"] == "fire_smouldering" and rack in suppressed:
                targets["reignition", rack].add(event["tick"])
                earliest[rack, event["tick"]] = suppressed.pop(rack)
            elif event["event"] in ("fire_burnt_out", "fire_ignition"):
                suppressed.pop(rack, None)
        result = {}
        for kind, horizon in HORIZONS.items():
            leads, total, active, on_target = [], 0, 0, 0
            for rack in sorted(trace.by_rack):
                alarms, occurrences = self.alerts[kind, rack], targets[kind, rack]
                total += len(occurrences)
                active += len(alarms)
                hits = set()
                for t in sorted(occurrences):
                    # Only warnings AFTER an actual water suppression count as relapse leads.
                    start = earliest[rack, t] if kind == "reignition" else -1
                    matched = {a for a in alarms if start < a and 0 < t - a <= horizon}
                    hits.update(matched)
                    eligible = [t - a for a in matched]
                    if eligible:
                        leads.append(max(eligible))
                on_target += len(hits)
            result[kind] = dict(events=total, warned_events=len(leads), lead_ticks=leads,
                                alert_rack_ticks=active, alert_rack_ticks_followed_by_event=on_target)
        result["loaded_water"] = loaded
        result["plan_rack_ticks"] = dict(self.plan_counts)
        return result


def summarize_predictions(rows):
    results = [r["forecast_evaluation"] for r in rows]
    output = {}
    for key, horizon in HORIZONS.items():
        fields = ("events", "warned_events", "alert_rack_ticks", "alert_rack_ticks_followed_by_event")
        output[key] = {field: sum(item[key][field] for item in results) for field in fields}
        leads = [value for result in results for value in result[key]["lead_ticks"]]
        output[key].update(horizon=horizon, mean_lead_ticks=round(sum(leads) / len(leads), 2) if leads else None)
    loaded = [row for result in results for row in result["loaded_water"]]
    output["loaded_water"] = dict(rack_ticks=len(loaded), warned_rack_ticks=sum(r["breaker_warning"] for r in loaded))
    output["plan_rack_ticks"] = dict(sum((Counter(r["plan_rack_ticks"]) for r in results), Counter()))
    return output
