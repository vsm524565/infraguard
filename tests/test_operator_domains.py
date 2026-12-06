"""Domain reads on the operator API and CLI (domain monitoring step 3).

A real operator server on a temporary socket, with domain state written
by the real Bash backend (master/domain-backend.sh apply), so the routes,
paging, errors and the CLI are checked against what the Master stores.

    python3 -m unittest tests.test_operator_domains -v
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "master"))
sys.path.insert(0, str(ROOT / "tests"))

import domain_bridge  # noqa: E402
import domain_setup  # noqa: E402
import infraguard_operator as cli  # noqa: E402
import operator_api  # noqa: E402
import operator_fixtures as fx  # noqa: E402
from domain_documents import DOMAIN, WWW, at, document, epoch  # noqa: E402
from operator_view import encode_cursor  # noqa: E402
from test_operator_api import ApiTestCase  # noqa: E402

BACKEND = ROOT / "master" / "domain-backend.sh"
PREFIX = "/api/v1/operator"
OTHER = "example.com"          # a second domain, for ordering and paging


def renamed(doc, domain):
    """The same document for another .com domain."""
    return json.loads(json.dumps(doc).replace(DOMAIN, domain))


class DomainApiTestCase(ApiTestCase):
    """The operator fixtures (Agents, incidents) plus domain state in the
    same Master state directory, at the fixtures' pinned clock (12:00)."""

    def apply(self, doc):
        result = subprocess.run(
            [str(BACKEND), "apply"], capture_output=True, text=True, timeout=60, check=False,
            input=json.dumps({"probe_id": "local-1", "received_at": epoch(doc["slot"]) + 20,
                              "document": doc}),
            env={**os.environ, "INFRAGUARD_MASTER_STATE_DIR": str(self.state)})
        self.assertEqual(result.returncode, 0, result.stderr)

    def pilot(self):
        """vivekshyamm.com: down for three slots (incident opened),
        recovered, then up; example.com: up."""
        for minute in ("11:50", "11:51", "11:52"):
            self.apply(document(at(minute), apex="FAIL"))
        self.apply(document(at("11:55")))
        self.apply(document(at("11:59"), checks=("dns", "https", "tls", "registration")))
        self.apply(renamed(document(at("11:59")), OTHER))


