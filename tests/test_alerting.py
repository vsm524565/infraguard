"""Alerting (Master 0.4.0): incidents, notifications, delivery, settings.

Runs the real engine against a temporary state directory, with a local
stand-in for the Telegram Bot API and a controlled clock.
Design: docs/architecture/alerting.md.
"""

import calendar
import hashlib
import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

MASTER_DIR = Path(__file__).resolve().parents[1] / "master"
sys.path.insert(0, str(MASTER_DIR))

import alert_config  # noqa: E402
import alert_engine  # noqa: E402
import alert_telegram  # noqa: E402
import operator_actions  # noqa: E402
from diagnostic_storage import DiagnosticStorage  # noqa: E402

TOKEN = "123456789:" + "A" * 35
CHAT = "-5377940301"
AGENT = "1b86fb62-3541-493c-b795-8623a51466e4"
T0 = calendar.timegm((2026, 11, 21, 0, 0, 0))


def iso(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


class FakeTelegram:
    """Local stand-in for api.telegram.org. `replies` is a list of
    (status, body) used in order; when empty, every call succeeds."""

    def __init__(self):
        self.sent = []
        self.paths = []
        self.replies = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.paths.append(self.path)

                if fake.replies:
                    status, reply = fake.replies.pop(0)
                else:
                    status, reply = 200, {"ok": True, "result": {"message_id": 1}}

                if status == 200 and reply.get("ok") and self.path.endswith("/sendMessage"):
                    fake.sent.append(body["text"])

                data = json.dumps(reply).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def stop(self):
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()


class AlertingTestCase(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.telegram = FakeTelegram()
        self.addCleanup(self.telegram.stop)
        patcher = patch.object(alert_telegram, "API_URL", self.telegram.url)
        patcher.start()
        self.addCleanup(patcher.stop)

        # The tests move the clock forward minutes at a time between
        # runs; only the gap test wants that reported.
        gap = patch.object(alert_engine, "GAP_THRESHOLD", 10 ** 9)
        gap.start()
        self.addCleanup(gap.stop)

        registry = self.state / "registry"
        registry.mkdir()
        (registry / AGENT).write_text(json.dumps({
            "agent_id": AGENT, "hostname": "infraguard-agent-ubuntu", "agent_status": "online"}))

        self.changes = self.state / "diagnostics" / AGENT / "changes" / "2026-11-21.jsonl"
        self.changes.parent.mkdir(parents=True)
        self.events = self.state / "events" / "agent-status.jsonl"
        self.events.parent.mkdir()
        self.settings = self.make_settings()
        self.now = T0
        self.log = io.StringIO()
        self.run_engine()  # first run: bootstrap with nothing wrong

    def make_settings(self, **overrides):
        values = dict(alert_config.DEFAULTS)
        values.update({
            "ALERT_CHANNELS": "telegram",
            "ALERT_TELEGRAM_TOKEN": TOKEN,
            "ALERT_TELEGRAM_CHAT_ID": CHAT,
            "ALERT_MASTER_NAME": "lab-master",
            "ALERT_REMINDER_INTERVAL": "0",
        })
        values.update(overrides)
        return alert_config.AlertSettings(values)

    # -- helpers ---------------------------------------------------------

    def run_engine(self, at=None, health_url=None):
        if at is not None:
            self.now = at

        with contextlib.redirect_stdout(self.log):
            alert_engine.AlertEngine(self.state, self.settings, now=self.now,
                                     health_url=health_url).run()

    def change(self, at, component, previous, new, metrics=None, delayed=False, items=None):
        record = {"agent_id": AGENT, "component": component, "previous_status": previous,
                  "new_status": new, "timestamp": iso(at), "recorded_at": iso(at),
                  "message_id": "m", "metrics": metrics or {}}
        if items is not None:
            record["previous_items"] = {}
            record["new_items"] = items
        if delayed:
            record["delivery"] = "delayed"
        with self.changes.open("a") as file:
            file.write(json.dumps(record) + "\n")

    def event(self, at, previous, new):
        with self.events.open("a") as file:
            file.write(json.dumps({"event_type": "agent_status_changed", "agent_id": AGENT,
                                   "previous_status": previous, "new_status": new,
                                   "timestamp": iso(at)}) + "\n")

    def services(self, at, previous, new, states, failed=0):
        metrics = {f"service_{name}": state for name, state in states.items()}
        metrics["failed_services"] = str(failed)
        self.change(at, "services", previous, new, metrics, items=states)

    def sent(self):
        return list(self.telegram.sent)

    def open_incidents(self):
        rows = []
        for path in (self.state / "alerts" / "incidents" / "open").glob("*.json"):
            incident = json.loads(path.read_text())
            if incident["state"] == "open":
                rows.append(incident)
        return rows


class IncidentTests(AlertingTestCase):

    def test_critical_notifies_at_once_and_resolves_once(self):
        self.change(T0 + 60, "disk", "OK", "CRITICAL", {"usage_percent": "93"})
        self.run_engine(T0 + 70)
        self.change(T0 + 1500, "disk", "CRITICAL", "OK", {"usage_percent": "40"})
        self.run_engine(T0 + 1510)
        self.run_engine(T0 + 1540)

        self.assertEqual(self.sent(), [
            "lab-master [CRITICAL] infraguard-agent-ubuntu: disk / at 93% since 00:01 UTC",
            "lab-master [RESOLVED] infraguard-agent-ubuntu: disk back to OK at 00:25 UTC (lasted 24 min)",
        ])

    def test_short_warning_is_not_sent(self):
        self.change(T0 + 60, "cpu", "OK", "WARNING", {"usage_percent": "75"})
        self.run_engine(T0 + 70)
        self.change(T0 + 300, "cpu", "WARNING", "OK", {"usage_percent": "5"})
        self.run_engine(T0 + 310)
        self.run_engine(T0 + 2000)

        self.assertEqual(self.sent(), [])

    def test_warning_sent_after_hold(self):
        self.change(T0 + 60, "memory", "OK", "WARNING", {"usage_percent": "75"})
        self.run_engine(T0 + 70)
        self.run_engine(T0 + 600)
        self.assertEqual(self.sent(), [])

        self.run_engine(T0 + 661)
        self.assertEqual(self.sent(), [
            "lab-master [WARNING] infraguard-agent-ubuntu: memory at 75% since 00:01 UTC"])

    def test_repeated_same_severity_does_not_restart_the_hold(self):
        # cron NOT_INSTALLED (WARNING) stays; nginx changes keep producing
        # services records that repeat cron's WARNING.
        self.services(T0 + 60, "OK", "WARNING", {"cron": "NOT_INSTALLED", "sshd": "RUNNING"})
        self.run_engine(T0 + 70)

        for minute in range(2, 12):
            state = "STOPPED" if minute % 2 else "RUNNING"
            self.services(T0 + minute * 60, "WARNING", "WARNING",
                          {"cron": "NOT_INSTALLED", "sshd": "RUNNING", "nginx": state})
            self.run_engine(T0 + minute * 60 + 5)

        self.assertIn("lab-master [WARNING] infraguard-agent-ubuntu: service cron not installed since 00:01 UTC",
                      self.sent())

    def test_each_service_is_its_own_incident(self):
        self.services(T0 + 60, "OK", "CRITICAL", {"cron": "STOPPED", "sshd": "RUNNING"})
        self.run_engine(T0 + 70)
        self.services(T0 + 120, "CRITICAL", "CRITICAL", {"cron": "STOPPED", "sshd": "STOPPED"})
        self.run_engine(T0 + 130)
        self.services(T0 + 180, "CRITICAL", "CRITICAL", {"cron": "RUNNING", "sshd": "STOPPED"})
        self.run_engine(T0 + 190)

        self.assertEqual(self.sent(), [
            "lab-master [CRITICAL] infraguard-agent-ubuntu: service cron stopped since 00:01 UTC",
            "lab-master [CRITICAL] infraguard-agent-ubuntu: service sshd stopped since 00:02 UTC",
            "lab-master [RESOLVED] infraguard-agent-ubuntu: service cron back to OK at 00:03 UTC (lasted 2 min)",
        ])
        self.assertEqual([i["kind"] for i in self.open_incidents()], ["services/sshd"])

    def test_failed_unit_elsewhere_is_one_incident(self):
        self.services(T0 + 60, "OK", "CRITICAL", {"cron": "RUNNING"}, failed=1)
        self.run_engine(T0 + 70)

        self.assertEqual(self.sent(), [
            "lab-master [CRITICAL] infraguard-agent-ubuntu: 1 failed systemd unit(s) since 00:01 UTC"])

    def test_delayed_problem_that_already_ended_is_one_late_notice(self):
        self.change(T0 + 60, "services", "OK", "CRITICAL",
                    {"service_cron": "STOPPED", "failed_services": "0"},
                    delayed=True, items={"cron": "STOPPED"})
        self.change(T0 + 180, "services", "CRITICAL", "OK",
                    {"service_cron": "RUNNING", "failed_services": "0"},
                    delayed=True, items={"cron": "RUNNING"})
        self.run_engine(T0 + 900)

        self.assertEqual(self.sent(), [
            "lab-master [REPORTED LATE] infraguard-agent-ubuntu: service cron stopped CRITICAL "
            "00:01 UTC to 00:03 UTC (resolved; the Master was unreachable)"])

    def test_critical_that_ended_before_a_run_is_still_sent_once(self):
        # Lab, round 2: Master down 6 minutes; the Agent delivered "cron
        # stopped" and "cron running" together, 4 minutes old, so not
        # marked delayed. Both reach alerting in one run.
        self.services(T0 + 60, "OK", "CRITICAL", {"cron": "STOPPED", "sshd": "RUNNING"})
        self.services(T0 + 180, "CRITICAL", "OK", {"cron": "RUNNING", "sshd": "RUNNING"})
        self.run_engine(T0 + 300)
        self.run_engine(T0 + 330)

        self.assertEqual(self.sent(), [
            "lab-master [CRITICAL] infraguard-agent-ubuntu: service cron stopped "
            "00:01 UTC to 00:03 UTC (2 min), already back to OK"])

    def test_warning_that_ended_after_its_hold_is_sent_once(self):
        self.change(T0 + 60, "memory", "OK", "WARNING", {"usage_percent": "75"})
        self.change(T0 + 60 + 900, "memory", "WARNING", "OK", {"usage_percent": "30"})
        self.run_engine(T0 + 1000)

        self.assertEqual(self.sent(), [
            "lab-master [WARNING] infraguard-agent-ubuntu: memory at 75% "
            "00:01 UTC to 00:16 UTC (15 min), already back to OK"])

    def test_warning_raised_to_critical_and_over_is_sent_as_critical(self):
        self.change(T0 + 60, "disk", "OK", "WARNING", {"usage_percent": "80"})
        self.change(T0 + 120, "disk", "WARNING", "CRITICAL", {"usage_percent": "95"})
        self.change(T0 + 180, "disk", "CRITICAL", "OK", {"usage_percent": "40"})
        self.run_engine(T0 + 200)

        self.assertEqual(len(self.sent()), 1)
        self.assertTrue(self.sent()[0].startswith("lab-master [CRITICAL] infraguard-agent-ubuntu: "))

    def test_offline_and_back_online(self):
        self.event(T0 + 400, "stale", "offline")
        self.run_engine(T0 + 410)
        self.event(T0 + 1000, "offline", "online")
        self.run_engine(T0 + 1010)

        # No last_seen in the registry here: the last heartbeat is taken
        # as 300 s before the offline decision.
        self.assertEqual(self.sent(), [
            "lab-master [OFFLINE] infraguard-agent-ubuntu: no heartbeat since 00:01 UTC",
            "lab-master [ONLINE] infraguard-agent-ubuntu: heartbeat back at 00:16 UTC (offline 15 min)",
        ])

    def test_offline_times_count_from_the_last_heartbeat(self):
        registry = self.state / "registry" / AGENT
        record = json.loads(registry.read_text())
        record["last_seen"] = iso(T0 + 85)
        registry.write_text(json.dumps(record))

        self.event(T0 + 400, "stale", "offline")
        self.run_engine(T0 + 410)
        self.event(T0 + 1000, "offline", "online")
        self.run_engine(T0 + 1010)

        self.assertEqual(self.sent(), [
            "lab-master [OFFLINE] infraguard-agent-ubuntu: no heartbeat since 00:01 UTC",
            "lab-master [ONLINE] infraguard-agent-ubuntu: heartbeat back at 00:16 UTC (offline 15 min)",
        ])

    def test_component_alerts_wait_while_the_server_is_offline(self):
        self.change(T0 + 60, "memory", "OK", "WARNING", {"usage_percent": "75"})
        self.run_engine(T0 + 70)
        self.event(T0 + 400, "stale", "offline")
        self.run_engine(T0 + 700)  # WARNING hold over, but the server is offline

        self.assertEqual([t.split(": ")[0] for t in self.sent()],
                         ["lab-master [OFFLINE] infraguard-agent-ubuntu"])

        self.event(T0 + 1000, "offline", "online")
        self.run_engine(T0 + 1010)

        self.assertEqual([t.split(" ")[1] for t in self.sent()],
                         ["[OFFLINE]", "[ONLINE]", "[WARNING]"])

    def test_stale_alone_does_not_alert(self):
        self.event(T0 + 150, "online", "stale")
        self.event(T0 + 200, "stale", "online")
        self.run_engine(T0 + 210)

        self.assertEqual(self.sent(), [])

    def test_crash_before_cursor_saved_sends_nothing_twice(self):
        self.change(T0 + 60, "disk", "OK", "CRITICAL", {"usage_percent": "93"})
        cursor = self.state / "alerts" / "cursor.json"
        before = cursor.read_bytes()
        self.run_engine(T0 + 70)

        cursor.write_bytes(before)  # as if the run stopped before saving it
        self.run_engine(T0 + 100)

        self.assertEqual(len(self.sent()), 1)

    def test_flapping_sends_one_notice_then_stable(self):
        at = T0 + 60
        for _ in range(4):
            self.change(at, "connectivity", "OK", "CRITICAL", {"dns_status": "FAILED"})
            self.run_engine(at + 5)
            self.change(at + 60, "connectivity", "CRITICAL", "OK", {"dns_status": "OK"})
            self.run_engine(at + 65)
            at += 120

        flapping = [text for text in self.sent() if "[FLAPPING]" in text]
        self.assertEqual(len(flapping), 1)
        count = len(self.sent())

        self.run_engine(at + 1900)
        self.assertEqual(len(self.sent()), count + 1)
        self.assertIn("[STABLE]", self.sent()[-1])
        self.assertIn("has been OK for 30 min", self.sent()[-1])

    def test_burst_becomes_one_summary(self):
        for index in range(25):
            agent = f"00000000-0000-0000-0000-{index:012d}"
            path = self.state / "diagnostics" / agent / "changes" / "2026-11-21.jsonl"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"agent_id": agent, "component": "disk", "previous_status": "OK",
                                        "new_status": "CRITICAL", "timestamp": iso(T0 + 60),
                                        "metrics": {"usage_percent": "95"}}) + "\n")
        self.run_engine(T0 + 70)

        self.assertEqual(len(self.sent()), 1)
        self.assertTrue(self.sent()[0].startswith("lab-master [SUMMARY] 25 alerts"))
        self.assertIn("... and 10 more", self.sent()[0])

    def test_gap_between_runs_is_reported(self):
        alert_engine.GAP_THRESHOLD = 300  # restored by the patch in setUp
        self.run_engine(T0 + 30)
        self.run_engine(T0 + 30 + 1560)

        self.assertEqual(self.sent(), [
            "lab-master [MASTER] Alerting was not running from 00:00 UTC to 00:26 UTC (26 min). "
            "Changes from that time arrive as results reported late."])

    def test_event_log_rotation_reads_the_rest_of_the_old_file(self):
        self.event(T0 + 400, "stale", "offline")
        cursor = json.loads((self.state / "alerts" / "cursor.json").read_text())
        self.assertNotIn("events/agent-status.jsonl", cursor["files"])  # file did not exist yet
        self.run_engine(T0 + 401)  # reads the offline event
        self.event(T0 + 900, "offline", "online")  # not read yet
        os.replace(self.events, Path(f"{self.events}.1"))
        self.event(T0 + 950, "online", "stale")
        self.run_engine(T0 + 960)

        self.assertEqual([t.split(": ")[0] for t in self.sent()], [
            "lab-master [OFFLINE] infraguard-agent-ubuntu", "lab-master [ONLINE] infraguard-agent-ubuntu"])

    def test_partly_written_line_waits_for_the_next_run(self):
        record = json.dumps({"agent_id": AGENT, "component": "disk", "previous_status": "OK",
                             "new_status": "CRITICAL", "timestamp": iso(T0 + 60),
                             "metrics": {"usage_percent": "93"}})
        with self.changes.open("a") as file:
            file.write(record[:20])
        self.run_engine(T0 + 70)
        self.assertEqual(self.sent(), [])

        with self.changes.open("a") as file:
            file.write(record[20:] + "\n")
        self.run_engine(T0 + 100)
        self.assertEqual(len(self.sent()), 1)

    def test_no_channel_records_but_sends_later(self):
        self.settings = self.make_settings(ALERT_CHANNELS="")
        self.change(T0 + 60, "disk", "OK", "CRITICAL", {"usage_percent": "93"})
        self.run_engine(T0 + 70)
        self.assertEqual(len(self.open_incidents()), 1)
        self.assertEqual(self.sent(), [])

        self.settings = self.make_settings()
        self.run_engine(T0 + 100)
        self.assertEqual(len(self.sent()), 1)

    def test_silenced_agent_is_notified_after_the_silence(self):
        silences = self.state / "alerts" / "silences.json"
        silences.write_text(json.dumps({"silences": [{"agent_id": AGENT, "until": iso(T0 + 600)}]}))
        self.change(T0 + 60, "disk", "OK", "CRITICAL", {"usage_percent": "93"})
        self.run_engine(T0 + 70)
        self.assertEqual(self.sent(), [])

        self.run_engine(T0 + 610)
        self.assertEqual(len(self.sent()), 1)

    def test_receiver_not_answering_twice_alerts(self):
        url = "http://127.0.0.1:9/api/v1/health"  # nothing listens on port 9
        self.run_engine(T0 + 30, health_url=url)
        self.assertEqual(self.sent(), [])
        self.run_engine(T0 + 60, health_url=url)

        self.assertEqual(self.sent(), [
            "lab-master [CRITICAL] lab-master: Master receiver not responding since 00:01 UTC"])


