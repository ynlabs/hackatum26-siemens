"""Offline lifecycle tests; never start Hermes or contact a running simulator."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import requests

from scripts import run_dynamic_suite as suite

CHECK_EXISTING_AGENT = suite.assert_no_other_agent


class Response:
    status_code = 200

    def __init__(self, data):
        self.data = data

    def json(self):
        return dict(self.data)


class Controller:
    def __init__(self, events):
        self.events = events
        self.current = {"status": "idle"}
        self.runs = 0
        self.polls = 0
        self.posts = []
        self.timeout_start = False
        self.replace_episode = False
        self.wrong_result = False
        self.missing_score = False
        self.finish_after = 2

    def request(self, method, url, json=None, **kwargs):
        path = url.split("http://fake/")[1]
        if method == "POST":
            self.posts.append(path)
        if method == "POST" and path == "run/start":
            self.runs += 1
            self.polls = 0
            self.current = {**json, "episode_id": f"episode-{self.runs}", "status": "running",
                            "ticks_elapsed": 0, "ticks_remaining": json["duration_ticks"]}
            self.events.append("start")
            if self.timeout_start:
                raise requests.Timeout("response lost after start")
        elif method == "GET" and path == "run/status":
            if self.current["status"] == "running":
                self.polls += 1
                if self.replace_episode:
                    self.current = {**self.current, "episode_id": "other-episode", "label": "other-label"}
                elif self.polls >= self.finish_after:
                    self.current.update(status="finished", ticks_elapsed=600, ticks_remaining=0)
            return Response(self.current)
        elif method == "GET" and path == "run/result":
            result = {**self.current, "score": {k: 0 for k in suite.METRICS}}
            if self.wrong_result:
                result["episode_id"] = "wrong-result"
            if self.missing_score:
                result["score"].pop("asset_score")
            return Response(result)
        elif method == "POST" and path == "run/stop":
            self.current["status"] = "stopped"
            self.events.append("stop-episode")
        else:
            raise AssertionError((method, path))
        return Response(self.current)


class Agent:
    pid = 12345

    def __init__(self, events):
        self.events = events
        self.alive = True
        self.events.append("launch")

    def poll(self):
        return None if self.alive else -15

    def terminate(self):
        self.alive = False
        self.events.append("stop-agent")

    def wait(self, timeout):
        return -15


class DynamicSuiteTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix="dynamic-suite-tests-")
        self.addCleanup(self.temp.cleanup)
        self.events = []
        self.controller = Controller(self.events)
        self.path = Path(self.temp.name)
        self.env = {"AGENT_TOKEN": "test-token", "AGENT_BASE_URL": "http://proxy"}
        for target, options in (
            ("builtins.print", {}),
            ("scripts.run_dynamic_suite.assert_no_other_agent", {}),
            ("scripts.run_dynamic_suite.time.sleep", {}),
            ("scripts.run_dynamic_suite.subprocess.Popen", {"side_effect": lambda *a, **kw: Agent(self.events)}),
        ):
            patcher = patch(target, **options)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_case(self, name="one"):
        return suite.run_case(self.controller, "http://fake", self.path / name,
                              "early_fire", 42, 600, self.env, 1)

    def test_rounds_stop_previous_agent_before_next_start(self):
        first = self.run_case()
        second = self.run_case("two")
        self.assertEqual(self.events, ["start", "launch", "stop-agent", "start", "launch", "stop-agent"])
        self.assertNotEqual(first["episode_id"], second["episode_id"])
        self.assertEqual(first["status"], "finished")
        self.assertIn("Fewer than 2", first["coverage_note"])
        self.assertTrue((self.path / "one/result.json").exists())
        self.assertTrue((self.path / "two/result.json").exists())

    def test_start_timeout_is_not_retried_and_owned_episode_is_stopped(self):
        self.controller.timeout_start = True
        with self.assertRaises(requests.Timeout):
            self.run_case()
        self.assertEqual(self.controller.posts, ["run/start", "run/stop"])
        self.assertNotIn("launch", self.events)
        self.assertTrue((self.path / "one/result.json").exists())

    def test_external_replacement_does_not_stop_other_episode(self):
        self.controller.replace_episode = True
        with self.assertRaisesRegex(RuntimeError, "replaced externally"):
            self.run_case()
        self.assertEqual(self.controller.posts, ["run/start"])
        self.assertIn("stop-agent", self.events)
        self.assertFalse((self.path / "one/result.json").exists())

    def test_mismatched_result_is_not_saved(self):
        self.controller.wrong_result = True
        with self.assertRaisesRegex(RuntimeError, "episode_id"):
            self.run_case()
        self.assertFalse((self.path / "one/result.json").exists())
        self.assertIn("stop-agent", self.events)

    def test_missing_score_is_not_treated_as_zero(self):
        self.controller.missing_score = True
        with self.assertRaisesRegex(RuntimeError, "missing score fields"):
            self.run_case()
        self.assertFalse((self.path / "one/result.json").exists())

    def test_interrupt_stops_owned_agent_and_round(self):
        self.controller.finish_after = 999
        with patch("scripts.run_dynamic_suite.time.sleep", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_case()
        self.assertIn("stop-agent", self.events)
        self.assertIn("stop-episode", self.events)
        self.assertTrue((self.path / "one/result.json").exists())
        self.assertTrue((self.path / "one/run_metadata.json").exists())

    def test_refuses_to_replace_a_running_episode(self):
        self.controller.current = {"status": "running", "episode_id": "existing", "duration_ticks": 600}
        with self.assertRaisesRegex(RuntimeError, "already running"):
            self.run_case()
        self.assertEqual(self.controller.posts, [])
        self.assertNotIn("launch", self.events)

    def test_detects_existing_agent_with_spaces_in_python_path(self):
        process_list = SimpleNamespace(stdout="123 /Users/example/HackaTUM 2026/.venv/bin/python hermes_agent.py\n")
        with patch("scripts.run_dynamic_suite.subprocess.run", return_value=process_list):
            with self.assertRaisesRegex(RuntimeError, "Hermes Agent is already running"):
                CHECK_EXISTING_AGENT()

    def test_process_check_allows_only_runner_and_proxy(self):
        process_list = SimpleNamespace(stdout="123 python scripts/run_dynamic_suite.py --run\n456 python proxy_app.py\n")
        with patch("scripts.run_dynamic_suite.subprocess.run", return_value=process_list):
            CHECK_EXISTING_AGENT()
