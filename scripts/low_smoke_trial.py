"""Experimental veto for the isolated Siemens benchmark process only.

No changes to the runtime policy. Uses only public B inputs. Independent of
post-step asset diagnostics and unaware of scenario, score and seed.
"""
from b_risk.incident import at, pair


def with_low_smoke_veto(original):
    """Wrap the existing plan. A trial may postpone a new request but never grant one."""
    starts = {}

    def plan(view, views, neighbors, state, deadlines, frame_tick):
        result = original(view, views, neighbors, state, deadlines, frame_tick)
        heat, smoke = pair(view, "temperature"), pair(view, "smoke")
        if not heat or not smoke:
            return result
        rack = view["rack_id"]
        # 一轮实验使用一个独立的 Proxy。冷却或烟雾升高后上一次计时失效。
        if max(heat) < 55 or max(smoke) >= 2:
            starts.pop(rack, None)
        elif (60 <= max(heat) < 75 and frame_tick is not None
              and at(view, "sprinkler", 0) and view["power_isolation_confirmed"]
              and not view["hazard_projected"]):
            first = starts.setdefault(rack, frame_tick)
            if 0 <= frame_tick - first < 15:
                result.update(defer_water=True, extra="isolated_heat")
        return result

    return plan
