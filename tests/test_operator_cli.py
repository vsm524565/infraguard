"""infraguard-operator CLI against the operator API (step 2, read-only).

The CLI's --json output is exactly the API's answer (parity); the
readable output shows the same facts; exit statuses are as documented.
"""

import contextlib
import io
import json
import sys
import unittest
from unittest.mock import patch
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



class CloseCliTests(ApiTestCase):

    run_cli = CliTests.run_cli

    def setUp(self):
        super().setUp()
        (self.state / "alerts" / "run.lock").touch()
        (self.state / "alerts" / "audit").mkdir()

    def revision(self, incident_id=fx.INCIDENT_DISK):
        return self.get(f"/api/v1/operator/incidents/{incident_id}")[1]["incident"]["revision"]

    def test_close_json_is_the_api_answer_and_a_repeat_is_a_no_op(self):
        rev = self.revision()
        code, out, _ = self.run_cli("close", fx.INCIDENT_DISK, "--revision", rev, "--reason", "disk replaced", "--json")
        body = json.loads(out)
        self.assertEqual((code, body["changed"], body["lifecycle"], body["revision"]),
                         (0, True, "closed", self.revision()))
        code, out, _ = self.run_cli("close", fx.INCIDENT_DISK, "--revision", rev, "--reason", "disk replaced", "--json")
        self.assertEqual((code, json.loads(out)["changed"]), (0, False))

    def test_readable_close_and_incident(self):
        code, out, _ = self.run_cli("close", fx.INCIDENT_DISK, "--revision", self.revision(), "--reason", "replaced")
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith(f"Closed {fx.INCIDENT_DISK} (active) as "), out)
        self.assertIn("still active on the server", out)
        _, again, _ = self.run_cli("close", fx.INCIDENT_DISK, "--revision", self.revision(), "--reason", "replaced")
        self.assertIn("Already closed by", again)
        _, incident, _ = self.run_cli("incident", fx.INCIDENT_DISK)
        self.assertIn("Lifecycle  closed by ", incident)
        self.assertIn(": replaced", incident)

    def test_another_reason_exits_1_naming_the_current_revision(self):
        self.run_cli("close", fx.INCIDENT_DISK, "--revision", self.revision(), "--reason", "one")
        code, out, err = self.run_cli("close", fx.INCIDENT_DISK, "--revision", self.revision(), "--reason", "two")
        self.assertEqual((code, out), (1, ""))
        self.assertIn(f"(current revision {self.revision()})", err)

    def test_the_cli_sends_utf8_so_160_astral_characters_fit(self):
        reason = "\U0001F600" * 160
        code, out, _ = self.run_cli("close", fx.INCIDENT_DISK, "--revision", self.revision(), "--reason", reason, "--json")
        self.assertEqual((code, json.loads(out)["close_reason"]), (0, reason))

    def test_the_cli_body_is_raw_utf8_not_escapes(self):
        sent = []
        real = cli.UnixHTTPConnection.request

        def capture(connection, method, target, body=None, headers=None):
            sent.append(body)
            return real(connection, method, target, body=body, headers=headers or {})

        with patch.object(cli.UnixHTTPConnection, "request", capture):
            self.run_cli("close", fx.INCIDENT_DISK, "--revision", self.revision(), "--reason", "caf\u00e9 \U0001F600")
        self.assertIn("caf\u00e9 \U0001F600".encode("utf-8"), sent[-1])
        self.assertNotIn(b"\\u", sent[-1])

    def test_revision_and_reason_are_required(self):
        for args in (["close", fx.INCIDENT_DISK, "--reason", "x"], ["close", fx.INCIDENT_DISK, "--revision", "0" * 16]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(self.run_cli(*args)[0], 2)


class SilenceCliTests(ApiTestCase):

    run_cli = CliTests.run_cli
    revision = CloseCliTests.revision

    def setUp(self):
        super().setUp()
        (self.state / "alerts" / "run.lock").touch()
        (self.state / "alerts" / "audit").mkdir()

    def test_silence_json_is_the_api_answer_and_a_repeat_is_a_no_op(self):
        rev = self.revision()
        args = ("silence", fx.INCIDENT_DISK, "--revision", rev, "--minutes", "30", "--reason", "disk swap", "--json")
        code, out, _ = self.run_cli(*args)
        body = json.loads(out)
        self.assertEqual((code, body["changed"], body["incident_silence"]["minutes"], body["revision"]),
                         (0, True, 30, self.revision()))
        api = self.get(f"/api/v1/operator/incidents/{fx.INCIDENT_DISK}")[1]["incident"]["incident_silence"]
        self.assertEqual(body["incident_silence"], api)                    # CLI and API agree
        code, out, _ = self.run_cli(*args)
        self.assertEqual((code, json.loads(out)["changed"]), (0, False))

    def test_readable_silence_incident_and_list(self):
        code, out, _ = self.run_cli("silence", fx.INCIDENT_DISK, "--revision", self.revision(),
                                    "--minutes", "45", "--reason", "swap")
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith(f"Silenced {fx.INCIDENT_DISK} until "), out)
        self.assertIn("(45 min)", out)
        self.assertIn("stays listed as active", out)
        _, again, _ = self.run_cli("silence", fx.INCIDENT_DISK, "--revision", self.revision(),
                                   "--minutes", "45", "--reason", "swap")
        self.assertIn("Already silenced by", again)
        _, incident, _ = self.run_cli("incident", fx.INCIDENT_DISK)
        self.assertIn("Silenced   until ", incident)
        self.assertIn(": swap", incident)
        _, listing, _ = self.run_cli("incidents")
        self.assertIn("incident until ", listing)

    def test_a_refused_duration_exits_1_and_a_stale_one_names_the_current_revision(self):
        code, out, err = self.run_cli("silence", fx.INCIDENT_DISK, "--revision", self.revision(),
                                      "--minutes", "4", "--reason", "swap")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("minutes must be a whole number from 5 to 1440", err)
        code, out, err = self.run_cli("silence", fx.INCIDENT_DISK, "--revision", "0" * 16,
                                      "--minutes", "30", "--reason", "swap")
        self.assertEqual((code, out), (1, ""))
        self.assertIn(f"(current revision {self.revision()})", err)

    def test_the_cli_sends_minutes_as_a_json_integer_and_the_reason_as_utf8(self):
        sent = []
        real = cli.UnixHTTPConnection.request

        def capture(connection, method, target, body=None, headers=None):
            sent.append(body)
            return real(connection, method, target, body=body, headers=headers or {})

        with patch.object(cli.UnixHTTPConnection, "request", capture):
            self.run_cli("silence", fx.INCIDENT_DISK, "--revision", self.revision(), "--minutes", "30",
                         "--reason", "caf\u00e9")
        body = json.loads(sent[-1])
        self.assertEqual((type(body["minutes"]), body["minutes"]), (int, 30))
        self.assertIn("caf\u00e9".encode("utf-8"), sent[-1])

    def test_revision_minutes_and_reason_are_required_and_minutes_is_a_number(self):
        for args in (["silence", fx.INCIDENT_DISK, "--minutes", "30", "--reason", "x"],
                     ["silence", fx.INCIDENT_DISK, "--revision", "0" * 16, "--reason", "x"],
                     ["silence", fx.INCIDENT_DISK, "--revision", "0" * 16, "--minutes", "30"],
                     ["silence", fx.INCIDENT_DISK, "--revision", "0" * 16, "--minutes", "half", "--reason", "x"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(self.run_cli(*args)[0], 2)


if __name__ == "__main__":
    unittest.main()