class Routes(DomainApiTestCase):

    def test_no_domains_yet_is_an_empty_list(self):
        self.assertEqual(self.get(f"{PREFIX}/domains"),
                         (200, {"api_version": "1", "domains": [], "next_cursor": None}))

    def test_reads_match_the_bridge(self):
        self.pilot()
        now = fx.NOW
        status, body = self.get(f"{PREFIX}/domains")
        self.assertEqual((status, body), domain_bridge.list_domains(self.state, now))
        self.assertEqual([d["domain"] for d in body["domains"]], [OTHER, DOMAIN])
        self.assertIsNone(body["next_cursor"])
        status, detail = self.get(f"{PREFIX}/domains/{DOMAIN}")
        self.assertEqual((status, detail), domain_bridge.get_domain(self.state, DOMAIN, now))

    def test_the_servers_clock_decides_freshness(self):
        self.pilot()
        row = self.get(f"{PREFIX}/domains")[1]["domains"][1]
        self.assertEqual((row["domain"], row["freshness"]), (DOMAIN, "fresh"))
        self.assertEqual(row["primary"]["status"], "UP")
        self.assertEqual(row["last_observation"]["slot"], at("11:59"))
        self.assertIn({"check": "tls", "endpoint": WWW, "target": "194.163.139.103",
                       "outcome": "FAIL",
                       "reason": "TLS handshake or certificate validation failed"},
                      row["endpoint_issues"])
        detail = self.get(f"{PREFIX}/domains/{DOMAIN}")[1]["domain"]
        self.assertEqual(detail["expiry"]["registration"]["days_remaining"], 334)
        self.assertEqual({c["check"]: c["freshness"] for c in detail["checks"]},
                         {"dns": "fresh", "https": "fresh", "tls": "fresh",
                          "registration": "fresh"})

    def test_incident_history_is_shown_field_by_field(self):
        self.pilot()
        [recovered] = self.get(f"{PREFIX}/domains/{DOMAIN}")[1]["domain"]["incidents"]["recent"]
        self.assertEqual(recovered["since_slot"], at("11:50"))
        self.assertEqual(recovered["recovered_slot"], at("11:55"))
        self.assertEqual([e["event"] for e in recovered["timeline"]], ["opened", "recovered"])

        # A field added to the stored record (here by hand) is not passed on.
        [path] = (self.state / "domain" / "domains" / DOMAIN / "incidents" / "history").glob("*.json")
        record = json.loads(path.read_text())
        record["internal_note"] = "not for operators"
        record["timeline"][0]["internal"] = True
        record["evidence"][0]["internal"] = True
        path.write_text(json.dumps(record))
        [shown] = self.get(f"{PREFIX}/domains/{DOMAIN}")[1]["domain"]["incidents"]["recent"]
        self.assertEqual(set(shown), {
            "incident_id", "domain", "check", "condition", "probe_id", "probe_label",
            "severity", "peak_severity", "expires_at", "days_remaining",
            "since_slot", "opened_at", "recovered_slot", "recovered_at", "summary",
            "evidence", "timeline"})
        # An availability incident has no expiry: null, not omitted.
        self.assertEqual((shown["severity"], shown["expires_at"], shown["days_remaining"]),
                         ("CRITICAL", None, None))
        self.assertEqual(set(shown["timeline"][0]), {"event", "slot", "recorded_at", "detail"})
        self.assertEqual(set(shown["evidence"][0]), {"slot", "reason"})

    def test_open_incident_in_list_and_detail(self):
        for minute in ("11:57", "11:58", "11:59"):
            self.apply(document(at(minute), apex="FAIL"))
        row = self.get(f"{PREFIX}/domains")[1]["domains"][0]
        self.assertEqual(row["primary"]["status"], "DOWN")
        [summary] = row["open_incidents"]
        self.assertEqual((summary["check"], summary["severity"], summary["since_slot"]),
                         ("availability", "CRITICAL", at("11:57")))
        [incident] = self.get(f"{PREFIX}/domains/{DOMAIN}")[1]["domain"]["incidents"]["open"]
        self.assertEqual(incident["incident_id"], summary["incident_id"])
        self.assertEqual(incident["condition"], "active")

    def test_paging(self):
        self.pilot()
        status, first = self.get(f"{PREFIX}/domains?limit=1")
        self.assertEqual((status, [d["domain"] for d in first["domains"]]), (200, [OTHER]))
        self.assertIsNotNone(first["next_cursor"])
        status, second = self.get(f"{PREFIX}/domains?limit=1&cursor={first['next_cursor']}")
        self.assertEqual((status, [d["domain"] for d in second["domains"]]), (200, [DOMAIN]))
        self.assertIsNone(second["next_cursor"])

    def test_errors_have_stable_codes(self):
        self.pilot()
        foreign_cursor = encode_cursor(["web-01", fx.ONLINE])   # an Agent list's cursor
        cases = [
            (f"{PREFIX}/domains?limit=0", 400, "invalid_request"),
            (f"{PREFIX}/domains?limit=501", 400, "invalid_request"),
            (f"{PREFIX}/domains?limit=%C2%B2", 400, "invalid_request"),
            (f"{PREFIX}/domains?cursor=not-a-cursor", 400, "invalid_request"),
            (f"{PREFIX}/domains?cursor={foreign_cursor}", 400, "invalid_request"),
            (f"{PREFIX}/domains?limit=1&limit=2", 400, "invalid_request"),
            (f"{PREFIX}/domains?domain={DOMAIN}", 400, "invalid_request"),
            (f"{PREFIX}/domains/{DOMAIN}?changes=1", 400, "invalid_request"),
            (f"{PREFIX}/domains/VivekShyamm.com", 400, "invalid_request"),
            (f"{PREFIX}/domains/vivekshyamm.org", 400, "invalid_request"),
            (f"{PREFIX}/domains/..%2Fetc", 400, "invalid_request"),
            (f"{PREFIX}/domains/unknown-domain.com", 404, "not_found"),
            (f"{PREFIX}/domains/{DOMAIN}/checks", 404, "not_found"),
        ]
        for target, status, code in cases:
            with self.subTest(target=target):
                got, body = self.get(target)
                self.assertEqual((got, body["error"]["code"]), (status, code))
                self.assertEqual(body["api_version"], "1")

    def test_read_only(self):
        self.pilot()
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            with self.subTest(method=method):
                status, body, _ = self.call(method, f"{PREFIX}/domains/{DOMAIN}")
                self.assertEqual((status, body["error"]["code"]), (405, "method_not_allowed"))

    @unittest.skipIf(os.geteuid() == 0, "root reads every file")
    def test_unreadable_domain_state_is_503_and_agents_still_answer(self):
        self.pilot()
        domain_dir = self.state / "domain"
        domain_dir.chmod(0o000)
        self.addCleanup(domain_dir.chmod, 0o750)
        for target in (f"{PREFIX}/domains", f"{PREFIX}/domains/{DOMAIN}"):
            with self.subTest(target=target):
                status, body = self.get(target)
                self.assertEqual((status, body["error"]["code"]), (503, "state_unavailable"))
        self.assertEqual(self.get(f"{PREFIX}/agents")[0], 200)

    @unittest.skipIf(os.geteuid() == 0, "root reads every file")
    def test_an_unreadable_level_below_is_503_not_empty_or_unknown(self):
        self.pilot()
        domains = self.state / "domain" / "domains"
        for locked in (domains, domains / DOMAIN):
            with self.subTest(locked=locked.name):
                locked.chmod(0o000)
                try:
                    for target in (f"{PREFIX}/domains", f"{PREFIX}/domains/{DOMAIN}"):
                        status, body = self.get(target)
                        self.assertEqual((status, body["error"]["code"]),
                                         (503, "state_unavailable"), target)
                finally:
                    locked.chmod(0o750)
        # A domain that was never recorded is still 404 next to readable state.
        self.assertEqual(self.get(f"{PREFIX}/domains/unknown-domain.com")[0], 404)


