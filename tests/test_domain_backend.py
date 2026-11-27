"""Master domain backend (master/domain-backend.sh): the pilot acceptance checks.

Offline. Synthetic documents (tests/domain_documents.py) are applied with
fixed receipt times, and the read commands are asked with --now.

    python3 -m unittest tests.test_domain_backend -v
"""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.domain_documents import DOMAIN, WWW, IP, at, document, epoch

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "master" / "domain-backend.sh"


class Backend:
    def __init__(self, test):
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        self.env = {**os.environ, "INFRAGUARD_MASTER_STATE_DIR": str(self.state)}

    def run(self, *args, stdin=None):
        return subprocess.run([str(BACKEND), *args], input=stdin, capture_output=True,
                              text=True, env=self.env, timeout=60, check=False)

    def apply(self, doc, received=None, probe="local-1"):
        received = received if received is not None else epoch(doc["slot"]) + 20
        result = self.run("apply", stdin=json.dumps(
            {"probe_id": probe, "received_at": received, "document": doc}))
        if result.returncode:
            raise AssertionError(f"apply exited {result.returncode}: {result.stderr}")
        return json.loads(result.stdout)

    def list(self, now):
        result = self.run("list", "--now", str(epoch(now)))
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)["domains"]

    def show(self, now, domain=DOMAIN):
        result = self.run("show", domain, "--now", str(epoch(now)))
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    @property
    def domain_dir(self):
        return self.state / "domain" / "domains" / DOMAIN

    def pending(self):
        directory = self.state / "domain" / "notifications" / "pending"
        return [json.loads(p.read_text()) for p in sorted(directory.glob("*.json"))]

    def history_lines(self):
        return [json.loads(line) for path in sorted((self.domain_dir / "history").glob("*.jsonl"))
                for line in path.read_text().splitlines()]


