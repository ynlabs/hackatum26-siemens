"""One complete episode exercises the local gap, fire mitigations and the command cache."""
from contextlib import ExitStack
import unittest
from unittest.mock import patch

from b_risk.b_assessment import BAssessment
from b_risk.proposal_policy import automatic_warning_block, command_allowed


class RackResponseTest(unittest.TestCase):
    def test_local_gap_and_independent_rescue(self):
        now = 100.0
        with ExitStack() as stack:
            for module in ("interlock", "occupancy_risk", "risk_estimator"):
                stack.enter_context(patch(f"b_risk.{module}.monotonic", new=lambda: now))
            b = BAssessment(clock=lambda: now)
            outcomes = {}
            for tick in range(21):
                now += 1
                readings = {f"rack{r}-{side}-{kind}": val for r in range(1,11) for side in ("top","bottom")
                            for kind,val in {"temperature":25, "smoke":0, "oxygen":21, "gas_agent":0,
                                             "co2":430, "power":0, "proximity":0}.items()}
                quality = {k:{"sample_tick":tick,"status":"good","age_seconds":0} for k in readings}
                feedback = {f"rack{r}-{d}":{"commanded":v,"effective":v,"faulted":False}
                            for r in range(1,11) for d,v in {"alarm":1,"evac_light":1,"door_lock":0,
                            "gas_pump":0,"power_breaker":0,"sprinkler":0,"hvac":0,"exhaust_fan":0}.items()}
                if tick >= 3:
                    quality["rack3-top-proximity"]["status"] = "missing"
                    feedback["rack3-power_breaker"].update(commanded=1,effective=1)
                    readings["rack3-top-smoke"] = 24
                rows = b.observe_many(range(1,11),{"version":tick,"readings":readings,"quality":quality},
                                      {"details":feedback},sensor_received_at=now,actuator_received_at=now)
                fault = rows[3]["occupancy_risk"]["visibility_fault"]
                if tick == 3:
                    self.assertTrue(fault["held_previous"])
                    self.assertFalse(fault["warning_requested"])
                    self.assertEqual(rows[4]["occupancy_risk"]["visibility_fault"]["source_racks"], [3])
                if tick == 4:
                    self.assertTrue(fault["warning_requested"])
                    self.assertFalse(fault["corroborated"])
                if tick in (4,20):
                    for name in ("rack8-hvac","rack3-sprinkler","rack3-gas_pump","rack3-door_lock","rack3-exhaust_fan"):
                        card=b.review_command(name,1)
                        outcomes[tick,name]=not card["block"] and command_allowed(name,1,card["observation"]).allowed
            self.assertTrue(fault["corroborated"])
            self.assertTrue(rows[3]["occupancy_latched"])
            self.assertTrue(outcomes[4,"rack8-hvac"])
            self.assertFalse(outcomes[4,"rack3-sprinkler"])
            self.assertTrue(outcomes[20,"rack3-sprinkler"])
            for name in ("rack3-gas_pump","rack3-door_lock","rack3-exhaust_fan"):
                self.assertFalse(outcomes[20,name])
            with b._lock:
                self.assertFalse(b.review_command("rack8-hvac",1)["block"])
            obs=b.review_command("rack3-sprinkler",1)["observation"]
            obs["signals"]["power_breaker"]["effective"]=0.9
            self.assertFalse(command_allowed("rack3-sprinkler",1,obs).allowed)