class AcknowledgementTests(AlertingTestCase):
    """The engine and the operator's acknowledge action on one incident:
    an acknowledgement stops reminders for its episode, survives engine
    runs, and a reopened episode starts unacknowledged."""

    def setUp(self):
        super().setUp()
        self.settings = self.make_settings(ALERT_REMINDER_INTERVAL="3600")
        (self.state / "alerts" / "audit").mkdir()

    def acknowledge(self, at):
        incident = self.open_incidents()[0]
        path = self.state / "alerts" / "incidents" / "open" / f"{incident['id']}.json"
        revision = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
        status, body = operator_actions.acknowledge(self.state, incident["id"], revision, 4242, now=at)
        self.assertEqual((status, body["changed"]), (200, True))
        return incident["id"]

    def record(self, incident_id):
        path = self.state / "alerts" / "incidents" / "open" / f"{incident_id}.json"
        return json.loads(path.read_text())

    def reminders(self):
        return [text for text in self.sent() if "[STILL CRITICAL]" in text]

    def test_unacknowledged_incident_is_reminded(self):
        self.change(T0 + 60, "disk", "OK", "CRITICAL", {"usage_percent": "93"})
        self.run_engine(T0 + 70)
        self.run_engine(T0 + 3700)
        self.assertEqual(len(self.reminders()), 1)

    def test_acknowledged_incident_is_not_reminded_and_keeps_its_acknowledgement(self):
        self.change(T0 + 60, "disk", "OK", "CRITICAL", {"usage_percent": "93"})
        self.run_engine(T0 + 70)
        incident_id = self.acknowledge(T0 + 100)
        self.run_engine(T0 + 3700)
        self.run_engine(T0 + 7400)

        self.assertEqual(self.reminders(), [])
        record = self.record(incident_id)
        self.assertEqual((record["acknowledged"], record["acknowledged_by"]["uid"],
                          record["acknowledged_at"]), (True, 4242, T0 + 100))

    def test_reopened_episode_is_unacknowledged_and_reminded_again(self):
        self.change(T0 + 60, "disk", "OK", "CRITICAL", {"usage_percent": "93"})
        self.run_engine(T0 + 70)
        incident_id = self.acknowledge(T0 + 100)
        self.change(T0 + 600, "disk", "CRITICAL", "OK", {"usage_percent": "40"})
        self.run_engine(T0 + 610)
        self.change(T0 + 900, "disk", "OK", "CRITICAL", {"usage_percent": "95"})   # within 30 min
        self.run_engine(T0 + 910)

        record = self.record(incident_id)                     # the same incident, reopened
        self.assertEqual(record["state"], "open")
        self.assertIs(record["acknowledged"], False)
        self.assertNotIn("acknowledged_by", record)
        self.assertNotIn("acknowledged_at", record)
        audit = (self.state / "alerts" / "audit" / "operator-actions.jsonl").read_text().splitlines()
        self.assertEqual(len(audit), 1)                       # the earlier event is kept

        self.run_engine(T0 + 910 + 3700)
        self.assertEqual(len(self.reminders()), 1)