class Acceptance(unittest.TestCase):
    def setUp(self):
        self.backend = Backend(self)

    def test_apex_up_while_www_tls_fails(self):
        result = self.backend.apply(document(at("10:00")))
        self.assertEqual((result["result"], result["primary_status"]), ("applied", "UP"))
        [row] = self.backend.list(at("10:00"))
        self.assertEqual(row["primary"]["status"], "UP")
        self.assertEqual(row["freshness"], "fresh")
        issues = {(i["check"], i["endpoint"], i["outcome"]): i for i in row["endpoint_issues"]}
        self.assertIn(("tls", WWW, "FAIL"), issues)
        self.assertIn(("https", WWW, "BLOCKED"), issues)
        self.assertNotIn(("https", DOMAIN, "PASS"), issues)
        detail = self.backend.show(at("10:00"))
        tls = next(c for c in detail["checks"] if c["check"] == "tls")
        www = next(o for o in tls["observations"] if o["endpoint"] == WWW)
        self.assertIn("hostname mismatch", www["evidence"]["error"])
        self.assertEqual(row["last_observation"]["probe_label"], "local")

    def test_three_failed_slots_open_one_incident(self):
        for minute in ("10:00", "10:01"):
            self.assertIsNone(self.backend.apply(document(at(minute), apex="FAIL"))["incident"])
        opened = self.backend.apply(document(at("10:02"), apex="FAIL"))
        self.assertEqual(opened["incident"], "open")
        self.assertEqual(opened["notifications"], 1)
        again = self.backend.apply(document(at("10:03"), apex="FAIL"))
        self.assertEqual(again["incident"], "update")
        self.assertEqual(again["notifications"], 0)

        detail = self.backend.show(at("10:03"))
        [incident] = detail["incidents"]["open"]
        self.assertEqual(incident["since_slot"], at("10:00"))
        self.assertEqual([e["slot"] for e in incident["evidence"]],
                         [at("10:01"), at("10:02"), at("10:03")])
        self.assertIn("HTTP 503", incident["summary"])
        self.assertEqual([e["event"] for e in incident["timeline"]], ["opened"])
        [note] = self.backend.pending()
        self.assertEqual(note["event"], "opened")
        self.assertIn("[DOMAIN] vivekshyamm.com is DOWN", note["text"])
        self.assertEqual(detail["primary"]["status"], "DOWN")
        self.assertEqual([i["incident_id"] for i in detail["open_incidents"]], [incident["incident_id"]])

    def test_newer_success_recovers(self):
        for minute in ("10:00", "10:01", "10:02"):
            self.backend.apply(document(at(minute), apex="FAIL"))
        result = self.backend.apply(document(at("10:05")))
        self.assertEqual(result["incident"], "recover")
        detail = self.backend.show(at("10:05"))
        self.assertEqual(detail["primary"]["status"], "UP")
        self.assertEqual(detail["open_incidents"], [])
        [recovered] = detail["incidents"]["recent"]
        self.assertEqual(recovered["condition"], "recovered")
        self.assertEqual(recovered["recovered_slot"], at("10:05"))
        self.assertEqual([e["event"] for e in recovered["timeline"]], ["opened", "recovered"])
        notes = self.backend.pending()
        self.assertEqual([n["event"] for n in notes], ["opened", "recovered"])
        self.assertIn("UP again at 10:05 UTC after 5 min", notes[1]["text"])
        # A later failure opens a new incident, not the old one.
        for minute in ("10:10", "10:11", "10:12"):
            self.backend.apply(document(at(minute), apex="FAIL"))
        detail = self.backend.show(at("10:12"))
        self.assertEqual(detail["incidents"]["open"][0]["since_slot"], at("10:10"))

    def test_degraded_is_not_a_failure(self):
        for minute in ("10:00", "10:01", "10:02"):
            result = self.backend.apply(document(at(minute), tls_days=10))
            self.assertEqual(result["primary_status"], "DEGRADED")
        # No availability incident; the short certificate has its own.
        self.assertEqual([i["check"] for i in self.backend.show(at("10:02"))["open_incidents"]],
                         ["certificate"])

    def test_missed_intervals_make_the_probe_stale(self):
        self.backend.apply(document(at("10:00")))
        # Next slots 10:01-10:03; stale once 10:03 plus 2 minutes has passed.
        self.assertEqual(self.backend.list(at("10:05"))[0]["freshness"], "fresh")
        [row] = self.backend.list(at("10:06"))
        self.assertEqual(row["freshness"], "stale")
        self.assertEqual(row["primary"]["status"], "UP")
        self.assertEqual(row["last_observation"]["slot"], at("10:00"))
        checks = {c["check"]: c for c in self.backend.show(at("10:06"))["checks"]}
        self.assertEqual(checks["https"]["freshness"], "stale")
        self.assertEqual(checks["tls"]["freshness"], "fresh")   # hourly: next 13:00
        self.assertEqual(checks["tls"]["next_due"], at("11:00"))

    def test_freshness_unknown_without_schedule(self):
        self.backend.apply(document(at("10:00"), next_slots=False))
        self.assertEqual(self.backend.list(at("12:00"))[0]["freshness"], "unknown")

    def test_replayed_slot_changes_nothing(self):
        doc = document(at("10:00"), apex="FAIL")
        self.backend.apply(doc)
        for _ in range(3):
            replay = self.backend.apply(doc, received=epoch(at("10:00")) + 50)
            self.assertEqual(replay["result"], "duplicate")
        self.assertEqual(self.backend.show(at("10:00"))["primary"]["consecutive_failed"], 1)
        self.assertEqual(len(self.backend.history_lines()), 3)   # dns, https, tls once
        self.assertEqual(self.backend.pending(), [])

    def test_late_older_slot_goes_to_history_only(self):
        self.backend.apply(document(at("10:05")))
        for minute in ("10:02", "10:03", "10:04"):
            late = self.backend.apply(document(at(minute), apex="FAIL"),
                                      received=epoch(at("10:06")))
            self.assertEqual(late["late_checks"], ["dns", "https", "tls"])
            self.assertIsNone(late["incident"])
        detail = self.backend.show(at("10:06"))
        self.assertEqual((detail["primary"]["status"], detail["primary"]["slot"]),
                         ("UP", at("10:05")))
        self.assertEqual(detail["open_incidents"], [])
        late_lines = [line for line in self.backend.history_lines() if line["late"]]
        self.assertEqual(len(late_lines), 9)

    def test_checks_only_in_this_slot_keep_the_others(self):
        self.backend.apply(document(at("10:00"), checks=("dns", "https", "tls")))
        self.backend.apply(document(at("10:01"), checks=("dns", "https")))
        checks = {c["check"]: c["slot"] for c in self.backend.show(at("10:01"))["checks"]}
        self.assertEqual(checks, {"dns": at("10:01"), "https": at("10:01"), "tls": at("10:00")})

    def test_registration_unknown_keeps_lookup_time(self):
        self.backend.apply(document(at("09:00"), checks=("https", "registration"),
                                    registration="UNKNOWN"))
        detail = self.backend.show(at("09:01"))
        registration = detail["expiry"]["registration"]
        self.assertEqual(registration["outcome"], "UNKNOWN")
        self.assertEqual(registration["checked_at"], "2026-11-25T09:00:05Z")
        self.assertIsNone(registration["days_remaining"])
        self.assertEqual(detail["primary"]["status"], "UP")

    def test_certificate_expiry(self):
        self.backend.apply(document(at("10:00")))
        certificate = self.backend.show(at("10:00"))["expiry"]["certificate"]
        self.assertEqual(certificate["days_remaining"], 78)


