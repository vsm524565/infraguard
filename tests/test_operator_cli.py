"""infraguard-operator CLI against the operator API (step 2, read-only).

The CLI's --json output is exactly the API's answer (parity); the
readable output shows the same facts; exit statuses are as documented.
"""

import contextlib
import io
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "master"))
sys.path.insert(0, str(ROOT / "tests"))

import infraguard_operator as cli  # noqa: E402
import operator_fixtures as fx  # noqa: E402
from test_operator_api import ApiTestCase  # noqa: E402


class CliTests(ApiTestCase):

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["infraguard-operator", "--socket", self.socket_path, *args])
        return code, out.getvalue(), err.getvalue()

    def test_json_output_equals_the_api(self):
        cases = [
            (["agents"], "/api/v1/operator/agents"),
            (["agents", "--limit", "2"], "/api/v1/operator/agents?limit=2"),
            (["agent", fx.ONLINE, "--changes", "2"], f"/api/v1/operator/agents/{fx.ONLINE}?changes=2"),
            (["incidents"], "/api/v1/operator/incidents"),
            (["incidents", "--condition", "all"], "/api/v1/operator/incidents?condition=all"),
            (["incident", fx.INCIDENT_DISK], f"/api/v1/operator/incidents/{fx.INCIDENT_DISK}"),
        ]
        for args, target in cases:
            with self.subTest(args=args):
                code, out, _ = self.run_cli(*args, "--json")
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out), self.get(target)[1])

    def test_readable_agents(self):
        code, out, _ = self.run_cli("agents")

        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertTrue(lines[0].startswith("HOST"))
        self.assertIn("never_seen", out)
        web = next(line for line in lines if line.startswith("web-01"))
        self.assertIn("online", web)
        self.assertIn("disk CRITICAL", web)

    def test_readable_agent_and_incident(self):
        _, agent, _ = self.run_cli("agent", fx.ONLINE)
        _, incident, _ = self.run_cli("incident", fx.INCIDENT_CRON)
        _, incidents, _ = self.run_cli("incidents")

        self.assertIn("Agent      web-01", agent)
        change = next(line for line in agent.splitlines() if "-> CRITICAL" in line and "services" in line)
        self.assertIn("OK -> CRITICAL", change)
        self.assertIn("services/cron", incident)
        self.assertIn("recovered", incident)
        self.assertIn("condition_started", incident)
        self.assertIn("db-01", incidents)
        self.assertIn("until " + fx.iso(fx.NOW + 3600), incidents)

    def test_paging_hint(self):
        _, out, _ = self.run_cli("agents", "--limit", "1")
        self.assertIn("More: add --cursor ", out)

    def test_api_error_exit_1(self):
        code, out, err = self.run_cli("agent", "44444444-4444-4444-8444-444444444444")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("ERROR: Agent not found.", err)

        code, out, _ = self.run_cli("incident", "e" * 32, "--json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["error"]["code"], "not_found")

    def test_unreachable_api_exit_3(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["infraguard-operator", "--socket", str(self.root / "none.sock"), "agents"])
        self.assertEqual(code, 3)
        self.assertIn("cannot reach the operator API", err.getvalue())

    def test_usage_exit_2(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["infraguard-operator"]), 2)
            self.assertEqual(cli.main(["infraguard-operator", "incidents", "--condition", "open"]), 2)
            self.assertEqual(cli.main(["infraguard-operator", "delete", "x"]), 2)

    def test_id_cannot_escape_the_route(self):
        code, out, _ = self.run_cli("agent", "../incidents", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["error"]["code"], "invalid_request")



class AcknowledgeCliTests(ApiTestCase):

    run_cli = CliTests.run_cli

    def setUp(self):
        super().setUp()
        (self.state / "alerts" / "run.lock").touch()
        (self.state / "alerts" / "audit").mkdir()

    def revision(self):
        return self.get(f"/api/v1/operator/incidents/{fx.INCIDENT_DISK}")[1]["incident"]["revision"]

    def test_acknowledge_json_is_the_api_answer(self):
        code, out, _ = self.run_cli("acknowledge", fx.INCIDENT_DISK, "--revision", self.revision(), "--json")
        body = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual((body["changed"], body["audit"]), (True, "recorded"))
        self.assertEqual(body["revision"], self.revision())
        # Repeat: same JSON fields the API gives for a duplicate, exit 0.
        code, out, _ = self.run_cli("acknowledge", fx.INCIDENT_DISK, "--revision", "0" * 16, "--json")
        self.assertEqual((code, json.loads(out)["changed"]), (0, False))

    def test_readable_acknowledge_repeat_and_incident(self):
        code, out, _ = self.run_cli("acknowledge", fx.INCIDENT_DISK, "--revision", self.revision())
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith(f"Acknowledged {fx.INCIDENT_DISK} as "), out)
        _, again, _ = self.run_cli("acknowledge", fx.INCIDENT_DISK, "--revision", self.revision())
        self.assertIn("Already acknowledged by", again)
        _, incident, _ = self.run_cli("incident", fx.INCIDENT_DISK)
        self.assertIn("Lifecycle  acknowledged by ", incident)

    def test_stale_revision_exit_1_names_the_current_revision(self):
        current = self.revision()
        code, out, err = self.run_cli("acknowledge", fx.INCIDENT_DISK, "--revision", "0" * 16)
        self.assertEqual((code, out), (1, ""))
        self.assertIn(f"(current revision {current})", err)

    def test_revision_is_required(self):
        with contextlib.redirect_stderr(io.StringIO()):
            code, _, _ = self.run_cli("acknowledge", fx.INCIDENT_DISK)
        self.assertEqual(code, 2)

    def test_id_cannot_escape_the_action_route(self):
        code, out, _ = self.run_cli("acknowledge", "../agents", "--revision", "0" * 16, "--json")
        self.assertEqual((code, json.loads(out)["error"]["code"]), (1, "invalid_request"))


if __name__ == "__main__":
    unittest.main()