PREVIEW = f"{PREFIX}/domains/setup/preview"
STEPS = {"domain", "schedules", "notifications", "review"}


class SetupPreview(ApiTestCase):
    """POST /domains/setup/preview runs master/domain_setup.py with the real
    dispatcher and saves, schedules and sends nothing."""

    def setUp(self):
        super().setUp()
        # Commands a save or a notification would use: each one records
        # that it ran. They are first on PATH, which the dispatcher inherits.
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.ran = self.root / "ran"
        for name in ("crontab", "curl", "systemctl", "logger"):
            stub = self.bin / name
            stub.write_text(f'#!/bin/sh\necho {name} >> "{self.ran}"\n')
            stub.chmod(0o755)
        path = patch.dict(os.environ, {"PATH": f"{self.bin}:{os.environ.get('PATH', '/usr/bin:/bin')}"})
        path.start()
        self.addCleanup(path.stop)
        # Scratch directories the preview creates, to check they are removed.
        self.scratch = []
        real_mkdtemp = domain_setup.tempfile.mkdtemp

        def mkdtemp(*args, **kwargs):
            self.scratch.append(Path(real_mkdtemp(*args, **kwargs)))
            return str(self.scratch[-1])

        scratch = patch.object(domain_setup.tempfile, "mkdtemp", side_effect=mkdtemp)
        scratch.start()
        self.addCleanup(scratch.stop)

    def post(self, body, content_type="application/json", target=PREVIEW):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        headers = {"Content-Type": content_type} if content_type else {}
        status, answer, _ = self.call("POST", target, body=body, headers=headers)
        return status, answer

    def snapshot(self):
        """Every path under the state directory with its mode, size,
        modification time and content."""
        files = {}
        for path in sorted(self.state.rglob("*")):
            info = path.lstat()
            data = path.read_bytes() if path.is_file() else None
            files[str(path.relative_to(self.state))] = (info.st_mode, info.st_size,
                                                        info.st_mtime_ns, data)
        return files

    def assert_no_side_effects(self, before):
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.ran.exists(), "a save or notification command ran")
        for scratch in self.scratch:
            self.assertFalse(scratch.exists(), scratch)

    def test_valid_draft_is_previewed_and_nothing_is_saved(self):
        before = self.snapshot()
        draft = {"domain": "Example.COM.", "timezone": "Europe/London",
                 "checks": {"registration": {"enabled": False}},
                 "notifications": {"channel": "telegram", "destination": "-1001234567890"}}
        status, body = self.post(draft)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["api_version"], "1")
        self.assertEqual(set(body), {"api_version", "valid", "errors", "config", "target",
                                     "notifications", "next_runs"})
        self.assertTrue(body["valid"], body["errors"])
        self.assertEqual(body["errors"], {step: [] for step in STEPS})
        self.assertEqual(body["target"]["hostnames"], ["example.com", "www.example.com"])
        self.assertEqual(body["config"]["timezone"], "Europe/London")
        self.assertEqual(body["notifications"]["channel"], "telegram")
        self.assertEqual(len(body["next_runs"]["dns"]), 3)
        self.assertEqual(body["next_runs"]["registration"], [])
        self.assertTrue(self.scratch, "the dispatcher was not called")
        self.assert_no_side_effects(before)

    def test_matches_the_module(self):
        draft = {"domain": "example.com", "checks": {"tls": {"schedule": "0 0 30 2 *"}}}
        # Both use the clock ApiTestCase pins (time.time), so the runs match.
        status, body = self.post(draft)
        direct = domain_setup.preview(draft)
        self.assertEqual(status, 200)
        self.assertEqual(body, {"api_version": "1", **direct})

    def test_draft_errors_are_keyed_by_step_and_nothing_is_saved(self):
        before = self.snapshot()
        draft = {"domain": "https://example.com/", "timezone": "UTC",
                 "checks": {"https": {"enabled": False}},
                 "notifications": {"channel": "telegram", "destination": "-100123",
                                   "token": "123456:SECRET-VALUE"},
                 "extra": True}
        status, body = self.post(draft)
        self.assertEqual(status, 200, body)
        self.assertFalse(body["valid"])
        self.assertEqual(set(body["errors"]), STEPS)
        for step in STEPS:
            with self.subTest(step):
                self.assertTrue(body["errors"][step], body["errors"])
        self.assertIsNone(body["config"])
        self.assertNotIn("SECRET-VALUE", json.dumps(body))
        self.assert_no_side_effects(before)

    def test_schedule_refused_by_the_dispatcher_is_a_schedules_error(self):
        before = self.snapshot()
        status, body = self.post({"domain": "example.com",
                                  "checks": {"tls": {"schedule": "61 * * * *"}}})
        self.assertEqual(status, 200)
        self.assertFalse(body["valid"])
        [problem] = body["errors"]["schedules"]
        self.assertTrue(problem.startswith("checks.tls.schedule: '61 * * * *'"), problem)
        self.assert_no_side_effects(before)

    def test_bad_json_is_a_review_error(self):
        for name, raw in (("not JSON", b"{"), ("empty", b""), ("not UTF-8", b'"\xff"'),
                          ("not an object", b"[]")):
            with self.subTest(name):
                status, body = self.post(raw)
                self.assertEqual(status, 200)
                self.assertFalse(body["valid"])
                self.assertTrue(body["errors"]["review"])

    def test_size_limit(self):
        limit = domain_setup.MAX_DRAFT_BYTES
        draft = json.dumps({"domain": "example.com"}).encode()
        at_limit = draft + b" " * (limit - len(draft))
        status, body = self.post(at_limit)
        self.assertEqual((status, body["valid"]), (200, True), body)
        before = self.snapshot()
        status, body = self.post(at_limit + b" ")
        self.assertEqual((status, body["error"]["code"]), (413, "invalid_request"))
        self.assertIn(str(limit), body["error"]["message"])
        self.assertEqual(self.scratch[1:], [], "an over-limit body reached the preview")
        self.assert_no_side_effects(before)

    def test_request_refusals(self):
        draft = json.dumps({"domain": "example.com"}).encode()
        cases = [
            ("text/plain", PREVIEW, 415, "unsupported_media_type"),
            (None, PREVIEW, 415, "unsupported_media_type"),
            ("application/json; charset=latin-1", PREVIEW, 415, "unsupported_media_type"),
            ("application/json", f"{PREVIEW}?dry=1", 400, "invalid_request"),
            ("application/json", f"{PREFIX}/domains/setup", 405, "method_not_allowed"),
            ("application/json", f"{PREVIEW}/x", 405, "method_not_allowed"),
        ]
        for content_type, target, expected, code in cases:
            with self.subTest(content_type=content_type, target=target):
                status, body = self.post(draft, content_type, target)
                self.assertEqual((status, body["error"]["code"]), (expected, code))
        self.assertEqual(self.scratch, [], "a refused request reached the preview")
        # Trailing slash and charset parameter are accepted, as for incident actions.
        status, body = self.post(draft, "application/json; charset=utf-8", PREVIEW + "/")
        self.assertEqual((status, body["valid"]), (200, True), body)

    def test_preview_and_incident_silence_share_one_dispatcher(self):
        # Integration of the incident-silence slice with the preview route:
        # each POST reaches its own handler only, on one server.
        (self.state / "alerts" / "run.lock").touch()
        (self.state / "alerts" / "audit").mkdir()
        incident = f"{PREFIX}/incidents/{fx.INCIDENT_DISK}"
        record = self.state / "alerts" / "incidents" / "open" / f"{fx.INCIDENT_DISK}.json"
        audit = self.state / "alerts" / "audit" / "operator-actions.jsonl"
        revision = self.get(incident)[1]["incident"]["revision"]
        silence = json.dumps({"revision": revision, "reason": "disk swap", "minutes": 30}).encode()

        # A silence body sent to the preview is a draft with errors: nothing
        # is silenced, saved or audited.
        before = self.snapshot()
        status, body = self.post(silence)
        self.assertEqual((status, body["valid"]), (200, False), body)
        self.assertEqual(set(body), {"api_version", "valid", "errors", "config", "target",
                                     "notifications", "next_runs"})   # the preview's answer
        self.assertNotIn("incident_silence", body)
        self.assert_no_side_effects(before)
        self.assertIsNone(self.get(incident)[1]["incident"]["incident_silence"])

        # A draft sent to the silence action is refused by the silence
        # parser before the preview or the record is touched.
        self.scratch.clear()
        status, body = self.post({"domain": "example.com"}, target=f"{incident}/silence")
        self.assertEqual((status, body["error"]["code"]), (400, "invalid_request"))
        self.assertEqual(self.scratch, [], "a silence request reached the preview")
        self.assert_no_side_effects(before)

        # The silence itself, then a preview: neither disturbs the other.
        status, body = self.post(silence, target=f"{incident}/silence")
        self.assertEqual((status, body["changed"], body["incident_silence"]["minutes"]), (200, True, 30), body)
        self.assertEqual(self.scratch, [], "the silence reached the preview")
        self.assertEqual(len(audit.read_text().splitlines()), 1)
        silenced = record.read_bytes()
        status, body = self.post({"domain": "example.com"})
        self.assertEqual((status, body["valid"]), (200, True), body)
        self.assertEqual(record.read_bytes(), silenced)
        self.assertEqual(len(audit.read_text().splitlines()), 1)

    def test_the_405_answer_names_both_post_routes(self):
        status, body, response = self.call("POST", f"{PREFIX}/domains/setup", body=b"{}")
        self.assertEqual((status, body["error"]["code"]), (405, "method_not_allowed"))
        self.assertEqual(response.getheader("Allow"), "GET")
        for word in ("acknowledge", "close", "silence", "preview"):
            self.assertIn(word, body["error"]["message"])

    def test_unverified_peer_is_403(self):
        with patch.object(operator_api, "peer_uid", return_value=None):
            status, body = self.post({"domain": "example.com"})
        self.assertEqual((status, body["error"]["code"]), (403, "forbidden"))
        self.assertEqual(self.scratch, [])

    def test_other_methods_are_refused(self):
        for method in ("PUT", "PATCH", "DELETE"):
            with self.subTest(method=method):
                status, body, _ = self.call(method, PREVIEW)
                self.assertEqual((status, body["error"]["code"]), (405, "method_not_allowed"))
        self.assertEqual(self.scratch, [])