class Expiry(unittest.TestCase):
    """Certificate and registration expiry incidents: WARNING under 30
    days left, CRITICAL under 7, recovered by a renewal."""

    def setUp(self):
        self.backend = Backend(self)

    def open_file(self, name):
        return self.backend.domain_dir / "incidents" / "open" / f"{name}.json"

    def certificate(self, now):
        return [i for i in self.backend.show(now)["incidents"]["open"] if i["check"] == "certificate"]

    def test_certificate_warning_escalation_and_renewal(self):
        self.assertEqual(self.backend.apply(document(at("10:00"), tls_days=30))["expiry_incidents"], [])
        opened = self.backend.apply(document(at("11:00"), tls_days=29))
        self.assertEqual(opened["expiry_incidents"], [{"check": "certificate", "action": "open"}])
        [incident] = self.certificate(at("11:00"))
        self.assertEqual((incident["severity"], incident["days_remaining"], incident["since_slot"]),
                         ("WARNING", 29, at("11:00")))
        self.assertEqual(incident["incident_id"], f"{DOMAIN}:certificate:{epoch(at('11:00'))}")
        self.assertIn(f"The TLS certificate of {DOMAIN} expires in 29 days", incident["summary"])
        [note] = self.backend.pending()
        self.assertEqual(note["event"], "opened")
        self.assertTrue(note["text"].startswith(f"[DOMAIN] WARNING {DOMAIN}: the TLS certificate"))

        # Same band, fewer days: the record follows, no message.
        self.assertEqual(self.backend.apply(document(at("12:00"), tls_days=8))["notifications"], 0)
        self.assertEqual(self.certificate(at("12:00"))[0]["days_remaining"], 8)

        escalated = self.backend.apply(document(at("13:00"), tls_days=6))
        self.assertEqual(escalated["notifications"], 1)
        [incident] = self.certificate(at("13:00"))
        self.assertEqual((incident["severity"], incident["peak_severity"]), ("CRITICAL", "CRITICAL"))
        self.assertEqual([e["event"] for e in incident["timeline"]], ["opened", "severity_changed"])
        note = self.backend.pending()[-1]
        self.assertEqual(note["event"], "escalated")
        self.assertIn("expires in 6 days", note["text"])
        self.assertIn("(was WARNING)", note["text"])

        renewed = self.backend.apply(document(at("14:00"), tls_days=89))
        self.assertEqual(renewed["expiry_incidents"], [{"check": "certificate", "action": "recover"}])
        self.assertFalse(self.open_file("certificate").exists())
        detail = self.backend.show(at("14:00"))
        self.assertEqual(detail["open_incidents"], [])
        [recovered] = detail["incidents"]["recent"]
        self.assertEqual((recovered["check"], recovered["condition"], recovered["peak_severity"]),
                         ("certificate", "recovered", "CRITICAL"))
        self.assertEqual([n["event"] for n in self.backend.pending()], ["opened", "escalated", "recovered"])
        self.assertIn("was renewed. It now expires on", self.backend.pending()[-1]["text"])

    def test_opens_critical_directly_and_expired_wording(self):
        self.backend.apply(document(at("10:00"), tls_days=0))
        [incident] = self.certificate(at("10:00"))
        self.assertEqual(incident["severity"], "CRITICAL")
        [note] = self.backend.pending()
        self.assertIn("the TLS certificate of vivekshyamm.com has expired", note["text"])

    def test_a_result_without_days_changes_nothing(self):
        self.backend.apply(document(at("10:00"), tls_days=20))
        before = self.open_file("certificate").read_text()
        result = self.backend.apply(document(at("11:00"), tls_days=None))
        self.assertEqual((result["expiry_incidents"], result["notifications"]), ([], 0))
        self.assertEqual(self.open_file("certificate").read_text(), before)

    def test_only_the_apex_certificate_counts(self):
        # www always fails validation with no days left: never an incident.
        self.backend.apply(document(at("10:00")))
        self.assertEqual(self.backend.show(at("10:00"))["open_incidents"], [])

    def test_downgrade_is_recorded_without_a_message(self):
        self.backend.apply(document(at("10:00"), tls_days=5))
        self.backend.apply(document(at("11:00"), tls_days=20))   # a short renewal
        [incident] = self.certificate(at("11:00"))
        self.assertEqual((incident["severity"], incident["peak_severity"]), ("WARNING", "CRITICAL"))
        self.assertEqual([n["event"] for n in self.backend.pending()], ["opened"])
        self.backend.apply(document(at("12:00"), tls_days=6))     # back to CRITICAL: no repeat
        self.assertEqual([n["event"] for n in self.backend.pending()], ["opened"])

    def test_registration(self):
        checks = ("dns", "https", "registration")
        self.backend.apply(document(at("09:00"), checks=checks, registration_days=12))
        [row] = self.backend.list(at("09:00"))
        self.assertEqual([(i["check"], i["severity"]) for i in row["open_incidents"]],
                         [("registration", "WARNING")])
        self.assertIn("the domain registration expires in 12 days", self.backend.pending()[0]["text"])
        # A failed lookup (no expiry date) neither recovers nor updates it.
        self.backend.apply(document(at("09:01"), checks=checks, registration="UNKNOWN"))
        self.assertTrue(self.open_file("registration").exists())
        self.backend.apply(document(at("09:02"), checks=checks, registration_days=377))
        self.assertFalse(self.open_file("registration").exists())
        self.assertEqual([n["event"] for n in self.backend.pending()], ["opened", "recovered"])

    def test_late_result_does_not_touch_expiry(self):
        self.backend.apply(document(at("11:00")))
        late = self.backend.apply(document(at("10:00"), tls_days=3), received=epoch(at("11:01")))
        self.assertEqual((late["expiry_incidents"], late["notifications"]), ([], 0))

    def test_replay_does_not_repeat(self):
        doc = document(at("10:00"), tls_days=3)
        self.backend.apply(doc)
        self.assertEqual(self.backend.apply(doc, received=epoch(at("10:00")) + 40)["result"], "duplicate")
        self.assertEqual(len(self.backend.pending()), 1)

    def test_availability_and_expiry_are_separate(self):
        for minute in ("10:00", "10:01", "10:02"):
            self.backend.apply(document(at(minute), apex="FAIL", tls_days=3))
        [row] = self.backend.list(at("10:02"))
        self.assertEqual([(i["check"], i["severity"]) for i in row["open_incidents"]],
                         [("availability", "CRITICAL"), ("certificate", "CRITICAL")])
        self.backend.apply(document(at("10:03"), tls_days=3))
        [row] = self.backend.list(at("10:03"))
        self.assertEqual([i["check"] for i in row["open_incidents"]], ["certificate"])


