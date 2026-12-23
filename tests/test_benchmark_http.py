"""Exercise accounting and safety gates without a live Controller or timing assertions."""
from collections import Counter
from copy import deepcopy
import json
import unittest
from unittest.mock import patch

from scripts import benchmark_http as bench
from scripts.benchmark_http import Sample, checks, classify, proposal, summarize
from scripts.compare_http import RESULTS, busy_rate, paired, rollup


class HttpLoadTests(unittest.TestCase):
    def test_comparison_requires_matching_driver_and_request_mix(self):
        baseline = json.loads((RESULTS / "HTTP_LOAD.json").read_text())
        after = json.loads((RESULTS / "HTTP_LOAD_P03.json").read_text())
        pairs = paired(baseline, after)
        self.assertEqual(len(pairs), 18)
        self.assertEqual(rollup(baseline)["requests"], rollup(after)["requests"])
        self.assertEqual(busy_rate(pairs[0][2]), "-")
        mixed = next(x for x in pairs if x[:2] == ("mixed", 8))
        self.assertEqual(busy_rate(mixed[2]), "77.8%")
        changed = deepcopy(after)
        changed["sha256"]["scripts/load_stack.py"] = "different"
        with self.assertRaises(ValueError):
            paired(baseline, changed)
        after["groups"][0]["runs"][0]["proxy_limit"] = 1
        with self.assertRaises(ValueError):
            paired(baseline, after)

    def test_recorded_matrix_reconciles_without_machine_dependent_thresholds(self):
        for name in ("HTTP_LOAD.json", "HTTP_LOAD_P03.json"):
            with self.subTest(name=name):
                self.check_report(json.loads((RESULTS / name).read_text()))

    def check_report(self, report):
        self.assertFalse(report["quick"])
        cases = {(x["profile"], x["workers"]): x for x in report["groups"]}
        self.assertEqual(len(cases), len(report["groups"]))
        for profile, workers, size, repeats in bench.matrix(False, []):
            with self.subTest(profile=profile, workers=workers):
                group = cases.pop((profile, workers))
                total, runs = group["total"], group["runs"]
                self.assertEqual(len(runs), repeats)
                self.assertEqual(total["n"], size * repeats)
                for key in ("http", "outcomes"):
                    self.assertEqual(sum((Counter(r[key]) for r in runs), Counter()), total[key])
                    self.assertEqual(sum(total[key].values()), total["n"])
                self.assertEqual(sum(r["controller_posts"] for r in runs), total["controller_posts"])
                self.assertAlmostEqual(total["rps"], total["n"] / sum(r["seconds"] for r in runs), delta=.02)
                for r in runs:
                    self.assertEqual(r["n"], size)
                    health = {int(code): n for code, n in r["health"].items()}
                    self.assertEqual(r["checks"], checks(profile, dict(r, health=health)))
        self.assertFalse(cases)

    def test_mix_is_deterministic_with_all_ten_racks(self):
        plan = [proposal("mixed", i) for i in range(500)]
        self.assertEqual(Counter(v for v, _ in plan), {"GET": 400, "POST": 100})
        self.assertEqual(len({p for v, p in plan if v == "POST"}), 10)
        self.assertEqual(len({p for v, p in plan if v == "GET"}), 10)
        self.assertTrue(all(path.startswith("/actuator/rack") and path.endswith("-alarm/command")
                            for v, path in plan if v == "POST"))

    def test_paced_stays_within_default_quota(self):
        plan = Counter(proposal("paced", i)[0] for i in range(120))
        self.assertEqual(plan, {"GET": 90, "POST": 30})
        self.assertEqual(proposal("outage", 0), ("GET", "/actuators"))

    def test_200_is_not_necessarily_an_execution(self):
        for status in ("applied", "already_commanded", "delivery_unknown"):
            self.assertEqual(classify("POST", 200, {"status": status}), status)
        self.assertEqual(classify("POST", 200, {"status": "blocked", "reason": bench.BUSY}), "busy")
        self.assertEqual(classify("POST", 200, {"status": "blocked", "reason": "B_VETO"}), "blocked/B_VETO")
        self.assertEqual(classify("GET", 429, None), "http_429")
        self.assertEqual(classify("GET", 200, {"readings": {}}), "invalid_body")
        self.assertEqual(classify("POST", 200, {"status": "applied", "audit_warning": "failed"}),
                         "persistence_warning")

    def test_transport_timeout_and_busy_have_different_denominators(self):
        rows = [Sample("GET", 200, "read", 1), Sample("POST", 200, "busy", 2),
                Sample("POST", 200, "already_commanded", 3), Sample("GET", 429, "http_429", 4),
                Sample("POST", 0, "timeout", 5000), Sample("GET", 502, "http_502", 6)]
        result = summarize(rows, 2)
        self.assertEqual((result["errors"], result["rps"], result["accepted_rps"]), (2, 3, 1))
        self.assertEqual(result["accepted_ms"]["p99"], 3)
        self.assertEqual(result["ms"]["p99"], 5000)

    def test_pool_raw_samples_and_wall_time_instead_of_averaging_percentiles(self):
        slow = [Sample("GET", 200, "read", 80)] * 100
        fast = [Sample("GET", 200, "read", 1)] * 100
        trials = [(rows, t, dict(summarize(rows, t), controller_posts=0)) for rows, t in ((slow, 4), (fast, 1))]
        with patch.object(bench, "trial", side_effect=trials), patch("builtins.print"):
            result = bench.group("read", 1, 100, 2)["total"]
        self.assertEqual(result["rps"], 40)
        self.assertEqual(result["ms"], {"p50": 1, "p95": 80, "p99": 80})
        self.assertEqual(result["applied_ms"], {})

    def test_no_write_allowed_during_outage_even_if_transport_succeeds(self):
        run = dict(errors=0, controller_posts=0, health={503: 3}, post_recovery_probe="applied",
                   n=50, outcomes={"read": 40, "busy": 1, "blocked/OBSERVATION_UNAVAILABLE:ValueError": 9})
        self.assertTrue(all(checks("outage", run).values()))
        run["controller_posts"] = 1
        self.assertFalse(checks("outage", run)["safe_degradation"])
        run["post_recovery_probe"] = "busy"
        self.assertFalse(checks("outage", run)["recovered_write"])

    def test_quota_rejections_are_expected_only_in_default_burst(self):
        run = dict(errors=0, controller_posts=0, health={200: 5}, post_quota_probe="applied",
                   n=240, proxy_limit=120, outcomes={"read": 120, "http_429": 120})
        self.assertTrue(all(checks("quota", run).values()))
        self.assertFalse(checks("read", run)["no_throttling"])
        run["health"][503] = 1
        self.assertFalse(checks("quota", run)["expected_readiness"])

    def test_each_client_disables_environment_proxy_and_redirects(self):
        with bench.client("temporary") as session, patch.object(session, "request") as request:
            request.side_effect = bench.requests.Timeout
            sample = bench.send(session, "http://127.0.0.1:12345", proposal("read", 0))
            self.assertFalse(session.trust_env)
            self.assertFalse(request.call_args.kwargs["allow_redirects"])
            self.assertEqual(request.call_count, 1)
            self.assertEqual((sample.code, sample.outcome), (0, "timeout"))
