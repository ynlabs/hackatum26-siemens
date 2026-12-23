"""Use throwaway role files only. No contact with a live Siemens deployment."""
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from proxy_settings import Settings, local_endpoints
from scripts import setup_local_roles as setup
from scripts.check_isolation import loopback_only
from scripts.run_dynamic_suite import agent_environment


class LocalSecurityTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.paths = [Path(temp.name) / name for name in ("proxy", "agent", "controller")]
        self.proxy, self.agent, self.plant = self.paths
        self.proxy.write_text("CONTROLLER_AUTH_TOKEN=example-controller-key\nPROXY_PORT=8181\n")
        self.plant.write_text("CONTROLLER_AUTH_TOKEN=example-controller-key\n")
        self.agent.write_text("# preserve\nAGENT_TOKEN=example-controller-key\nOLLAMA_MODEL=hermes\n")
        stop = patch.object(setup, "require_stopped")
        self.stopped = stop.start()
        self.addCleanup(stop.stop)

    def test_missing_and_shared_roles_fail_before_serve(self):
        for env in ({}, {"PROXY_AGENT_TOKEN": "agent"},
                    {"PROXY_AGENT_TOKEN": "ops", "PROXY_OPERATOR_TOKEN": "ops"}):
            with self.assertRaises(ValueError):
                Settings.from_env(dict(CONTROLLER_AUTH_TOKEN="example-key", **env))

    def test_reject_external_and_ambiguous_destinations(self):
        for url in ("http://192.0.2.1:6060", "http://127.0.0.1:8081", "http://127.0.0.1:6060/path",
                    "http://test@localhost:6060", "http://localhost:6060?x=1", "http://localhost:0"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                local_endpoints({"CONTROLLER_URL": url})
        for changes in (dict(PROXY_HOST="0.0.0.0"), dict(PROXY_HOST="::"), dict(PROXY_PORT="65536")):
            with self.assertRaises(ValueError):
                local_endpoints(changes)
        self.assertEqual(local_endpoints(dict(CONTROLLER_URL="http://localhost:6060/")),
                         ("http://127.0.0.1:6060", "http://127.0.0.1:8081"))

    def test_migration_private_idempotent_and_preserves_settings(self):
        self.assertEqual(setup.provision(*self.paths), 3)
        self.assertEqual(setup.provision(*self.paths), 0)
        config, agent, plant = [setup.parse(p.read_text()) for p in self.paths]
        self.assertEqual(plant["CONTROLLER_HOST"], "127.0.0.1")
        self.assertEqual(plant["DASHBOARD_HOST"], "127.0.0.1")
        self.assertEqual(plant["DASHBOARD_PORT"], "8000")
        self.assertEqual(config["CONTROLLER_AUTH_TOKEN"], plant["CONTROLLER_AUTH_TOKEN"])
        self.assertEqual(agent["AGENT_BASE_URL"], "http://127.0.0.1:8181")
        self.assertEqual(agent["AGENT_TOKEN"], config["PROXY_AGENT_TOKEN"])
        self.assertIn("# preserve", self.agent.read_text())
        self.assertNotIn("example-controller-key", self.agent.read_text())
        self.assertTrue(all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in self.paths))
        Settings.from_env(config)

    def test_dashboard_address_cannot_expose_plant_or_share_control_socket(self):
        baseline = self.plant.read_text()
        for extra in ("DASHBOARD_HOST=0.0.0.0", "DASHBOARD_HOST=192.0.2.1",
                      "DASHBOARD_PORT=65536", "DASHBOARD_PORT=8181"):
            self.plant.write_text(baseline + extra + "\n")
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                setup.provision(*self.paths)
            self.assertEqual(self.plant.read_text(), baseline + extra + "\n")

    def test_dashboard_is_optional_but_must_be_loopback_when_running(self):
        endpoint = setup.dashboard_endpoint({"DASHBOARD_HOST": "127.1.0.0"})
        with patch("scripts.check_isolation.subprocess.run") as run:
            result = run.return_value
            result.stdout, result.stderr, result.returncode = "", "", 1
            self.assertIsNone(loopback_only(endpoint, optional=True))
            result.stderr = "lsof failed"
            self.assertIs(loopback_only(endpoint, optional=True), False)
            result.stderr, result.returncode = "", 0
            result.stdout = "n127.1.0.0:8000\n"
            self.assertTrue(loopback_only(endpoint, optional=True))
            result.stdout += "n*:8000\n"
            self.assertIs(loopback_only(endpoint, optional=True), False)

    def test_rotate_only_with_services_stopped(self):
        setup.provision(*self.paths)
        before = [p.read_bytes() for p in self.paths]
        self.stopped.side_effect = ValueError("running")
        with self.assertRaises(ValueError):
            setup.provision(*self.paths, rotate=True)
        self.assertEqual(before, [p.read_bytes() for p in self.paths])
        self.stopped.side_effect = None
        setup.provision(*self.paths, rotate=True)
        self.stopped.assert_any_call("http://127.0.0.1:8000")
        self.assertNotIn("example-controller-key", self.proxy.read_text())
        self.assertEqual(before[1], self.agent.read_bytes())
        self.assertEqual(setup.parse(self.proxy.read_text())["CONTROLLER_AUTH_TOKEN"],
                         setup.parse(self.plant.read_text())["CONTROLLER_AUTH_TOKEN"])

    def test_failed_migration_rolls_back(self):
        original = [p.read_bytes() for p in self.paths]
        replace = setup.replace_private

        def fail_second(path, data):
            if path == self.agent:
                raise OSError("disk full")
            replace(path, data)

        with patch.object(setup, "replace_private", side_effect=fail_second), self.assertRaises(OSError):
            setup.provision(*self.paths)
        self.assertEqual(original, [p.read_bytes() for p in self.paths])

    def test_no_privileged_parent_settings_in_hermes(self):
        setup.provision(*self.paths)
        config, agent = [setup.parse(p.read_text()) for p in self.paths[:2]]
        parent = dict(config, CONTROLLER_AUTH_TOKEN_FILE="/private", HTTP_PROXY="http://example.invalid",
                      AUTH_TOKEN="unrelated", PROXY_OPERATOR_TOKEN_FILE="/op", PYTHONPATH="/extras")
        with patch.dict(os.environ, parent, clear=True):
            env = agent_environment(config, agent)
        self.assertTrue(env.keys().isdisjoint(parent))
        self.assertEqual(env["OLLAMA_MODEL"], "hermes")
        self.assertEqual(env["AGENT_TOKEN"], config["PROXY_AGENT_TOKEN"])
        for bad in (dict(AGENT_TOKEN="example-controller-key"), dict(AGENT_TOKEN_FILE="test"),
                    dict(AGENT_BASE_URL="http://127.0.0.1:6060")):
            with self.assertRaises(ValueError):
                agent_environment(config, {**agent, **bad})

    def test_wildcard_or_unknown_listener_cannot_pass(self):
        with patch("scripts.check_isolation.subprocess.run") as run:
            run.return_value.returncode = 0
            for binding in ("", "n*:6060", "n127.0.0.1:6060\nn[::]:6060"):
                run.return_value.stdout = binding
                self.assertFalse(loopback_only("http://127.0.0.1:6060"))
            run.return_value.stdout = "p42\nf3\nn127.0.0.1:6060\n"
            self.assertTrue(loopback_only("http://127.0.0.1:6060"))
