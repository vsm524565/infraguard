"""Local domain lifecycle: panel Save to the panel's domain read.

One chain per test, every hop real except the probe's network checks:

    authenticated panel Save  (master/panel/app.py, domain_writes.py,
                               domain_setup_save.py; temporary config)
 -> domain-monitor/domain-dispatch.sh run --config <saved file> --now <slot>
 -> stand-in probe (prints tests/domain_documents.document for the slot,
                    checks and --config-revision the dispatcher passes)
 -> domain-monitor/domain-submit.py (signed with a real Ed25519 key)
 -> Master receiver (master/receiver.py -> domain_bridge -> domain-backend.sh)
 -> operator API on a temporary Unix socket (master/operator_api.py)
 -> panel gateway -> authenticated GET /api/v1/operator/domains[/<domain>]

Everything is under temporary directories and on 127.0.0.1. No real DNS,
HTTPS, RDAP, Telegram, cron, packaging or live paths are touched. The
read clock is pinned per read (operator_api.OperatorView is given `now`),
so freshness is judged without waiting. Slots are real minutes just before
the test started, because the receiver checks signatures against the real
clock. What is and is not verified: docs/architecture/panel-domain-lifecycle.md.

    python3 -m unittest tests.test_panel_domain_lifecycle -v
"""

import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "master"))
sys.path.insert(0, str(ROOT / "master" / "panel"))
sys.path.insert(0, str(ROOT / "tests"))

import app as panel_app  # noqa: E402
import auth  # noqa: E402
import domain_bridge  # noqa: E402
import domain_setup_save  # noqa: E402
import domain_writes  # noqa: E402
import operator_api  # noqa: E402
import operator_view  # noqa: E402
import panel_gateway  # noqa: E402
from domain_documents import DOMAIN, epoch, iso  # noqa: E402
from test_domain_bridge import DISPATCH, SUBMIT, Master, Probe, current_slot  # noqa: E402
from test_panel_auth import FAST, ORIGIN, PASSWORD, USER, Clock  # noqa: E402
from test_panel_domain_save import SaveCase, envelope  # noqa: E402

DOMAINS = "/api/v1/operator/domains"
DETAIL = f"{DOMAINS}/{DOMAIN}"
# The hourly http (:15) and mail_dns (:30) checks are switched off in the
# saved draft: the shared document fixture has no rows for them, and they
# would otherwise fall into the dispatcher's 10-minute grace window at some
# wall-clock minutes. dns, https (every minute), tls (:00) and registration
# (09:00) keep their defaults; the fixture covers all four.
SAVE_BODY = envelope(DOMAIN, checks={"http": {"enabled": False},
                                     "mail_dns": {"enabled": False}})

# Prints a contract-valid document for the --slot, --checks and
# --config-revision the dispatcher passes. The apex outcome comes from a
# control file, and every document printed is also kept in a capture
# directory, so a test can replay exactly what was delivered.
STAND_IN_PROBE = f"""#!/usr/bin/env python3
import json, os, sys
sys.path.insert(0, {str(ROOT)!r})
from tests.domain_documents import document
args = sys.argv[1:]
def arg(name):
    return args[args.index(name) + 1] if name in args else None
slot, checks = arg("--slot"), tuple(arg("--checks").split(","))
revision = arg("--config-revision")
apex = open(os.environ["LIFECYCLE_APEX"]).read().strip()
doc = document(slot, apex=apex, checks=checks,
               revision=None if revision is None else int(revision))
text = json.dumps(doc)
name = slot.replace(":", "") + "-" + "-".join(checks) + ".json"
with open(os.path.join(os.environ["LIFECYCLE_CAPTURE"], name), "w") as out:
    out.write(text)
print(text)
"""