class Guards(unittest.TestCase):
    def setUp(self):
        self.backend = Backend(self)

    def apply_raw(self, payload):
        return self.backend.run("apply", stdin=json.dumps(payload))

    def test_invalid_input_exits_2(self):
        doc = document(at("10:00"))
        cases = {
            "probe id": {"probe_id": "../x", "received_at": epoch(at("10:00")), "document": doc},
            "receipt time": {"probe_id": "local-1", "received_at": "now", "document": doc},
            "domain path": {"probe_id": "local-1", "received_at": epoch(at("10:00")),
                            "document": dict(doc, domain="../../etc")},
            "slot in the future": {"probe_id": "local-1", "received_at": epoch(at("09:00")),
                                   "document": doc},
        }
        for label, payload in cases.items():
            with self.subTest(label):
                result = self.apply_raw(payload)
                self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse((self.backend.state / "domain" / "domains" / "..").exists()
                         and any((self.backend.state / "domain").glob("etc*")))

    def test_slot_older_than_two_days_is_ignored(self):
        result = self.backend.apply(document(at("10:00")), received=epoch(at("10:00")) + 3 * 86400)
        self.assertEqual(result["result"], "too_old")
        self.assertEqual(self.backend.list(at("10:00")), [])

    def test_reads(self):
        self.assertEqual(self.backend.list(at("10:00")), [])
        result = self.backend.run("show", DOMAIN, "--now", "1")
        self.assertEqual(result.returncode, 3)
        self.assertEqual(self.backend.run("show", "../etc").returncode, 2)

    def test_retention(self):
        self.backend.apply(document(at("10:00")))
        old = self.backend.domain_dir / "history" / "2026-11-01.jsonl"
        old.write_text("{}\n")
        pending = self.backend.state / "domain" / "notifications" / "pending"
        for index in range(205):
            (pending / f"{index:010d}-x-opened.json").write_text("{}")
        self.backend.apply(document(at("10:01")))
        self.assertFalse(old.exists())
        self.assertEqual(len(list(pending.glob("*.json"))), 200)
        self.assertFalse((pending / f"{0:010d}-x-opened.json").exists())

    def test_state_files_are_not_world_readable(self):
        self.backend.apply(document(at("10:00")))
        mode = (self.backend.domain_dir / "current.json").stat().st_mode & 0o777
        self.assertEqual(mode & 0o007, 0)


if __name__ == "__main__":
    unittest.main()
