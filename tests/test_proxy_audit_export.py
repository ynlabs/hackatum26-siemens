"""Offline evidence export tests; no simulator or Agent process is used."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts.export_proxy_audit import export_audit, main as export_main
from scripts import run_dynamic_suite as suite


class ProxyAuditExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source, self.output = self.root / "audit.jsonl", self.root / "export.jsonl"

    def event(self, event, request="r1", episode=None, process="p1"):
        record = {"schema_version": 1, "process_id": process, "request_id": request, "event": event}
        if episode is not None:
            record["episode_id"] = episode
        return record

    def diagnostic(self, episode="e1", event_id="d1", process="p1"):
        return {**self.event("automatic_response_state", request=None,
                             episode=episode, process=process),
                "event_id": event_id, "assessment_id": "a1", "source": "automatic",
                "rack_id": 2, "state": {"isolation": "unconfirmed"},
                "proposals": [{"name": "rack2-power_breaker", "reason": "already_commanded"}],
                "cause": "periodic"}

    def write(self, events, suffix=b""):
        self.source.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in events) + suffix)

    def read_export(self):
        return [json.loads(line) for line in self.output.read_text().splitlines()]

    def test_complete_request_uses_explicit_episode_not_time(self):
        linked = [self.event("request_received"), self.event("b_review", episode="e1"),
                  self.event("proxy_command")]
        unlinked = [self.event("request_received", request="r2"),
                    self.event("b_review", request="r2", episode="e2"),
                    self.event("proxy_command", request="r2")]
        self.write([*linked, *unlinked])
        metadata = export_audit(self.source, self.output, "e1")
        self.assertEqual(self.read_export(), linked)
        self.assertEqual(metadata["proxy_audit_status"], "exported")
        self.assertEqual(metadata["proxy_audit_request_count"], 1)
        self.assertEqual(metadata["proxy_audit_diagnostic_count"], 0)
        self.assertIn("not established", metadata["proxy_audit_note"])

    def test_diagnostics_match_episode_directly_and_preserve_interleaved_order(self):
        linked = [self.event("request_received"), self.diagnostic(event_id="d1"),
                  self.event("b_review", episode="e1"), self.diagnostic(event_id="d3"),
                  self.event("proxy_command")]
        self.write([linked[0], self.diagnostic(episode="e2", event_id="d2"),
                    *linked[1:3], self.event("b_review", request="r2", episode="e2"),
                    *linked[3:], self.diagnostic(episode="e2", event_id="d4", process="p2")])
        metadata = export_audit(self.source, self.output, "e1")
        self.assertEqual(self.read_export(), linked)
        self.assertEqual(metadata["proxy_audit_status"], "exported")
        self.assertEqual(metadata["proxy_audit_event_count"], 5)
        self.assertEqual(metadata["proxy_audit_request_count"], 1)
        self.assertEqual(metadata["proxy_audit_diagnostic_count"], 2)
        self.assertEqual(metadata["proxy_audit_incomplete_request_count"], 0)

    def test_diagnostics_do_not_complete_an_incomplete_request(self):
        records = [self.diagnostic(), self.event("b_review", episode="e1")]
        self.write(records)
        metadata = export_audit(self.source, self.output, "e1")
        self.assertEqual(self.read_export(), records)
        self.assertEqual(metadata["proxy_audit_status"], "partial")
        self.assertEqual(metadata["proxy_audit_request_count"], 1)
        self.assertEqual(metadata["proxy_audit_diagnostic_count"], 1)
        self.assertEqual(metadata["proxy_audit_incomplete_request_count"], 1)

    def test_diagnostics_only_are_observations_not_incomplete_device_requests(self):
        diagnostic = self.diagnostic()
        self.write([self.diagnostic(episode="e2", event_id="d2"), diagnostic])
        metadata = export_audit(self.source, self.output, "e1")
        self.assertEqual(self.read_export(), [diagnostic])
        self.assertEqual(metadata["proxy_audit_status"], "diagnostics_only")
        self.assertEqual(metadata["proxy_audit_event_count"], 1)
        self.assertEqual(metadata["proxy_audit_request_count"], 0)
        self.assertEqual(metadata["proxy_audit_diagnostic_count"], 1)
        self.assertEqual(metadata["proxy_audit_incomplete_request_count"], 0)
        self.assertEqual(metadata["proxy_audit_warnings"], [])
        self.assertIn("no device requests", metadata["proxy_audit_note"])

    def test_diagnostics_only_cli_succeeds(self):
        self.write([self.diagnostic()])
        with patch("sys.argv", ["export_proxy_audit", "--input", str(self.source),
                                "--output", str(self.output), "--episode-id", "e1"]), \
                patch("builtins.print"):
            self.assertEqual(export_main(), 0)
        metadata = json.loads(self.output.with_suffix(".metadata.json").read_text())
        self.assertEqual(metadata["proxy_audit_status"], "diagnostics_only")
        self.assertEqual(metadata["proxy_audit_diagnostic_count"], 1)

    def test_diagnostics_with_malformed_or_trailing_records_remain_partial(self):
        for suffix in (b"not-json\n", b'{"event":"automatic_response_state"'):
            with self.subTest(suffix=suffix):
                diagnostic = self.diagnostic()
                self.write([diagnostic], suffix=suffix)
                with patch("sys.argv", ["export_proxy_audit", "--input", str(self.source),
                                        "--output", str(self.output), "--episode-id", "e1"]), \
                        patch("builtins.print"):
                    self.assertEqual(export_main(), 2)
                metadata = json.loads(self.output.with_suffix(".metadata.json").read_text())
                self.assertEqual(self.read_export(), [diagnostic])
                self.assertEqual(metadata["proxy_audit_status"], "partial")
                self.assertEqual(metadata["proxy_audit_diagnostic_count"], 1)
                self.assertEqual(metadata["proxy_audit_request_count"], 0)
                self.assertEqual(metadata["proxy_audit_incomplete_request_count"], 0)
                self.assertTrue(metadata["proxy_audit_warnings"])

    def test_malformed_diagnostic_envelopes_do_not_bypass_validation(self):
        malformed = []
        for field in ("schema_version", "process_id", "event_id", "request_id", "event",
                      "assessment_id", "episode_id", "source"):
            record = self.diagnostic()
            del record[field]
            malformed.append(record)
        for field, value in (("schema_version", True), ("schema_version", 2),
                             ("process_id", ""), ("event_id", ""), ("assessment_id", 2),
                             ("episode_id", ""), ("source", "agent"),
                             ("request_id", "r1"), ("request_id", ""),
                             ("event", "unknown_diagnostic"), ("event", "b_review")):
            malformed.append({**self.diagnostic(), field: value})
        linked = [self.event("request_received"), self.event("b_review", episode="e1"),
                  self.event("proxy_command")]
        self.write([*linked, *malformed])
        metadata = export_audit(self.source, self.output, "e1")
        self.assertEqual(self.read_export(), linked)
        self.assertEqual(metadata["proxy_audit_status"], "partial")
        self.assertEqual(metadata["proxy_audit_request_count"], 1)
        self.assertEqual(metadata["proxy_audit_diagnostic_count"], 0)
        self.assertEqual(metadata["proxy_audit_incomplete_request_count"], 0)
        self.assertIn(f"Skipped {len(malformed)} malformed or unsupported records.",
                      metadata["proxy_audit_warnings"])

    def test_process_id_prevents_same_request_id_from_other_process_matching(self):
        selected = self.event("b_review", episode="e1")
        self.write([selected, self.event("b_review", episode="e2", process="p2")])
        metadata = export_audit(self.source, self.output, "e1")
        self.assertEqual(self.read_export(), [selected])
        self.assertEqual(metadata["proxy_audit_incomplete_request_count"], 1)
        self.assertEqual(metadata["proxy_audit_status"], "partial")

    def test_partial_trailing_line_is_skipped_not_repaired(self):
        self.write([self.event("request_received"), self.event("b_review", episode="e1")],
                   suffix=b'{"schema_version":1,"event":"proxy_command"')
        metadata = export_audit(self.source, self.output, "e1")
        self.assertEqual(len(self.read_export()), 2)
        self.assertEqual(metadata["proxy_audit_status"], "partial")
        self.assertTrue(any("Trailing" in warning for warning in metadata["proxy_audit_warnings"]))

    def test_malformed_record_warns_even_when_matching_trace_has_final(self):
        self.write([self.event("request_received"), self.event("b_review", episode="e1"),
                    self.event("proxy_command")], suffix=b'not-json\n')
        metadata = export_audit(self.source, self.output, "e1")
        self.assertEqual(metadata["proxy_audit_status"], "partial")
        self.assertEqual(metadata["proxy_audit_event_count"], 3)

    def test_request_crossing_episode_retains_whole_trace_and_warns(self):
        records = [self.event("request_received"), self.event("b_review", episode="e1"),
                   self.event("c_allow", episode="e2"), self.event("proxy_command")]
        self.write(records)
        metadata = export_audit(self.source, self.output, "e1")
        self.assertEqual(self.read_export(), records)
        self.assertEqual(metadata["proxy_audit_status"], "partial")

    def test_missing_and_unmatched_are_not_reported_as_complete(self):
        metadata = export_audit(self.source, self.output, "e1")
        self.assertEqual(metadata["proxy_audit_status"], "missing")
        self.assertEqual(metadata["proxy_audit_diagnostic_count"], 0)
        self.assertEqual(self.read_export(), [])
        self.write([self.event("b_review", episode="e2")])
        metadata = export_audit(self.source, self.output, "e1")
        self.assertEqual(metadata["proxy_audit_status"], "no_matching_requests")
        self.assertEqual(self.read_export(), [])

    def test_unknown_episode_does_not_match_unlabelled_events(self):
        self.write([self.event("request_received"), self.event("proxy_command")])
        metadata = export_audit(self.source, self.output, None)
        self.assertEqual(metadata["proxy_audit_status"], "episode_unknown")
        self.assertEqual(metadata["proxy_audit_diagnostic_count"], 0)
        self.assertEqual(self.read_export(), [])

    def test_source_cannot_be_overwritten(self):
        self.write([self.event("b_review", episode="e1")])
        original = self.source.read_bytes()
        with self.assertRaises(ValueError):
            export_audit(self.source, self.source, "e1")
        self.assertEqual(self.source.read_bytes(), original)

    def test_export_failure_does_not_discard_score_or_completed_status(self):
        """Exercise run_case finally with canned API responses and no subprocess."""
        episode = {"episode_id": "e1", "scenario": "normal", "seed": 42,
                   "duration_ticks": 600}
        finished = {**episode, "status": "finished"}
        result = {**finished, "score": {metric: 12 for metric in suite.METRICS}}
        responses = [{"status": "idle"}, {**episode, "status": "running"},
                     finished, result, finished]
        process = SimpleNamespace(pid=1)
        with patch.object(suite, "api", side_effect=responses), \
                patch.object(suite, "assert_no_other_agent"), \
                patch.object(suite.subprocess, "Popen", return_value=process), \
                patch.object(suite, "stop_agent"), \
                patch.object(suite, "export_audit", side_effect=OSError("disk unavailable")), \
                patch("builtins.print"):
            row = suite.run_case(None, "http://invalid", self.root / "case", "normal", 42, 600,
                                 {"AGENT_TOKEN": "test-token"}, 1, audit_source=self.source)
        self.assertEqual(row["status"], "finished")
        self.assertEqual(row["safety_score"], 12)
        self.assertEqual(row["proxy_audit_status"], "error")
        saved = json.loads((self.root / "case" / "run_metadata.json").read_text())
        self.assertEqual(saved["safety_score"], 12)
        self.assertTrue((self.root / "case" / "result.json").exists())


if __name__ == "__main__":
    unittest.main()
