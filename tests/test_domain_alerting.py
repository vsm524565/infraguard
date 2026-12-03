"""Domain availability notifications through the Master alerting path.

master/domain-backend.sh queues notification work; the alert engine
(master/alert_engine.py) picks it up and sends it with the Agent alerts,
here to the local Telegram stand-in from tests/test_alerting.py.

    python3 -m unittest tests.test_domain_alerting -v
"""

import contextlib
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.domain_documents import document, epoch
from tests.test_alerting import CHAT, TOKEN, FakeTelegram, alert_config, alert_engine, \
    alert_telegram

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "master" / "domain-backend.sh"
DAY = "2026-11-21"


def slot(hhmm):
    return f"{DAY}T{hhmm}:00Z"


class DomainAlerts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        self.telegram = FakeTelegram()
        self.addCleanup(self.telegram.stop)
        for target, value in ((alert_telegram, ("API_URL", self.telegram.url)),
                              (alert_engine, ("GAP_THRESHOLD", 10 ** 9))):
            patcher = patch.object(target, *value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.settings = self.make_settings()

    @staticmethod
    def make_settings(channels="telegram"):
        return alert_config.AlertSettings({
            "ALERT_CHANNELS": channels, "ALERT_TELEGRAM_TOKEN": TOKEN,
            "ALERT_TELEGRAM_CHAT_ID": CHAT, "ALERT_MASTER_NAME": "lab-master"})

    def apply(self, hhmm, apex, **options):
        doc = document(slot(hhmm), apex=apex, **options)
        result = subprocess.run(
            [str(BACKEND), "apply"], capture_output=True, text=True, timeout=60, check=True,
            env={**os.environ, "INFRAGUARD_MASTER_STATE_DIR": str(self.state)},
            input=json.dumps({"probe_id": "local-1", "received_at": epoch(doc["slot"]) + 20,
                              "document": doc}))
        return json.loads(result.stdout)

    def outage(self):
        for hhmm in ("10:00", "10:01", "10:02"):
            self.apply(hhmm, "FAIL")

    def run_engine(self, hhmm, settings=None):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            alert_engine.AlertEngine(self.state, settings or self.settings,
                                     now=epoch(slot(hhmm)) + 30).run()
        return output.getvalue()

    @property
    def pending(self):
        return sorted((self.state / "domain" / "notifications" / "pending").glob("*.json"))

    def test_outage_and_recovery_are_sent_once(self):
        self.outage()
        self.run_engine("10:02")
        self.assertEqual(len(self.telegram.sent), 1)
        self.assertTrue(self.telegram.sent[0].startswith(
            "lab-master [DOMAIN] vivekshyamm.com is DOWN"))
        self.assertIn("Expected HTTP 200, got HTTP 503", self.telegram.sent[0])
        self.assertEqual(self.pending, [])

        self.run_engine("10:03")
        self.assertEqual(len(self.telegram.sent), 1)

        self.apply("10:04", "PASS")
        self.run_engine("10:04")
        self.assertEqual(len(self.telegram.sent), 2)
        self.assertIn("is UP again at 10:04 UTC after 4 min", self.telegram.sent[1])

    def test_certificate_expiry_open_escalate_renew(self):
        for hhmm, days in (("10:00", 29), ("11:00", 20), ("12:00", 6), ("13:00", 89)):
            self.apply(hhmm, "PASS", tls_days=days)
            self.run_engine(hhmm)
        self.assertEqual(len(self.telegram.sent), 3)
        opened, escalated, renewed = self.telegram.sent
        self.assertTrue(opened.startswith("lab-master [DOMAIN] WARNING vivekshyamm.com: "
                                          "the TLS certificate of vivekshyamm.com expires in 29 days"))
        self.assertIn("[DOMAIN] CRITICAL vivekshyamm.com", escalated)
        self.assertIn("(was WARNING)", escalated)
        self.assertIn("was renewed", renewed)
        self.assertEqual(self.pending, [])

    def test_backend_notes_name_their_domain_and_follow_saved_routes(self):
        """The real backend's notes carry "domain" (no backend change), and
        the engine routes them by the saved preferences (runtime B1)."""
        import domain_notifications
        self.outage()
        self.assertEqual(json.loads(self.pending[0].read_text())["domain"], "vivekshyamm.com")
        store = self.state / "domain-setup" / domain_notifications.STORE_DIR
        store.mkdir(parents=True)
        custom = "-1002223334445"
        (store / domain_notifications.STORE_FILE).write_text(json.dumps({
            "schema": domain_notifications.SCHEMA, "schema_version": 1,
            "domains": {"vivekshyamm.com": {"revision": 1, "mode": "telegram",
                                            "connection": "default",
                                            "destination": {"kind": "chat", "chat_id": custom}}}}))
        output = self.run_engine("10:02")
        self.assertEqual(self.telegram.chats, [custom])
        self.assertIn("vivekshyamm.com is DOWN", self.telegram.sent[0])
        self.assertEqual(self.pending, [])
        self.assertNotIn(custom.lstrip("-"), output)

    def test_waits_without_a_channel(self):
        self.outage()
        self.run_engine("10:02", settings=self.make_settings(channels=""))
        self.assertEqual(len(self.pending), 1)
        self.run_engine("10:03")
        self.assertEqual(len(self.telegram.sent), 1)

    def test_waits_while_every_server_is_silenced(self):
        alerts = self.state / "alerts"
        alerts.mkdir(parents=True)
        until = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch(slot("10:10"))))
        (alerts / "silences.json").write_text(json.dumps(
            {"silences": [{"agent_id": "*", "until": until}]}))
        self.outage()
        self.run_engine("10:02")
        self.assertEqual((self.telegram.sent, len(self.pending)), ([], 1))
        self.run_engine("10:11")
        self.assertEqual(len(self.telegram.sent), 1)

    def test_agent_silence_does_not_cover_domains(self):
        alerts = self.state / "alerts"
        alerts.mkdir(parents=True)
        until = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch(slot("11:00"))))
        (alerts / "silences.json").write_text(json.dumps(
            {"silences": [{"agent_id": "1b86fb62-3541-493c-b795-8623a51466e4", "until": until}]}))
        self.outage()
        self.run_engine("10:02")
        self.assertEqual(len(self.telegram.sent), 1)

    def test_old_and_broken_items_are_removed(self):
        self.outage()
        [path] = self.pending
        broken = path.with_name("0000000001-broken.json")
        broken.write_text("{not json")
        output = self.run_engine("10:02")
        self.assertIn("unreadable notification 0000000001-broken.json removed", output)
        self.assertEqual(len(self.telegram.sent), 1)

        self.apply("10:05", "PASS")
        self.run_engine("10:05")
        self.assertEqual(len(self.telegram.sent), 2)

    def test_stale_notification_is_dropped(self):
        self.outage()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            alert_engine.AlertEngine(self.state, self.settings,
                                     now=epoch(slot("10:02")) + 2 * 86400).run()
        self.assertIn("dropped, older than 24 h", output.getvalue())
        self.assertEqual((self.telegram.sent, self.pending), ([], []))

    def test_crash_after_queueing_does_not_send_twice(self):
        self.outage()

        def crash(_engine):
            raise RuntimeError("crash between outbox write and cleanup")

        with patch.object(alert_engine.AlertEngine, "_remove_domain_handled", crash):
            with self.assertRaises(RuntimeError), contextlib.redirect_stdout(io.StringIO()):
                alert_engine.AlertEngine(self.state, self.settings,
                                         now=epoch(slot("10:02")) + 30).run()
        self.assertEqual(self.telegram.sent, [])
        self.assertEqual(len(self.pending), 1)
        self.run_engine("10:03")
        self.assertEqual(len(self.telegram.sent), 1)
        self.assertEqual(self.pending, [])


if __name__ == "__main__":
    unittest.main()