class Cli(DomainApiTestCase):

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["infraguard-operator", "--socket", self.socket_path, *args])
        return code, out.getvalue(), err.getvalue()

    def test_json_output_equals_the_api(self):
        self.pilot()
        cases = [
            (["domains"], f"{PREFIX}/domains"),
            (["domains", "--limit", "1"], f"{PREFIX}/domains?limit=1"),
            (["domain", DOMAIN], f"{PREFIX}/domains/{DOMAIN}"),
        ]
        for args, target in cases:
            with self.subTest(args=args):
                code, out, _ = self.run_cli(*args, "--json")
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out), self.get(target)[1])

    def test_readable_domains(self):
        self.pilot()
        code, out, _ = self.run_cli("domains", "--limit", "1")
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertTrue(lines[0].startswith("DOMAIN"))
        self.assertTrue(lines[1].startswith(OTHER))
        self.assertIn(f"tls www.{OTHER} FAIL", lines[1])
        self.assertIn(f"{at('11:59')} (local)", lines[1])
        self.assertIn("More: add --cursor ", out)

    def test_readable_domain(self):
        self.pilot()
        code, out, _ = self.run_cli("domain", DOMAIN)
        self.assertEqual(code, 0)
        self.assertIn("Primary       UP: HTTP 200 with the expected marker", out)
        self.assertIn("Freshness     fresh", out)
        self.assertIn("Registration  PASS, 334 days (until 2027-10-26T08:31:31Z)", out)
        self.assertIn(f"https {WWW} BLOCKED: TLS validation failed", out)
        self.assertIn(f"recovered  CRITICAL  availability  since {at('11:50')}, recovered {at('11:55')}", out)
        self.assertRegex(out, r"(?m)^registration\s+" + at("11:59"))

    def test_readable_expiry_incident(self):
        self.apply(document(at("11:59"), tls_days=5))
        _, listing, _ = self.run_cli("domains")
        self.assertIn("certificate CRITICAL", listing.splitlines()[1])
        _, detail, _ = self.run_cli("domain", DOMAIN)
        self.assertIn(f"active     CRITICAL  certificate   since {at('11:59')}", detail)
        self.assertIn(f"The TLS certificate of {DOMAIN} expires in 5 days", detail)

    def test_readable_empty_and_errors(self):
        self.assertEqual(self.run_cli("domains")[:2], (0, "No domains monitored.\n"))
        code, out, err = self.run_cli("domain", "unknown-domain.com")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("ERROR: Domain not found.", err)
        self.assertEqual(self.run_cli("domain")[0], 2)


if __name__ == "__main__":
    unittest.main()
