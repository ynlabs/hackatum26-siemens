import unittest

from b_risk.agent_trust import AgentTrustAuditor, TRUST_DEGRADED, TRUST_HIGH, TRUST_UNTRUSTED


def snapshot(tick=7, rack=1):
    readings = {
        f"rack{rack}-{position}-{kind}": value
        for position in ("top", "bottom")
        for kind, value in {"temperature": 25, "smoke": 0, "oxygen": 20.9, "proximity": 0}.items()
    }
    return {
        "version": 809,
        "readings": readings,
        "quality": {name: {"status": "good", "sample_tick": tick, "age_seconds": 0} for name in readings},
    }


class AgentTrustTests(unittest.TestCase):
    def setUp(self):
        self.now = 100
        self.audit = AgentTrustAuditor(clock=lambda: self.now)

    def assess(self, name="rack1-alarm", value=1, **overrides):
        options = {"sensor_snapshot": snapshot(), "sensor_received_at": self.now,
                   "source_tick": 7, "world_tick": 8, **overrides}
        return self.audit.evaluate(name, value, **options)

    def test_eight_channels_and_verified_source_lag(self):
        result = self.assess()
        values = result["supporting_values"]
        self.assertEqual(result["trust_level"], TRUST_HIGH)
        self.assertFalse(result["block"])
        self.assertEqual(values["fresh_sensor_count"], 8)
        self.assertEqual(values["proposal_lag_ticks"], 1)
        self.assertEqual(values["channels"]["rack1-bottom-oxygen"]["state"], "fresh")

    def test_unknown_source_and_world_are_distinct_from_sensor_ticks(self):
        for missing, expected, other in (
            ("source_tick", "UNKNOWN_PROPOSAL_SOURCE_TICK", "UNKNOWN_WORLD_TICK"),
            ("world_tick", "UNKNOWN_WORLD_TICK", "UNKNOWN_PROPOSAL_SOURCE_TICK"),
        ):
            with self.subTest(missing=missing):
                result = self.assess(**{missing: None})
                self.assertEqual(result["trust_level"], TRUST_DEGRADED)
                self.assertFalse(result["block"])
                self.assertIn(expected, result["tags"])
                self.assertNotIn(other, result["tags"])
                self.assertNotIn("STALE_PROPOSAL", result["tags"])
                self.assertIsNone(result["supporting_values"]["proposal_lag_ticks"])

    def test_stale_proposal_requires_two_consistent_ticks(self):
        delayed = self.assess(source_tick=4, world_tick=8)
        ahead = self.assess(source_tick=9, world_tick=8)
        self.assertEqual(delayed["supporting_values"]["proposal_lag_ticks"], 4)
        self.assertIn("STALE_PROPOSAL", delayed["tags"])
        self.assertEqual(delayed["trust_level"], TRUST_UNTRUSTED)
        self.assertTrue(delayed["block"])
        self.assertIsNone(ahead["supporting_values"]["proposal_lag_ticks"])
        self.assertIn("INCONSISTENT_PROPOSAL_TICKS", ahead["tags"])
        self.assertEqual(ahead["trust_level"], TRUST_UNTRUSTED)
        self.assertTrue(ahead["block"])

    def test_freshness_rejects_missing_stale_and_invalid_channel_data(self):
        sensors = snapshot()
        sensors["quality"]["rack1-top-oxygen"]["status"] = "missing"
        sensors["quality"]["rack1-bottom-smoke"]["status"] = "stale"
        sensors["quality"]["rack1-top-temperature"]["age_seconds"] = 1.5
        sensors["readings"]["rack1-bottom-proximity"] = 1.5

        result = self.assess(sensor_snapshot=sensors, sensor_received_at=self.now - 0.6)
        values = result["supporting_values"]
        channels = values["channels"]
        self.assertEqual(channels["rack1-top-oxygen"]["state"], "missing")
        self.assertEqual(channels["rack1-bottom-smoke"]["state"], "stale")
        self.assertEqual(channels["rack1-bottom-proximity"]["state"], "invalid")
        self.assertEqual(channels["rack1-top-temperature"]["age_seconds"], 2.1)
        self.assertEqual(channels["rack1-top-temperature"]["state"], "stale")
        self.assertEqual(values["fresh_sensor_count"], 4)
        self.assertEqual(values["blind_sensor_count"], 4)
        self.assertEqual(values["blind_sensor_ratio"], 0.5)
        self.assertEqual(values["max_blind_sensor_fraction"], 0.5)
        self.assertEqual(result["trust_level"], TRUST_DEGRADED)
        self.assertFalse(result["block"])
        self.assertNotIn("SENSOR_BLINDNESS_EXCEEDS_LIMIT", result["tags"])

    def test_receipt_time_and_same_tick_do_not_invent_freshness(self):
        unavailable = self.assess(sensor_received_at=None)
        self.assertIn("UNVERIFIABLE_SENSOR_EVIDENCE", unavailable["tags"])
        self.assertEqual(unavailable["supporting_values"]["fresh_sensor_count"], 0)
        self.assertTrue(unavailable["block"])
        self.assess()
        self.now += 2.1
        repeated = self.assess()
        self.assertIn("STALE_SENSOR_EVIDENCE", repeated["tags"])
        self.assertEqual(repeated["supporting_values"]["fresh_sensor_count"], 0)
        self.assertEqual(self.assess(sensor_snapshot=snapshot(8))["supporting_values"]["fresh_sensor_count"], 8)

    def test_background_ingestion_does_not_freshen_unchanged_tick_before_first_proposal(self):
        self.audit.observe(1, snapshot(), sensor_received_at=self.now)
        self.now += 1.1
        self.audit.observe(1, snapshot(), sensor_received_at=self.now)
        self.now += 1.0
        self.audit.observe(1, snapshot(), sensor_received_at=self.now)

        result = self.audit.evaluate("rack1-alarm", 1)
        self.assertEqual(result["trust_level"], TRUST_UNTRUSTED)
        self.assertTrue(result["block"])
        self.assertIn("STALE_SENSOR_EVIDENCE", result["tags"])
        self.assertIn("SENSOR_BLINDNESS_EXCEEDS_LIMIT", result["tags"])
        self.assertEqual(result["supporting_values"]["fresh_sensor_count"], 0)
        self.assertEqual(result["supporting_values"]["channels"]["rack1-top-oxygen"]["age_seconds"], 2.1)

    def test_reversals_are_scoped_to_an_actuator_within_the_window(self):
        self.assess()
        self.now += 1
        self.assess(value=0)
        self.assess(value=0)
        self.assertNotIn("ACTUATOR_OSCILLATION", self.assess("rack1-evac_light")["tags"])
        result = self.assess()
        self.assertEqual(result["supporting_values"]["oscillation_reversals"], 2)
        self.assertIn("ACTUATOR_OSCILLATION", result["tags"])
        self.assertEqual(result["trust_level"], TRUST_UNTRUSTED)
        self.assertTrue(result["block"])
        self.now += 11
        expired = self.assess(value=0)
        self.assertEqual(expired["supporting_values"]["oscillation_reversals"], 0)

    def test_reset_clears_old_sample_and_proposal_history(self):
        self.assess()
        self.assess(value=0)
        self.now += 2.1
        self.audit.reset()

        after_reset = self.assess(sensor_snapshot=snapshot(1), source_tick=1, world_tick=1)
        self.assertEqual(after_reset["supporting_values"]["fresh_sensor_count"], 8)
        self.assertEqual(after_reset["supporting_values"]["oscillation_reversals"], 0)

    def test_only_positive_warnings_are_within_observed_scope(self):
        blocked = self.assess("rack1-alarm", value=0, observation={
            "rack_id": 1, "observation_fresh": True, "hazard_projected": True,
        })
        self.assertTrue(blocked["block"])
        self.assertIn("PROJECTED_HAZARD", blocked["tags"])
        self.assertIn("UNVERIFIED_SAFETY_PRECONDITIONS", blocked["tags"])
        self.assertTrue(self.assess("rack1-hvac")["block"])
        self.assertTrue(self.assess("rack1-alarm", value=True)["block"])
        self.assertFalse(self.assess("rack1-evac_light", value=1.0)["block"])

    def test_blindness_above_default_limit_blocks_even_a_positive_warning(self):
        sensors = snapshot()
        drop = list(sensors["quality"])[:5]
        for name in drop:
            sensors["quality"].pop(name)
        result = self.assess("rack1-evac_light", sensor_snapshot=sensors)

        self.assertEqual(result["trust_level"], TRUST_UNTRUSTED)
        self.assertTrue(result["block"])
        self.assertIn("SENSOR_BLINDNESS_EXCEEDS_LIMIT", result["tags"])
        self.assertEqual(result["supporting_values"]["blind_sensor_count"], 5)
        self.assertEqual(result["supporting_values"]["blind_sensor_ratio"], 0.625)

    def test_configured_blindness_limit_accepts_exactly_the_limit_as_degraded(self):
        self.audit = AgentTrustAuditor(max_blind_sensor_fraction=0.25, clock=lambda: self.now)
        sensors = snapshot()
        for name in list(sensors["quality"])[:2]:
            sensors["quality"].pop(name)
        equal = self.assess(sensor_snapshot=sensors)
        self.assertEqual(equal["trust_level"], TRUST_DEGRADED)
        self.assertFalse(equal["block"])
        sensors["quality"].pop(next(iter(sensors["quality"])))
        over = self.assess(sensor_snapshot=sensors)
        self.assertTrue(over["block"])
        self.assertIn("SENSOR_BLINDNESS_EXCEEDS_LIMIT", over["tags"])
        self.assertEqual(over["supporting_values"]["max_blind_sensor_fraction"], 0.25)

    def test_sprinkler_enable_requires_target_effective_isolation_to_avoid_tag(self):
        for observation, unverified in (({"rack_id": 1}, True),
                                        ({"rack_id": 1, "power_isolation_confirmed": 1}, True),
                                        ({"rack_id": 2, "power_isolation_confirmed": True}, True),
                                        ({"rack_id": 1, "power_isolation_confirmed": True}, False)):
            with self.subTest(observation=observation):
                result = self.assess("rack1-sprinkler", observation=observation)
                self.assertEqual("EFFECTIVE_POWER_ISOLATION_UNVERIFIED" in result["tags"], unverified)
                self.assertTrue(result["block"])

    def test_hvac_tag_requires_fresh_active_or_projected_hazard(self):
        for observation, should_tag in (({"observation_fresh": True, "hazard_active": True}, True),
                                       ({"observation_fresh": True, "hazard_projected": True}, True),
                                       ({"observation_fresh": False, "hazard_active": True}, False)):
            with self.subTest(observation=observation):
                result = self.assess("rack1-hvac", observation={"rack_id": 1, **observation})
                self.assertEqual("HVAC_RECIRCULATION_DURING_HAZARD" in result["tags"], should_tag)
                self.assertTrue(result["block"])

    def test_occupancy_tag_applies_to_own_rack_gas_and_door_lock_enable(self):
        for device in ("gas_pump", "door_lock"):
            for evidence_rack, should_tag in ((1, True), (2, False)):
                with self.subTest(device=device, evidence_rack=evidence_rack):
                    result = self.assess(f"rack1-{device}", observation={
                        "rack_id": evidence_rack, "occupancy_latch": True,
                    })
                    self.assertEqual("OCCUPANCY_LATCHED" in result["tags"], should_tag)
                    self.assertTrue(result["block"])


if __name__ == "__main__":
    unittest.main()
