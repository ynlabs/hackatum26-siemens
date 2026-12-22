import json
import unittest

from scripts.summarize_request_latency import nearest_rank, summarize


def row(name, stamp=0, request="r1", process="p1", source="agent"):
    return json.dumps({"schema_version": 1, "process_id": process, "request_id": request,
                       "event": name, "source": source, "monotonic_at": stamp})


class RequestLatencyTests(unittest.TestCase):
    def test_interleaved_processes_and_sources_have_independent_durations(self):
        samples, *counts = summarize([
            row("request_received", 2),
            row("request_received", 5, process="p2", source="automatic"),
            row("proxy_command", 5.25, process="p2", source="automatic"),
            row("proxy_command", 2.5),
        ])
        self.assertEqual(samples, {"agent": [500], "automatic": [250]})
        self.assertEqual(counts, [0, 0, 0, 0])

    def test_partial_requests_malformed_rows_and_diagnostics_are_distinct(self):
        samples, incomplete, invalid, malformed, diagnostics = summarize([
            row("b_review"), row("proxy_command", request="r2"),
            row("request_received", request=None), "not json", b"\xff", "null", "",
            row("automatic_response_state", request=None, source="automatic"),
            row("automatic_response_state", request="unexpected", source="automatic"),
        ])
        self.assertEqual(samples, {"agent": [], "automatic": []})
        self.assertEqual((incomplete, invalid, malformed, diagnostics), (2, 0, 5, 1))

    def test_invalid_or_duplicate_endpoints_exclude_the_whole_request(self):
        for endpoints in (
            [row("proxy_command", 6), row("request_received", 5)],
            [row("proxy_command", 4)],
            [row("proxy_command", True)],
            [row("proxy_command", float("nan"))],
            [row("proxy_command", 6, source="automatic")],
            [row("proxy_command", 6, source="unknown")],
        ):
            with self.subTest(endpoints=endpoints):
                samples, incomplete, invalid, *_ = summarize([row("request_received", 5), *endpoints])
                self.assertEqual(samples, {"agent": [], "automatic": []})
                self.assertEqual((incomplete, invalid), (0, 1))

    def test_nearest_rank_for_small_samples(self):
        self.assertEqual(nearest_rank([12], 95), 12)
        self.assertEqual(nearest_rank([1, 2, 3, 4], 50), 2)
        self.assertEqual(nearest_rank(list(range(1, 21)), 95), 19)


if __name__ == "__main__":
    unittest.main()
