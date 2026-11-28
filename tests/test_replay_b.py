from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from b_risk import interlock
from b_risk import occupancy_risk
from b_risk.replay_b import ReplayInputError, main, parse_proposal, replay
from b_risk import risk_estimator


def frame(*, run="demo-a", offset=0.1, received=0.0, tick=1):
    readings = {
        f"rack5-{position}-{kind}": value
        for position in ("top", "bottom")
        for kind, value in {
            "temperature": 25, "smoke": 0, "oxygen": 20.9, "proximity": 0, "co2": 450, "gas_agent": 0,
        }.items()
    }
    quality = {key: {"status": "good", "sample_tick": tick, "age_seconds": 0} for key in readings}
    details = {
        f"rack5-{device}": {"commanded": value, "effective": value, "faulted": False}
        for device, value in {"alarm": 1, "evac_light": 1, "door_lock": 0}.items()
    }
    return {
        "run_id": run, "source": "fixture", "rack_id": 5, "frame_offset_s": offset,
        "sensor_received_offset_s": received, "actuator_received_offset_s": received,
        "sensor_snapshot": {"version": tick, "readings": readings, "quality": quality},
        "actuator_snapshot": {"details": details},
    }


class ReplayTests(unittest.TestCase):
    def test_replays_receipt_times_and_labels_synthetic_proposal(self):
        sensors = frame()
        late = frame(offset=2.3, received=2.2)
        results = list(replay(map(json.dumps, (sensors, late)), proposals=[parse_proposal("rack5-alarm=1")]))
        first, second = results

        self.assertEqual(first["run_id"], "demo-a")
        self.assertEqual(first["source"], "fixture")
        self.assertTrue(first["run_reset"])
        self.assertFalse(second["run_reset"])
        self.assertIn("p_occ", first["assessment"])
        self.assertIn("occupancy_latched", first["assessment"])
        initial, aged = (record["diagnostic_proposals"][0] for record in results)
        self.assertEqual(initial["source"], "diagnostic")
        self.assertEqual(initial["run_id"], first["run_id"])
        self.assertEqual(initial["supporting_values"]["fresh_sensor_count"], 8)
        self.assertIsNone(initial["supporting_values"]["proposal_lag_ticks"])
        self.assertEqual(aged["supporting_values"]["fresh_sensor_count"], 0)
        self.assertIn("STALE_SENSOR_EVIDENCE", aged["tags"])

    def test_half_hz_scales_controller_age_but_keeps_the_reported_age_and_tick(self):
        row = frame(offset=2.25, received=2.25)
        for quality in row["sensor_snapshot"]["quality"].values():
            quality["age_seconds"] = 1
        [record] = replay([json.dumps(row)], proposals=[("rack5-alarm", 1)], simulation_tick_hz=0.5)
        values = record["diagnostic_proposals"][0]["supporting_values"]
        channel = values["channels"]["rack5-top-oxygen"]
        self.assertEqual(values["max_sample_age_seconds"], 4)
        self.assertEqual(channel["reported_age_seconds"], 1)
        self.assertEqual(channel["age_seconds"], 2)
        self.assertEqual(channel["state"], "fresh")

    def test_paused_repoll_cannot_renew_a_sensor_tick(self):
        rows = [frame(), frame(offset=4, received=4)]
        _, after = replay(map(json.dumps, rows), proposals=[("rack5-alarm", 1)], simulation_tick_hz=0)
        card = after["diagnostic_proposals"][0]
        self.assertTrue(card["block"])
        self.assertEqual(card["supporting_values"]["fresh_sensor_count"], 0)

    def test_restarts_state_and_marks_changes_at_run_boundary(self):
        rows = [frame(), frame(offset=2.3, received=2.2), frame(run="demo-b")]
        first, second, third = replay(map(json.dumps, rows))

        self.assertEqual([item["run_reset"] for item in (first, second, third)], [True, False, True])
        self.assertEqual([item["run_id"] for item in (first, second, third)], ["demo-a", "demo-a", "demo-b"])
        self.assertEqual(second["changes"]["proposal_review"],
                         {"previous": "checkable", "current": "unverifiable"})
        self.assertIsNone(third["changes"]["p_occ"]["previous"])
        self.assertEqual(first["assessment"]["p_occ"], third["assessment"]["p_occ"])

    def test_restores_module_clocks_before_yield_to_caller(self):
        modules = (interlock, occupancy_risk, risk_estimator)
        original = [module.monotonic for module in modules]
        replayed = replay([json.dumps(frame()), json.dumps(frame(offset=0.2))])
        next(replayed)
        self.assertEqual([module.monotonic for module in modules], original)
        replayed.close()

    def test_missing_actuators_are_not_reported_as_effective(self):
        missing = frame()
        missing["actuator_snapshot"] = {"details": {}}
        missing["actuator_received_offset_s"] = None
        result, = replay([json.dumps(missing)])

        self.assertIsNone(result["actuator_received_offset_s"])
        self.assertEqual(result["assessment"]["egress_status"], "unconfirmed")

    def test_rejects_future_receipt_and_regressing_relative_time(self):
        with self.assertRaisesRegex(ReplayInputError, "Line 1.*sensor_received_offset_s"):
            list(replay([json.dumps(frame(received=1.0))]))
        with self.assertRaisesRegex(ReplayInputError, "Line 2.*must not regress"):
            list(replay(map(json.dumps, (frame(offset=2.0), frame(offset=1.0)))))

    def test_cli_reports_truncated_line_and_keeps_valid_jsonl_prefix(self):
        with TemporaryDirectory() as directory:
            input_path = Path(directory) / "input.jsonl"
            input_path.write_text(json.dumps(frame()) + '\n{"cut":', encoding="utf-8")
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = main([str(input_path), "--proposal", "rack5-alarm=1"])

        self.assertEqual(code, 2)
        self.assertIn("Line 2: Invalid or truncated JSON", stderr.getvalue())
        self.assertEqual(len(stdout.getvalue().splitlines()), 1)
        self.assertEqual(json.loads(stdout.getvalue())["diagnostic_proposals"][0]["source"], "diagnostic")


if __name__ == "__main__":
    unittest.main()