class Lifecycle(SaveCase):
    """A panel with saving enabled, a real operator API on the Master's
    state, a receiver, a registered probe and the real dispatcher."""

    def setUp(self):  # replaces SaveCase.setUp: real operator API, not Upstream
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.etc, self.state_dir = self.root / "etc", self.root / "state"
        self.etc.mkdir()
        self.state_dir.mkdir()
        self.config = self.etc / "domains.json"
        quiet = patch.object(domain_setup_save, "log_error")
        quiet.start()
        self.addCleanup(quiet.stop)

        self.master = Master(self)
        self.probe = Probe(self, self.master)

        # The read clock: None reads at real time, a number pins the read.
        self.read_now = None
        real_view = operator_view.OperatorView
        clocked = patch.object(operator_api, "OperatorView",
                               lambda state_dir: real_view(state_dir, now=self.read_now))
        clocked.start()
        self.addCleanup(clocked.stop)
        socket_path = self.root / "operator.sock"
        self.operator = operator_api.OperatorServer(str(socket_path), str(self.master.state))
        op_thread = threading.Thread(target=self.operator.serve_forever, daemon=True)
        op_thread.start()
        self.addCleanup(self.operator.server_close)
        self.addCleanup(op_thread.join, 5)
        self.addCleanup(self.operator.shutdown)

        self.clock = Clock()
        stored = auth.parse_hash(auth.hash_password(PASSWORD, **FAST))
        self.app = panel_app.PanelApp(
            ORIGIN, USER, stored, panel_gateway.PanelGateway(str(socket_path), timeout=30),
            sessions=auth.SessionStore(idle_timeout=600, lifetime=3600, clock=self.clock),
            throttle=auth.LoginThrottle(per_client=3, overall=10, window=300, clock=self.clock),
            allow_http_origin=True, body_deadline=self.body_deadline,
            writer=domain_writes.DomainWriter(str(self.config), str(self.state_dir)))
        self.server = panel_app.PanelServer(("127.0.0.1", 0), self.app, None)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]

        stand_in = self.probe.dir / "probe"
        stand_in.write_text(STAND_IN_PROBE)
        stand_in.chmod(0o755)
        self.apex = self.probe.dir / "apex"
        self.apex.write_text("PASS")
        self.capture = self.probe.dir / "capture"
        self.capture.mkdir()
        self.dispatch_env = {**self.probe.env,
                             "INFRAGUARD_STATE_DIR": str(self.probe.dir / "state"),
                             "INFRAGUARD_DOMAIN_PROBE": str(stand_in),
                             "INFRAGUARD_DOMAIN_SUBMITTER": str(SUBMIT),
                             "LIFECYCLE_APEX": str(self.apex),
                             "LIFECYCLE_CAPTURE": str(self.capture)}
        self.token, self.csrf = self.session()

    # -- helpers -------------------------------------------------------------

    def read(self, path, at=None):
        """An authenticated panel read through the gateway, at a pinned
        read time (epoch seconds) or the real clock."""
        self.read_now = at
        try:
            status, _, data = self.call("GET", path, token=self.token)
        finally:
            self.read_now = None
        return status, json.loads(data)

    def dispatch(self, slot, apex="PASS"):
        self.apex.write_text(apex)
        result = subprocess.run([str(DISPATCH), "run", "-v", "--config", str(self.config),
                                 "--now", slot], capture_output=True, text=True,
                                env=self.dispatch_env, timeout=120, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("ERROR", result.stderr)
        self.assertEqual(list((self.probe.dir / "state" / "domain" / "spool").glob("*.json")), [],
                         "every document was delivered")
        return result

    def captured(self, slot):
        stamp = slot.replace(":", "")
        return [json.loads(p.read_text()) for p in sorted(self.capture.glob(f"{stamp}-*.json"))]

    def save_domain(self):
        status, _, body = self.save(self.token, self.csrf, SAVE_BODY)
        self.assertEqual((status, body["save"]["status"], body["save"]["revision"]),
                         (200, "saved", 1), body)
        return body


# ----------------------------------------------------------------------
# Save -> configured but unobserved -> first observation -> duplicates
# ----------------------------------------------------------------------

class SaveToFirstObservation(Lifecycle):

    def test_save_dispatch_ingest_and_read(self):
        slot = current_slot(-1)
        at = epoch(slot) + 30

        # Before anything: nothing configured, nothing observed.
        self.assertEqual(self.state(self.token)[2]["domains"], [])
        self.assertEqual(self.read(DOMAINS, at), (200, {"api_version": "1", "domains": [],
                                                         "next_cursor": None}))

        # Save: configured at revision 1, still unobserved on the operator read.
        self.save_domain()
        config = json.loads(self.config.read_text())
        self.assertEqual((config["revision"], [d["domain"] for d in config["domains"]]),
                         (1, [DOMAIN]))
        _, _, listed = self.state(self.token)
        self.assertEqual((listed["revision"], listed["domains"]), (1, [DOMAIN]))
        self.assertEqual(self.read(DOMAINS, at)[1]["domains"], [])
        status, body = self.read(DETAIL, at)
        self.assertEqual((status, body["error"]["code"]), (404, "not_found"))

        # Duplicate save (same request ID): no new revision, bytes unchanged.
        before = self.config.read_bytes()
        status, _, again = self.save(self.token, self.csrf, SAVE_BODY)
        self.assertEqual((status, again["save"]["status"], again["save"]["revision"]),
                         (200, "duplicate", 1))
        self.assertEqual(self.config.read_bytes(), before)

        # The dispatcher runs on the saved file; the probe gets its revision.
        result = self.dispatch(slot)
        self.assertRegex(result.stderr, r"INFO domain-dispatch: [12] document\(s\) delivered")
        delivered = self.captured(slot)
        self.assertTrue(delivered)
        self.assertEqual({d["config_revision"] for d in delivered}, {1})
        self.assertIn("https", delivered[0]["checks"])

        # First observation through the authenticated panel read.
        status, body = self.read(DOMAINS, at)
        self.assertEqual(status, 200, body)
        [row] = body["domains"]
        self.assertEqual((row["domain"], row["primary"]["status"], row["primary"]["slot"],
                          row["freshness"], row["open_incidents"]),
                         (DOMAIN, "UP", slot, "fresh", []))
        status, detail = self.read(DETAIL, at)
        self.assertEqual(status, 200, detail)
        checks = detail["domain"]["checks"]
        self.assertTrue(checks)
        self.assertEqual({c["config_revision"] for c in checks}, {1})
        self.assertEqual({c["probe_label"] for c in checks}, {"local"})

        # Duplicate ingestion: the same signed document again is "duplicate"
        # (raw POST), the submitter treats it as delivered (exit 0), and the
        # read is unchanged, received_at included.
        https_doc = next(d for d in delivered if "https" in d["checks"])
        status, answer = self.master.post(self.probe.signed(json.dumps(https_doc)))
        self.assertEqual((status, answer["status"]), (200, "duplicate"))
        resent = self.probe.submit(https_doc)
        self.assertEqual(resent.returncode, 0, resent.stderr)
        # A second dispatcher run for the same slot changes nothing either.
        self.dispatch(slot)
        self.assertEqual(self.read(DETAIL, at), (200, detail))


# ----------------------------------------------------------------------
# Failure -> incident -> recovery -> staleness
# ----------------------------------------------------------------------

class FailureRecoveryStaleness(Lifecycle):

    def test_down_three_slots_opens_then_recovers_then_goes_stale(self):
        self.save_domain()
        # One captured minute, so a rollover between slots cannot leave a gap.
        base = epoch(current_slot())
        slots = [iso(base + k * 60) for k in (-5, -4, -3, -2, -1)]

        self.dispatch(slots[0])                                  # UP
        for slot in slots[1:4]:                                  # 3 x DOWN
            self.dispatch(slot, apex="FAIL")
        at = epoch(slots[3]) + 30
        _, body = self.read(DOMAINS, at)
        [row] = body["domains"]
        self.assertEqual((row["primary"]["status"], row["primary"]["consecutive_failed"],
                          row["primary"]["last_success_slot"]),
                         ("DOWN", 3, slots[0]))
        self.assertEqual(len(row["open_incidents"]), 1, row)
        _, detail = self.read(DETAIL, at)
        [incident] = detail["domain"]["incidents"]["open"]
        self.assertEqual((incident["check"], incident["condition"], incident["since_slot"]),
                         ("availability", "active", slots[1]))

        self.dispatch(slots[4])                                  # recovery
        at = epoch(slots[4]) + 30
        _, body = self.read(DOMAINS, at)
        [row] = body["domains"]
        self.assertEqual((row["primary"]["status"], row["primary"]["consecutive_failed"],
                          row["freshness"], row["open_incidents"]),
                         ("UP", 0, "fresh", []))
        _, detail = self.read(DETAIL, at)
        self.assertEqual(detail["domain"]["incidents"]["open"], [])
        [recent] = detail["domain"]["incidents"]["recent"]
        self.assertEqual((recent["incident_id"], recent["condition"], recent["recovered_slot"]),
                         (incident["incident_id"], "recovered", slots[4]))

        # Staleness without waiting: the read clock moves past the third
        # expected HTTPS slot plus the backend's grace (180 s + 120 s).
        last_https = epoch(slots[4])
        for offset, expected in ((300, "fresh"), (301, "stale"), (3600, "stale")):
            with self.subTest(offset=offset):
                _, body = self.read(DOMAINS, last_https + offset)
                self.assertEqual(body["domains"][0]["freshness"], expected)
        _, detail = self.read(DETAIL, last_https + 3600)
        https = next(c for c in detail["domain"]["checks"] if c["check"] == "https")
        self.assertEqual(https["freshness"], "stale")
        self.assertEqual(detail["domain"]["primary"]["status"], "UP",
                         "stale state keeps the last observed status")


if __name__ == "__main__":
    unittest.main()