class BootstrapTests(AlertingTestCase):

    def test_first_run_opens_current_problems_not_history(self):
        state = Path(tempfile.mkdtemp(dir=self.state))
        latest = state / "diagnostics" / AGENT / "latest"
        latest.mkdir(parents=True)
        (latest / "disk.json").write_text(json.dumps({"result": {
            "component": "disk", "timestamp": iso(T0 - 3600), "status": "CRITICAL",
            "metrics": {"usage_percent": "97"}}}))
        changes = state / "diagnostics" / AGENT / "changes"
        changes.mkdir()
        (changes / "2026-11-20.jsonl").write_text(json.dumps({
            "agent_id": AGENT, "component": "cpu", "previous_status": "OK",
            "new_status": "CRITICAL", "timestamp": iso(T0 - 7200), "metrics": {}}) + "\n")

        with contextlib.redirect_stdout(self.log):
            alert_engine.AlertEngine(state, self.settings, now=T0).run()

        self.assertEqual(self.sent(), [
            "lab-master [CRITICAL] 1b86fb62: disk / at 97% since 2026-11-20 23:00 UTC"])


class DeliveryTests(AlertingTestCase):

    def test_retryable_failure_keeps_order_and_retries(self):
        self.telegram.replies = [(502, {"ok": False, "description": "Bad Gateway"})]
        self.change(T0 + 60, "disk", "OK", "CRITICAL", {"usage_percent": "93"})
        self.change(T0 + 61, "cpu", "OK", "CRITICAL", {"usage_percent": "99"})
        self.run_engine(T0 + 70)
        self.assertEqual(self.sent(), [])
        self.assertIn("[WARN] telegram: delivery failing", self.log.getvalue())

        self.run_engine(T0 + 80)   # before the 30 s backoff: nothing sent
        self.assertEqual(self.sent(), [])

        self.run_engine(T0 + 101)
        self.assertEqual([t.split(": ")[1][:4] for t in self.sent()], ["disk", "cpu "])
        self.assertIn("[INFO] telegram: delivery restored.", self.log.getvalue())

    def test_rate_limit_waits_as_told(self):
        self.telegram.replies = [(429, {"ok": False, "description": "Too Many Requests",
                                        "parameters": {"retry_after": 200}})]
        self.change(T0 + 60, "disk", "OK", "CRITICAL", {"usage_percent": "93"})
        self.run_engine(T0 + 70)
        self.run_engine(T0 + 200)
        self.assertEqual(self.sent(), [])

        self.run_engine(T0 + 271)
        self.assertEqual(len(self.sent()), 1)

    def test_group_migration_is_explained_once_without_the_token(self):
        reply = (400, {"ok": False, "description": "Bad Request: group chat was upgraded to a supergroup chat",
                       "parameters": {"migrate_to_chat_id": -1001234567890}})
        self.telegram.replies = [reply, reply]
        self.change(T0 + 60, "disk", "OK", "CRITICAL", {"usage_percent": "93"})
        self.run_engine(T0 + 70)
        self.run_engine(T0 + 70 + 3601)

        output = self.log.getvalue()
        self.assertEqual(output.count("supergroup with chat ID -1001234567890"), 1)
        self.assertNotIn(TOKEN, output)
        self.assertEqual(self.sent(), [])

    def test_notification_older_than_a_day_is_dropped(self):
        self.telegram.replies = [(502, {"ok": False})] * 50
        self.change(T0 + 60, "disk", "OK", "CRITICAL", {"usage_percent": "93"})
        self.run_engine(T0 + 70)
        self.run_engine(T0 + 70 + 86401)

        self.assertIn("dropped", self.log.getvalue())
        self.assertEqual(list((self.state / "alerts" / "outbox" / "telegram").glob("*.json")), [])

    def test_unreachable_telegram_error_has_no_token(self):
        with patch.object(alert_telegram, "API_URL", "http://127.0.0.1:9"):
            with self.assertRaises(alert_telegram.TelegramError) as caught:
                alert_telegram.send_message(TOKEN, CHAT, "x", timeout=2)

        self.assertTrue(caught.exception.retryable)
        self.assertNotIn(TOKEN, caught.exception.description)


class SettingsTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "alerting.conf"

    def test_missing_file_means_no_channel(self):
        settings = alert_config.load(self.path)
        self.assertEqual(settings.channels, ())
        self.assertEqual(settings.warning_hold, 600)

    def test_save_is_private_and_reads_back(self):
        alert_config.save({"ALERT_CHANNELS": "telegram", "ALERT_TELEGRAM_TOKEN": TOKEN,
                           "ALERT_TELEGRAM_CHAT_ID": CHAT, "ALERT_MASTER_NAME": "lab master"},
                          self.path)

        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o640)
        settings = alert_config.load(self.path)
        self.assertEqual((settings.channels, settings.telegram_chat_id, settings.master_name),
                         (("telegram",), CHAT, "lab master"))

    def test_invalid_values_are_refused(self):
        cases = [
            {"ALERT_CHANNELS": "email"},
            {"ALERT_CHANNELS": "telegram", "ALERT_TELEGRAM_TOKEN": "nope", "ALERT_TELEGRAM_CHAT_ID": CHAT},
            {"ALERT_CHANNELS": "telegram", "ALERT_TELEGRAM_TOKEN": TOKEN, "ALERT_TELEGRAM_CHAT_ID": "abc"},
            {"ALERT_WARNING_HOLD": "-1"},
            {"ALERT_HEARTBEAT_URL": "http://insecure.example"},
            {"ALERT_MASTER_NAME": 'a"b'},
        ]
        for values in cases:
            with self.subTest(values=values):
                with self.assertRaises(alert_config.ConfigError):
                    alert_config.save(values, self.path)
        self.assertFalse(self.path.exists())

    def test_installer_default_file_parses(self):
        installer = (MASTER_DIR.parent / "master-installer" / "install.sh").read_text()
        body = installer.split("<<'ALERTING'\n", 1)[1].split("\nALERTING\n", 1)[0]
        self.path.write_text(body + "\n")

        settings = alert_config.load(self.path)
        self.assertEqual(settings.channels, ())
        self.assertEqual(set(alert_config.parse(body)), set(alert_config.DEFAULTS))


class StorageTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.storage = DiagnosticStorage(Path(temp.name))
        self.changes = Path(temp.name) / "diagnostics" / AGENT / "changes"
        self.count = 0

    def store(self, status, services):
        self.count += 1
        metrics = {f"service_{k}": v for k, v in services.items()}
        metrics["failed_services"] = "0"
        message = {"agent_id": AGENT, "message_id": f"id-{self.count}",
                   "timestamp": iso(T0 + self.count),
                   "payload": {"result": {"component": "services", "timestamp": iso(T0 + self.count),
                                          "status": status, "metrics": metrics}}}
        self.storage.store(AGENT, message)

    def records(self):
        lines = []
        for path in sorted(self.changes.glob("*.jsonl")):
            lines += [json.loads(line) for line in path.read_text().splitlines()]
        return lines

    def test_item_change_recorded_although_status_unchanged(self):
        self.store("CRITICAL", {"cron": "STOPPED", "sshd": "RUNNING"})
        self.store("CRITICAL", {"cron": "STOPPED", "sshd": "STOPPED"})
        self.store("CRITICAL", {"cron": "STOPPED", "sshd": "STOPPED"})

        records = self.records()
        self.assertEqual(len(records), 2)  # first (not OK) and the sshd change
        self.assertEqual(records[0]["previous_status"], None)
        self.assertEqual(records[1]["previous_items"], {"cron": "STOPPED", "sshd": "RUNNING"})
        self.assertEqual(records[1]["new_items"], {"cron": "STOPPED", "sshd": "STOPPED"})

    def test_first_ok_result_is_not_recorded(self):
        self.store("OK", {"cron": "RUNNING"})
        self.assertFalse(self.changes.exists() and any(self.changes.iterdir()))


class HealthEndpointTests(unittest.TestCase):

    def test_health_answers_and_other_paths_do_not(self):
        import receiver
        from http.client import HTTPConnection

        server = HTTPServer(("127.0.0.1", 0), receiver.InfraGuardHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def get(path):
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                connection.request("GET", path)
                response = connection.getresponse()
                return response.status, json.loads(response.read())
            finally:
                connection.close()

        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(get("/api/v1/health"), (200, {"status": "ok"}))
            self.assertEqual(get("/api/v1/messages")[0], 404)


if __name__ == "__main__":
    unittest.main()
