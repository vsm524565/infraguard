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
import operator_view  # noqa: E402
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
        self.chats = []      # chat_id of each sent message, in order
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
                    fake.chats.append(body["chat_id"])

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

    def test_unavailable_failed_unit_check_stays_separate_from_monitored_service(self):
        metrics = {"service_cron": "STOPPED", "failed_services": "unavailable"}
        self.assertEqual(alert_engine.conditions("services", "CRITICAL", metrics), {
            "services/cron": ("CRITICAL", "service cron stopped"),
            "services": ("WARNING", "failed systemd unit check unavailable"),
        })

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


class CloseTests(AlertingTestCase):
    """The engine and the operator's close action (operator contract,
    "Close an incident"): a closed occurrence keeps its ID while active,
    gets no reminders, keeps the usual notifications, never reopens, and
    only a problem observed after its recovery starts a new incident."""

    def setUp(self):
        super().setUp()
        self.settings = self.make_settings(ALERT_REMINDER_INTERVAL="3600")
        (self.state / "alerts" / "audit").mkdir()

    def path(self, incident_id):
        return self.state / "alerts" / "incidents" / "open" / f"{incident_id}.json"

    def record(self, incident_id):
        return json.loads(self.path(incident_id).read_text())

    def close(self, at, kind="disk", reason="replacing the disk"):
        incident = next(i for i in self.open_incidents() if i["kind"] == kind)
        revision = hashlib.sha256(self.path(incident["id"]).read_bytes()).hexdigest()[:16]
        status, body = operator_actions.close(self.state, incident["id"], revision, reason, 4242, now=at)
        self.assertEqual((status, body["changed"]), (200, True))
        return incident["id"]

    def all_records(self, kind="disk"):
        rows = [json.loads(p.read_text()) for p in (self.state / "alerts" / "incidents" / "open").glob("*.json")]
        return sorted((r for r in rows if r["kind"] == kind), key=lambda r: r["opened_at"])

    def disk(self, at, previous, new, usage="93", delayed=False):
        self.change(at, "disk", previous, new, {"usage_percent": usage}, delayed=delayed)

    # -- an active closed occurrence ----------------------------------

    def test_closed_active_keeps_its_id_and_closure_through_severity_changes(self):
        self.disk(T0 + 60, "OK", "WARNING", "85")
        self.run_engine(T0 + 70)
        self.run_engine(T0 + 700)                       # the 600 s WARNING hold has passed: notified
        self.assertTrue(self.sent()[-1].startswith("lab-master [WARNING]"), self.sent())
        closed_id = self.close(T0 + 750, reason="known, ticket 42")
        self.disk(T0 + 800, "WARNING", "CRITICAL", "97")
        self.run_engine(T0 + 810)

        record = self.record(closed_id)
        self.assertEqual((record["state"], record["severity"], record["close_reason"]),
                         ("open", "CRITICAL", "known, ticket 42"))
        self.assertEqual([r["id"] for r in self.all_records()], [closed_id])
        self.assertTrue(any("[CRITICAL]" in text and "problem since" in text for text in self.sent()),
                        self.sent())                    # escalation still sent

    def test_closed_active_gets_no_reminders_but_its_recovery_notice(self):
        self.disk(T0 + 60, "OK", "CRITICAL")
        self.run_engine(T0 + 70)
        self.close(T0 + 100)
        self.run_engine(T0 + 3800)
        self.run_engine(T0 + 7500)
        self.assertEqual([text for text in self.sent() if "[STILL" in text], [])
        self.disk(T0 + 7600, "CRITICAL", "OK", "40")
        self.run_engine(T0 + 7610)
        self.assertTrue(self.sent()[-1].startswith("lab-master [RESOLVED]"), self.sent())

    def test_an_unclosed_incident_is_still_reminded(self):
        self.disk(T0 + 60, "OK", "CRITICAL")
        self.run_engine(T0 + 70)
        self.run_engine(T0 + 3800)
        self.assertEqual(len([text for text in self.sent() if "[STILL CRITICAL]" in text]), 1)

    def test_a_flapping_incident_closed_keeps_its_flapping_and_stable_notices(self):
        at = T0 + 60
        for _ in range(3):                                   # reopen until it flaps
            self.change(at, "connectivity", "OK", "CRITICAL", {"dns_status": "FAILED"})
            self.run_engine(at + 5)
            self.change(at + 60, "connectivity", "CRITICAL", "OK", {"dns_status": "OK"})
            self.run_engine(at + 65)
            at += 120
        self.change(at, "connectivity", "OK", "CRITICAL", {"dns_status": "FAILED"})
        self.run_engine(at + 5)
        self.assertEqual(len([text for text in self.sent() if "[FLAPPING]" in text]), 1)
        closed_id = self.close(at + 10, kind="connectivity")
        self.assertTrue(self.record(closed_id)["flapping"])
        self.run_engine(at + 1900)                           # stable for 30 min, still the same problem
        self.assertIn("[STABLE]", self.sent()[-1])
        self.assertIn("still CRITICAL", self.sent()[-1])
        self.assertEqual(self.record(closed_id)["close_reason"], "replacing the disk")

    # -- recurrence after a closed recovery ----------------------------

    def closed_and_recovered(self, recovered_at=T0 + 600):
        self.disk(T0 + 60, "OK", "CRITICAL")
        self.run_engine(T0 + 70)
        closed_id = self.close(T0 + 100)
        self.disk(recovered_at, "CRITICAL", "OK", "40")
        return closed_id

    def test_a_newer_problem_after_a_closed_recovery_is_a_new_incident_inside_the_window(self):
        closed_id = self.closed_and_recovered()
        self.run_engine(T0 + 610)
        self.disk(T0 + 900, "OK", "CRITICAL", "96")      # 5 min later: inside the reopen window
        self.run_engine(T0 + 910)

        old, new = self.all_records()
        self.assertEqual(old["id"], closed_id)
        self.assertEqual((old["state"], old["resolved_at"], old["close_reason"]),
                         ("resolved", T0 + 600, "replacing the disk"))
        self.assertNotEqual(new["id"], closed_id)
        self.assertEqual((new["state"], new["opened_at"], new["acknowledged"], new["flapping"],
                          new["reopen_times"]), ("open", T0 + 900, False, False, []))
        self.assertNotIn("closed_at", new)
        self.assertTrue(self.sent()[-1].startswith("lab-master [CRITICAL]"), self.sent())

    def test_same_second_recovery_then_problem_in_change_log_order_is_a_new_incident(self):
        closed_id = self.closed_and_recovered(T0 + 600)
        self.disk(T0 + 600, "OK", "CRITICAL", "96")      # same second, written after the OK
        self.run_engine(T0 + 610)
        old, new = self.all_records()
        self.assertEqual((old["id"], old["state"]), (closed_id, "resolved"))
        self.assertEqual((new["state"], new["opened_at"]), ("open", T0 + 600))

    def test_same_second_problem_in_a_later_run_after_a_restart_is_a_new_incident(self):
        closed_id = self.closed_and_recovered(T0 + 600)
        self.run_engine(T0 + 605)                         # recovery applied and saved
        self.disk(T0 + 600, "OK", "CRITICAL", "96")      # same second, applied in the next run
        self.run_engine(T0 + 610)
        old, new = self.all_records()
        self.assertEqual((old["id"], new["state"]), (closed_id, "open"))

    def test_same_second_delayed_or_older_problem_is_dropped(self):
        for at, delayed in ((T0 + 600, True), (T0 + 599, False), (T0 + 300, True)):
            with self.subTest(at=at - T0, delayed=delayed):
                self.setUp()
                closed_id = self.closed_and_recovered(T0 + 600)
                self.run_engine(T0 + 605)
                self.disk(at, "OK", "CRITICAL", "96", delayed=delayed)
                self.run_engine(T0 + 610)
                self.assertEqual([r["id"] for r in self.all_records()], [closed_id])
                self.assertEqual(self.record(closed_id)["state"], "resolved")

    def test_an_unclosed_recovery_still_reopens_the_same_incident(self):
        self.disk(T0 + 60, "OK", "CRITICAL")
        self.run_engine(T0 + 70)
        self.disk(T0 + 600, "CRITICAL", "OK", "40")
        self.run_engine(T0 + 610)
        self.disk(T0 + 900, "OK", "CRITICAL", "96")
        self.run_engine(T0 + 910)
        records = self.all_records()
        self.assertEqual(len(records), 1)
        self.assertEqual((records[0]["state"], records[0]["opened_at"]), ("open", T0 + 900))
        self.assertNotIn("resolved_seq", records[0])

    # -- stale results -------------------------------------------------

    def test_an_ok_older_than_the_incident_does_not_end_it(self):
        for close_it in (False, True):
            with self.subTest(closed=close_it):
                self.setUp()
                self.disk(T0 + 60, "OK", "WARNING", "85")
                self.run_engine(T0 + 70)
                self.disk(T0 + 300, "WARNING", "CRITICAL", "97")   # changed_at moves to +300
                self.run_engine(T0 + 310)
                if close_it:
                    self.close(T0 + 320)
                self.disk(T0 + 200, "WARNING", "OK", "40", delayed=True)   # older than changed_at
                self.run_engine(T0 + 330)
                (record,) = self.all_records()
                self.assertEqual(record["state"], "open")
                self.disk(T0 + 300, "CRITICAL", "OK", "40")        # the same second: applied
                self.run_engine(T0 + 340)
                self.assertEqual(self.record(record["id"])["state"], "resolved")

    def test_a_removal_older_than_the_incident_does_not_end_it(self):
        self.services(T0 + 60, "OK", "CRITICAL", {"cron": "STOPPED", "sshd": "RUNNING"})
        self.run_engine(T0 + 70)
        self.close(T0 + 80, kind="services/cron")
        self.services(T0 + 30, "CRITICAL", "OK", {"sshd": "RUNNING"})   # older, without cron
        self.run_engine(T0 + 90)
        (cron,) = [i for i in self.open_incidents() if i["kind"] == "services/cron"]
        self.assertEqual(cron["state"], "open")
        self.services(T0 + 60, "CRITICAL", "OK", {"sshd": "RUNNING"})   # same second: applied
        self.run_engine(T0 + 100)
        self.assertEqual(self.record(cron["id"])["state"], "resolved")

    # -- saving a run as one unit (r5 verification) -------------------

    class PowerLoss(BaseException):
        """The machine stops: nothing after this point is written."""

    def run_with_power_loss(self, at, step):
        """Run the engine and lose power just before durable step `step`
        of its save: the commit record's write is step 0, then every file
        write, directory sync and the commit's removal while the record
        exists (a recovery's steps count the same way). What was written
        before the step stays on disk, nothing after. Returns the number
        of steps when the run ends first."""
        commit = self.state / "alerts" / alert_engine.COMMIT_FILE
        real_write, real_sync, real_unlink = alert_engine.atomic_write_json, alert_engine.sync_directory, Path.unlink
        steps = []

        def step_here(path):
            if Path(path).name == alert_engine.COMMIT_FILE or commit.exists():
                steps.append(Path(path))
                if len(steps) - 1 == step:
                    raise self.PowerLoss()

        def write(path, data):
            if Path(path).name == alert_engine.COMMIT_FILE:
                self.assertTrue(alert_engine.valid_commit(data), "the engine wrote a commit it would refuse")
            step_here(path)
            return real_write(path, data)

        def sync(path):
            step_here(path)
            return real_sync(path)

        def unlink(path, missing_ok=False):
            if path == commit:
                step_here(path)
            return real_unlink(path, missing_ok=missing_ok)

        with patch.object(alert_engine, "atomic_write_json", write), \
                patch.object(alert_engine, "sync_directory", sync), patch.object(Path, "unlink", unlink):
            try:
                self.run_engine(at)
            except self.PowerLoss:
                return None
        return len(steps)

    def outcome(self, kinds):
        """What must not depend on where power was lost: every record
        (not its random ID), what was sent, and no commit left behind."""
        records = sorted((r for kind in kinds for r in self.all_records(kind)),
                         key=lambda r: (r["opened_at"], r["kind"], r["state"]))
        return ([(r["kind"], r["state"], r["severity"], r["text"], r["opened_at"], r.get("resolved_at"),
                  r.get("close_reason"), r["acknowledged"], r["reopen_times"]) for r in records],
                sorted(text.split(":")[0] for text in self.sent()),
                (self.state / "alerts" / alert_engine.COMMIT_FILE).exists())

    def assert_power_loss_anywhere_changes_nothing(self, prepare, batch, at, kinds=("disk",), between=None):
        """prepare(): the state before the batch; batch(): its input lines;
        between(): a change before the next run (a rotation). Losing power
        at any step of the batch's save, and then also at any step of the
        recovery, must end (after two more runs) exactly as a run with no
        power loss: no lost or invented occurrence, no lost closure, no
        missing or repeated notification."""
        def scenario(step=None, recovery_step=None):
            self.setUp()
            prepare()
            batch()
            steps = self.run_with_power_loss(at, -1 if step is None else step)
            if between:
                between()
            recovery_steps = None
            if recovery_step is not None:
                recovery_steps = self.run_with_power_loss(at + 10, recovery_step)
            self.run_engine(at + 20)
            self.run_engine(at + 40)
            return steps, recovery_steps, self.outcome(kinds)

        total, _, expected = scenario()
        self.assertGreater(total, 3, "the batch must change something")
        self.assertFalse(expected[2])
        for step in range(total):
            with self.subTest(power_lost_at=step):
                self.assertEqual(scenario(step)[2], expected)
        steps, recovery_total, _ = scenario(1, -1)          # commit durable: the next run recovers it
        self.assertIsNone(steps)
        self.assertGreater(recovery_total, 3)
        for recovery_step in range(recovery_total):
            with self.subTest(power_lost_at=1, then_in_recovery_at=recovery_step):
                self.assertEqual(scenario(1, recovery_step)[2], expected)

    def closed_critical(self):
        self.disk(T0 + 60, "OK", "CRITICAL", "97")
        self.run_engine(T0 + 70)
        self.close(T0 + 100)

    def test_power_loss_same_second_problem_then_recovery_of_a_closed_occurrence(self):
        def batch():
            self.disk(T0 + 800, "WARNING", "CRITICAL", "97")
            self.disk(T0 + 800, "CRITICAL", "OK", "40")
        self.assert_power_loss_anywhere_changes_nothing(self.closed_warning, batch, T0 + 810)

    def test_power_loss_same_second_recovery_and_recurrence(self):
        def batch():
            self.disk(T0 + 600, "CRITICAL", "OK", "40")      # one line resolves X,
            self.disk(T0 + 600, "OK", "CRITICAL", "98")      # the next creates Y: two records
        self.assert_power_loss_anywhere_changes_nothing(self.closed_critical, batch, T0 + 610)

    def test_power_loss_monitored_item_removal_and_recurrence(self):
        def prepare():
            self.services(T0 + 60, "OK", "CRITICAL", {"cron": "STOPPED"})
            self.run_engine(T0 + 70)
            self.close(T0 + 100, kind="services/cron")

        def batch():
            self.services(T0 + 600, "CRITICAL", "OK", {})
            self.services(T0 + 600, "OK", "CRITICAL", {"cron": "STOPPED"})
        self.assert_power_loss_anywhere_changes_nothing(prepare, batch, T0 + 610, kinds=("services/cron",))

    def test_power_loss_later_updates_of_a_new_occurrence(self):
        def batch():
            self.disk(T0 + 600, "CRITICAL", "OK", "40")
            self.disk(T0 + 600, "OK", "WARNING", "85")
            self.disk(T0 + 600, "WARNING", "CRITICAL", "97")
            self.disk(T0 + 605, "CRITICAL", "CRITICAL", "98")   # same severity: changed_at stays
        self.assert_power_loss_anywhere_changes_nothing(self.closed_critical, batch, T0 + 610)

    def test_power_loss_unclosed_recovery_and_same_second_reopening(self):
        def prepare():
            self.disk(T0 + 60, "OK", "CRITICAL", "97")
            self.run_engine(T0 + 70)

        def batch():
            self.disk(T0 + 30, "OK", "WARNING", "85")        # older than the incident: ignored
            self.disk(T0 + 600, "CRITICAL", "OK", "40")
            self.disk(T0 + 600, "CRITICAL", "OK", "40")      # the same again
            self.disk(T0 + 600, "OK", "CRITICAL", "97")      # reopened in the same second
        self.assert_power_loss_anywhere_changes_nothing(prepare, batch, T0 + 610)

    def test_power_loss_batch_across_daily_files(self):
        def batch():
            self.disk(T0 + 800, "WARNING", "CRITICAL", "97")
            with self.day("2026-11-22"):
                self.disk(T0 + 800, "CRITICAL", "OK", "40")
                self.disk(T0 + 800, "OK", "WARNING", "86")
        self.assert_power_loss_anywhere_changes_nothing(self.closed_warning, batch, T0 + 810)

    def test_power_loss_liveness_batch_split_by_a_rotation(self):
        def batch():
            self.event(T0 + 600, "offline", "online")        # recovery, end of the old file,
            os.rename(self.events, f"{self.events}.1")       # rotated,
            self.event(T0 + 600, "online", "offline")        # a new problem in the new file
        self.assert_power_loss_anywhere_changes_nothing(self.liveness_closed, batch, T0 + 610,
                                                        kinds=("liveness",))

    def test_power_loss_then_rotation_before_the_next_run(self):
        def batch():
            self.event(T0 + 600, "online", "offline")
            self.event(T0 + 600, "offline", "online")

        def rotate():
            os.rename(self.events, f"{self.events}.1")
        self.assert_power_loss_anywhere_changes_nothing(self.liveness_closed, batch, T0 + 610,
                                                        kinds=("liveness",), between=rotate)

    def test_operator_actions_wait_while_a_save_is_incomplete(self):
        self.closed_critical()
        first = self.all_records()[0]["id"]
        self.disk(T0 + 600, "CRITICAL", "OK", "40")
        self.disk(T0 + 600, "OK", "CRITICAL", "98")
        self.assertIsNone(self.run_with_power_loss(T0 + 610, 2))   # commit durable, files not
        data = self.path(first).read_bytes()
        revision = hashlib.sha256(data).hexdigest()[:16]
        audit = self.state / "alerts" / "audit" / "operator-actions.jsonl"
        audit_before = audit.read_bytes()
        for action in (lambda: operator_actions.close(self.state, first, revision, "other", 4242, now=T0 + 615),
                       lambda: operator_actions.acknowledge(self.state, first, revision, 4242, now=T0 + 615)):
            status, body = action()
            self.assertEqual((status, body["error"]["code"]), (503, "state_unavailable"))
        self.assertEqual(self.path(first).read_bytes(), data)
        self.assertEqual(audit.read_bytes(), audit_before)           # no action row
        self.run_engine(T0 + 620)                            # completes the save
        second = self.close(T0 + 630, reason="second occurrence")
        self.run_engine(T0 + 660)
        self.assertEqual(self.record(second)["close_reason"], "second occurrence")
        self.assertEqual([r["state"] for r in self.all_records()], ["resolved", "open"])

    def test_an_unreadable_commit_stops_the_run_and_reads_nothing(self):
        for name, content in (("not JSON", "{"), ("other version", json.dumps({"version": 2})),
                              ("path outside", json.dumps({"version": 1, "incidents": {}, "outbox": [],
                                                           "remove": ["alerts/cursor.json"], "state": {},
                                                           "cursor": {"files": {}}})),
                              ("path escaping", json.dumps({"version": 1, "incidents": {}, "outbox": [],
                                                            "remove": ["domain/notifications/pending/"
                                                                       "../../../alerts/cursor.json"],
                                                            "state": {}, "cursor": {"files": {}}})),
                              ("wrong ID", json.dumps({"version": 1, "incidents": {"../x": {"id": "../x"}},
                                                       "outbox": [], "remove": [], "state": {},
                                                       "cursor": {"files": {}}})),
                              *self.malformed_nested_commits()):
            with self.subTest(name):
                self.setUp()
                cursor = self.cursor()
                commit = self.state / "alerts" / alert_engine.COMMIT_FILE
                commit.write_text(content)
                self.disk(T0 + 60, "OK", "CRITICAL", "97")
                with contextlib.redirect_stdout(self.log):
                    code = alert_engine.AlertEngine(self.state, self.settings, now=T0 + 70).run()
                self.assertEqual(code, 1)
                self.assertIn(f"[ERROR] Unreadable {alert_engine.COMMIT_FILE}", self.log.getvalue())
                self.assertEqual((self.all_records(), self.cursor(), commit.read_text()), ([], cursor, content))

    def malformed_nested_commits(self):
        """Commits whose outer shape is right but an entry inside is not:
        each would overwrite good state, or fail part-way, if applied."""
        record = {"id": "a" * 32, "key": f"{AGENT}/disk", "agent_id": AGENT, "kind": "disk", "text": "disk",
                  "state": "open", "severity": "CRITICAL", "opened_at": T0, "changed_at": T0, "notified": False,
                  "flapping": False, "late": False, "reopen_times": [], "seq": 0}
        data = {"id": "n1", "label": "l", "text": "t", "created": T0, "attempts": 0, "next_attempt": T0}
        good = {"version": 1, "incidents": {"a" * 32: record}, "outbox": [
            {"channel": "telegram", "name": f"{'0' * 15}-0000-n1.json", "data": data}],
            "remove": [], "state": {}, "cursor": {"files": {"x": {"inode": 1, "offset": 0}}}}
        self.assertTrue(alert_engine.valid_commit(good))      # the cases below differ in one entry only

        def variant(path, value):
            commit = json.loads(json.dumps(good))
            *parents, last = path
            target = commit
            for part in parents:
                target = target[part]
            if value is None:
                del target[last]
            else:
                target[last] = value
            return json.dumps(commit)

        return (("incident with only its ID", variant(("incidents", "a" * 32), {"id": "a" * 32})),
                ("incident in an unknown state", variant(("incidents", "a" * 32, "state"), "weird")),
                ("resolved incident without resolved_at", variant(("incidents", "a" * 32, "state"), "resolved")),
                ("incident time not a number", variant(("incidents", "a" * 32, "opened_at"), "now")),
                ("cursor entry a string", variant(("cursor", "files", "x"), "offset")),
                ("cursor offset negative", variant(("cursor", "files", "x", "offset"), -1)),
                ("cursor head a number", variant(("cursor", "files", "x", "head"), 5)),
                ("outbox text missing", variant(("outbox", 0, "data", "text"), None)),
                ("outbox name for another ID", variant(("outbox", 0, "name"), f"{'0' * 15}-0000-n2.json")),
                ("outbox attempts a bool", variant(("outbox", 0, "data", "attempts"), True)))

    def test_a_commit_with_domain_removals_and_notifications_passes_its_own_check(self):
        pending = self.state / "domain" / "notifications" / "pending"
        pending.mkdir(parents=True)
        (pending / "0001.json").write_text(json.dumps({"event": "opened", "incident_id": "example.com",
                                                       "text": "example.com is DOWN", "created": T0 + 60}))
        self.disk(T0 + 60, "OK", "CRITICAL", "97")
        self.assertGreater(self.run_with_power_loss(T0 + 70, -1), 3)   # checked as it is written
        self.assertEqual(list(pending.iterdir()), [])
        self.assertTrue(any("example.com is DOWN" in text for text in self.sent()))

    # -- retiring the commit durably (r6 verification) --------------------

    @contextlib.contextmanager
    def power_model(self):
        """What a power loss keeps of alerts/commit.json: whether it
        existed at the last sync of alerts/ (by the engine or by an
        operator action), not whether it is visible now. An unlink not yet
        synced can come back. Yields lose_power(), which applies that.
        Other files are taken as durable once written (their directories
        are synced before the record is retired)."""
        alerts = self.state / "alerts"
        commit = alerts / alert_engine.COMMIT_FILE
        durable = {"bytes": commit.read_bytes() if commit.exists() else None}

        def noting(real):
            def sync(path):
                real(path)
                if Path(path) == alerts:
                    durable["bytes"] = commit.read_bytes() if commit.exists() else None
            return sync

        def lose_power():
            if durable["bytes"] is None:
                commit.unlink(missing_ok=True)
            else:
                commit.write_bytes(durable["bytes"])

        with patch.object(alert_engine, "sync_directory", noting(alert_engine.sync_directory)), \
                patch.object(operator_actions, "fsync_directory", noting(operator_actions.fsync_directory)):
            yield lose_power

    def stop_right_after_retiring(self, at):
        """Run until the commit record has been unlinked, then lose power
        before anything else happens (before any later sync)."""
        commit = self.state / "alerts" / alert_engine.COMMIT_FILE
        real_unlink = Path.unlink

        def unlink(path, missing_ok=False):
            real_unlink(path, missing_ok=missing_ok)
            if path == commit:
                raise self.PowerLoss()

        with patch.object(Path, "unlink", unlink):
            with self.assertRaises(self.PowerLoss):
                self.run_engine(at)

    def recurrence_batch(self):
        self.closed_critical()
        first = self.all_records()[0]["id"]
        self.disk(T0 + 600, "CRITICAL", "OK", "40")
        self.disk(T0 + 600, "OK", "CRITICAL", "98")
        return first

    def test_a_close_after_an_unsynced_retirement_survives_a_power_loss(self):
        first = self.recurrence_batch()
        audit = self.state / "alerts" / "audit" / "operator-actions.jsonl"
        with self.power_model() as lose_power:
            self.stop_right_after_retiring(T0 + 610)        # removed from view, not yet durable
            second = next(r["id"] for r in self.all_records() if r["id"] != first)
            self.close(T0 + 615, reason="second occurrence")   # 200: the action syncs alerts/ first
            audit_after_close = audit.read_bytes()
            lose_power()
            self.run_engine(T0 + 620)
            self.run_engine(T0 + 650)
        self.assertEqual(self.record(second)["close_reason"], "second occurrence")
        self.assertEqual(self.record(first)["state"], "resolved")
        self.assertEqual(audit.read_bytes(), audit_after_close)
        openings = [text for text in self.sent() if "[CRITICAL]" in text and "disk / at 98%" in text]
        self.assertEqual(len(openings), 1, self.sent())

    def test_a_delivery_is_not_repeated_after_a_power_loss(self):
        self.recurrence_batch()
        with self.power_model() as lose_power:
            self.run_engine(T0 + 610)                        # saved, retired, delivered
            sent = self.sent()
            self.assertTrue(sent)
            lose_power()                                     # after retirement: nothing comes back
            self.run_engine(T0 + 620)
            self.run_engine(T0 + 650)
        self.assertEqual(self.sent(), sent)

    def test_a_failed_retirement_sync_stops_before_delivery_and_operator_writes(self):
        first = self.recurrence_batch()
        already = self.sent()                                # the first occurrence's alert
        alerts = self.state / "alerts"
        commit = alerts / alert_engine.COMMIT_FILE

        with self.power_model() as lose_power:
            real = alert_engine.sync_directory               # the model's: it notes each sync
            seen = []

            def failing(path):                               # only the sync that retires the record
                if commit.exists():
                    seen.append(True)
                elif seen and Path(path) == alerts:
                    raise OSError("sync failed")
                return real(path)

            with patch.object(alert_engine, "sync_directory", failing):
                with self.assertRaises(OSError):
                    self.run_engine(T0 + 610)                # unlinked, the retirement sync fails
            self.assertEqual(self.sent(), already)                # stopped before delivery
            data = self.path(first).read_bytes()
            revision = hashlib.sha256(data).hexdigest()[:16]
            with patch.object(operator_actions, "fsync_directory", side_effect=OSError("sync failed")):
                status, body = operator_actions.close(self.state, first, revision, "other", 4242, now=T0 + 615)
            self.assertEqual((status, body["error"]["code"]), (503, "state_unavailable"))
            self.assertEqual(self.path(first).read_bytes(), data)
            with patch.object(alert_engine, "sync_directory", side_effect=OSError("sync failed")):
                with self.assertRaises(OSError):
                    self.run_engine(T0 + 620)                # the next run cannot sync either: stops
            self.assertEqual(self.sent(), already)
            lose_power()                                     # the record was never durably removed
            self.assertTrue(commit.exists())
            self.run_engine(T0 + 630)                        # recovered, retired, delivered once
            self.run_engine(T0 + 660)
        self.assertEqual([r["state"] for r in self.all_records()], ["resolved", "open"])
        self.assertEqual(len([t for t in self.sent() if "disk / at 98%" in t]), 1, self.sent())

    def test_written_directories_and_their_parents_are_synced_before_retirement(self):
        self.recurrence_batch()
        alerts = self.state / "alerts"
        events, real_sync, real_unlink = [], alert_engine.sync_directory, Path.unlink

        def sync(path):
            events.append(Path(path))
            return real_sync(path)

        def unlink(path, missing_ok=False):
            if path == alerts / alert_engine.COMMIT_FILE:
                events.append("retired")
            return real_unlink(path, missing_ok=missing_ok)

        with patch.object(alert_engine, "sync_directory", sync), patch.object(Path, "unlink", unlink):
            self.run_engine(T0 + 610)
        before = events[:events.index("retired")]
        for directory in (alerts / "incidents" / "open", alerts / "incidents",
                          alerts / "outbox" / "telegram", alerts / "outbox", alerts):
            self.assertIn(directory, before)
        self.assertLess(before.index(alerts / "outbox" / "telegram"), before.index(alerts / "outbox"))
        self.assertEqual(events[events.index("retired") + 1], alerts)   # the removal itself is synced

    def test_a_run_that_changes_nothing_writes_no_commit(self):
        steps = self.run_with_power_loss(T0 + 70, -1)
        self.assertEqual(steps, 0)
        self.assertFalse((self.state / "alerts" / alert_engine.COMMIT_FILE).exists())

    def test_fields_and_files_left_by_development_rounds_are_ignored(self):
        closed_id = self.closed_and_recovered(T0 + 600)
        self.run_engine(T0 + 605)
        self.rewrite(closed_id, consumed={"x": "y"}, source_pos=[1], resolved_pos="bad", resolved_seq=10 ** 9)
        leftover = self.state / "alerts" / "sources.json"
        leftover.write_text('{"next": "\u00b2"}')
        self.disk(T0 + 600, "OK", "CRITICAL", "96")         # same second, a new line
        self.run_engine(T0 + 610)
        old, new = self.all_records()
        self.assertEqual((old["id"], new["state"]), (closed_id, "open"))
        self.assertEqual(leftover.read_text(), '{"next": "\u00b2"}')

    # -- input order and file identity -----------------------------------

    def cursor(self):
        return (self.state / "alerts" / "cursor.json").read_bytes()

    def liveness_closed(self):
        registry = self.state / "registry" / AGENT
        record = json.loads(registry.read_text())
        record["last_seen"] = iso(T0)
        registry.write_text(json.dumps(record))
        self.event(T0 + 400, "online", "offline")
        self.run_engine(T0 + 410)
        closed_id = self.close(T0 + 420, kind="liveness")
        record["last_seen"] = iso(T0 + 600)                  # the heartbeat that brings it back
        registry.write_text(json.dumps(record))
        return closed_id

    def test_a_same_second_problem_in_the_new_event_log_after_rotation_is_new(self):
        closed_id = self.liveness_closed()
        self.event(T0 + 600, "offline", "online")
        self.run_engine(T0 + 610)
        os.rename(self.events, f"{self.events}.1")
        self.event(T0 + 600, "online", "offline")            # same second, in the new file
        self.run_engine(T0 + 620)
        old, new = self.all_records("liveness")
        self.assertEqual((old["id"], new["state"]), (closed_id, "open"))

    def rewrite(self, incident_id, **fields):
        record = self.record(incident_id)
        for field, value in fields.items():
            if value is None:
                record.pop(field, None)
            else:
                record[field] = value
        self.path(incident_id).write_text(json.dumps(record))

    def test_read_from_gives_the_complete_lines(self):
        path = self.state / "lines.jsonl"
        path.write_bytes(b'{"a":1}\n\n{"b":22}\n{"partial"')
        with open(path, "rb") as file:
            self.assertEqual(alert_engine.AlertEngine._read_from(file, 0), ([b'{"a":1}', b"", b'{"b":22}'], 18))
            self.assertEqual(alert_engine.AlertEngine._read_from(file, 9), ([b'{"b":22}'], 18))

    @contextlib.contextmanager
    def day(self, name):
        today, self.changes = self.changes, self.changes.with_name(f"{name}.jsonl")
        try:
            yield
        finally:
            self.changes = today

    def closed_warning(self):
        self.disk(T0 + 60, "OK", "WARNING", "85")
        self.run_engine(T0 + 70)
        self.run_engine(T0 + 700)                            # WARNING notified
        return self.close(T0 + 750)

    def test_a_same_second_problem_in_a_later_daily_file_is_new(self):
        closed_id = self.closed_warning()
        with self.day("2026-11-22"):
            self.disk(T0 + 800, "WARNING", "OK", "40")
        self.run_engine(T0 + 810)
        with self.day("2026-11-23"):
            self.disk(T0 + 800, "OK", "CRITICAL", "97")      # same second, a later file
        self.run_engine(T0 + 820)
        old, new = self.all_records()
        self.assertEqual((old["id"], new["state"]), (closed_id, "open"))

    def change_entry(self, name):
        cursor = json.loads(self.cursor())["files"]
        return cursor[f"diagnostics/{AGENT}/changes/{name}.jsonl"]

    def storage(self, clock):
        """The receiver's change storage with a Master clock to step back."""
        return DiagnosticStorage(self.state, clock=lambda: clock[0])

    def store_disk(self, storage, number, status, usage, at):
        storage.store(AGENT, {"agent_id": AGENT, "message_id": f"m{number}", "timestamp": iso(at),
                              "payload": {"result": {"component": "disk", "timestamp": iso(at),
                                                     "status": status, "metrics": {"usage_percent": usage}}}})

    def test_rollback_recovery_and_recurrence_read_in_one_run(self):
        # OK received on the new UTC day, then the Master clock steps back
        # and a real same-second CRITICAL arrives: both read in one run.
        closed_id = self.closed_warning()
        clock = [T0 + 800 + 86400]
        storage = self.storage(clock)
        self.store_disk(storage, 0, "WARNING", "85", T0 + 800)
        self.store_disk(storage, 1, "OK", "40", T0 + 800)
        clock[0] -= 86400
        self.store_disk(storage, 2, "CRITICAL", "97", T0 + 800)
        self.assertFalse((self.changes.parent / "2026-11-21.jsonl").read_text().count("m2"))
        self.run_engine(T0 + 810)
        old, new = self.all_records()
        self.assertEqual((old["id"], old["state"], new["state"], new["severity"]),
                         (closed_id, "resolved", "open", "CRITICAL"))
        newest = self.changes.parent / "2026-11-22.jsonl"
        self.assertEqual(self.change_entry("2026-11-22")["offset"], newest.stat().st_size)

    def test_rollback_problem_then_recovery_read_in_one_run(self):
        closed_id = self.closed_warning()
        clock = [T0 + 800 + 86400]
        storage = self.storage(clock)
        self.store_disk(storage, 0, "WARNING", "85", T0 + 800)
        self.store_disk(storage, 1, "CRITICAL", "97", T0 + 800)
        clock[0] -= 86400
        self.store_disk(storage, 2, "OK", "40", T0 + 800)
        self.run_engine(T0 + 810)
        self.assertEqual([(r["id"], r["state"]) for r in self.all_records()], [(closed_id, "resolved")])

    def test_a_new_line_in_an_older_daily_file_is_applied(self):
        # Written by an earlier receiver after a clock rollback, in a later run.
        closed_id = self.closed_warning()
        with self.day("2026-11-22"):
            self.disk(T0 + 800, "WARNING", "CRITICAL", "97")
        self.run_engine(T0 + 810)
        self.disk(T0 + 800, "CRITICAL", "OK", "40")
        self.run_engine(T0 + 820)
        self.assertEqual(self.record(closed_id)["state"], "resolved")
        self.assertEqual(self.change_entry("2026-11-21")["offset"], self.changes.stat().st_size)

    def recycle_inode(self, old, new):
        """The cursor entry of the deleted file, as if the new file had
        been given its inode (the file system reuses freed inodes)."""
        path = self.state / "alerts" / "cursor.json"
        cursor = json.loads(path.read_text())
        for entry in cursor["files"].values():
            if entry.get("inode") == old:
                entry["inode"] = new
        path.write_text(json.dumps(cursor))

    def test_a_recycled_inode_is_a_new_file(self):
        closed_id = self.liveness_closed()
        self.event(T0 + 600, "offline", "online")
        self.run_engine(T0 + 610)                            # recovered, late in the old file
        old_inode = os.stat(self.events).st_ino
        os.rename(self.events, f"{self.events}.1")
        os.unlink(f"{self.events}.1")                        # rotated away and deleted
        self.event(T0 + 600, "online", "offline")            # same second, first line of the new file
        with self.events.open("a") as file:                  # longer than the cursor's old offset
            file.write('{"event_type":"padding"}\n' * 20)
        self.recycle_inode(old_inode, os.stat(self.events).st_ino)
        self.assertEqual(json.loads(self.cursor())["files"]["events/agent-status.jsonl"]["inode"],
                         os.stat(self.events).st_ino)          # the cursor now names the new file's inode
        self.run_engine(T0 + 620)
        old, new = self.all_records("liveness")
        self.assertEqual((old["id"], new["state"]), (closed_id, "open"))

    def test_rotation_while_the_log_is_being_opened_keeps_identity_and_bytes_together(self):
        closed_id = self.liveness_closed()
        self.event(T0 + 600, "offline", "online")            # recovery, not yet read
        real_open, rotated = open, []

        def rotate_first(file, *args, **kwargs):
            if Path(file) == self.events and not rotated:
                rotated.append(True)                         # the receiver rotates just now
                os.rename(self.events, f"{self.events}.1")
                self.event(T0 + 600, "online", "offline")    # same second, in the new file
            return real_open(file, *args, **kwargs)

        with patch.object(alert_engine, "open", rotate_first, create=True):
            self.run_engine(T0 + 610)
        self.assertTrue(rotated)
        old, new = self.all_records("liveness")
        self.assertEqual((old["id"], old["state"], new["state"]), (closed_id, "resolved", "open"))
        entry = json.loads(self.cursor())["files"]["events/agent-status.jsonl"]
        current = os.stat(self.events)
        self.assertEqual((entry["inode"], entry["offset"]), (current.st_ino, current.st_size))

    def test_a_cursor_from_an_earlier_release_is_followed_once_then_upgraded(self):
        self.disk(T0 + 60, "OK", "CRITICAL")
        self.run_engine(T0 + 70)
        cursor_path = self.state / "alerts" / "cursor.json"
        cursor = json.loads(cursor_path.read_text())
        key = f"diagnostics/{AGENT}/changes/2026-11-21.jsonl"
        cursor["files"][key] = {"inode": cursor["files"][key]["inode"],   # 0.4.7: inode and offset only
                                "offset": cursor["files"][key]["offset"]}
        cursor_path.write_text(json.dumps(cursor))
        self.disk(T0 + 100, "CRITICAL", "OK", "40")
        self.run_engine(T0 + 110)
        self.assertEqual([r["state"] for r in self.all_records()], ["resolved"])   # not read twice
        entry = json.loads(cursor_path.read_text())["files"][key]
        self.assertEqual(sorted(entry), ["dev", "head", "inode", "offset"])

    # -- lookup ----------------------------------------------------------

    def engine(self):
        return alert_engine.AlertEngine(self.state, self.settings, now=T0)

    def test_lookup_is_deterministic_whatever_the_load_order(self):
        base = {"key": f"{AGENT}/disk", "agent_id": AGENT, "kind": "disk", "severity": "CRITICAL"}
        records = [
            dict(base, id="b" * 32, state="resolved", opened_at=10, resolved_at=50),
            dict(base, id="a" * 32, state="resolved", opened_at=20, resolved_at=50),
            dict(base, id="c" * 32, state="resolved", opened_at=5, resolved_at=40),
        ]
        for order in (records, list(reversed(records))):
            engine = self.engine()
            engine.incidents = {r["id"]: dict(r) for r in order}
            self.assertEqual(engine._by_key(f"{AGENT}/disk")["id"], "b" * 32)   # newest, tie by ID
            engine.incidents.update({
                "d" * 32: dict(base, id="d" * 32, state="open", opened_at=30),
                "e" * 32: dict(base, id="e" * 32, state="open", opened_at=60),
            })
            self.assertEqual(engine._by_key(f"{AGENT}/disk")["id"], "e" * 32)   # open first, newest
        self.assertIsNone(self.engine()._by_key("nothing/here"))

    def test_a_closed_recovery_saved_by_an_earlier_round_precedes_new_results(self):
        closed_id = self.closed_and_recovered(T0 + 600)
        self.run_engine(T0 + 605)
        record = self.record(closed_id)
        record["resolved_seq"] = 10 ** 9                    # a development-round field: ignored
        self.path(closed_id).write_text(json.dumps(record))
        self.disk(T0 + 600, "OK", "CRITICAL", "96")         # same second, not delayed
        self.run_engine(T0 + 610)
        self.assertEqual(len(self.all_records()), 2)

    # -- archive -------------------------------------------------------

    def test_closure_is_archived_and_a_newer_problem_after_archival_is_new(self):
        closed_id = self.closed_and_recovered(T0 + 600)
        self.run_engine(T0 + 610)
        self.run_engine(T0 + 600 + 1800)                     # archived
        history = (self.state / "alerts" / "incidents" / "history" / "2026-11.jsonl").read_text()
        archived = [json.loads(line) for line in history.splitlines()]
        self.assertEqual([(r["id"], r["close_reason"]) for r in archived], [(closed_id, "replacing the disk")])
        self.disk(T0 + 3000, "OK", "CRITICAL", "96")
        self.run_engine(T0 + 3010)
        (new,) = self.all_records()
        self.assertNotEqual(new["id"], closed_id)

    def test_documented_limit_a_delayed_old_result_after_archival_opens_a_new_incident(self):
        closed_id = self.closed_and_recovered(T0 + 600)
        self.run_engine(T0 + 610)
        self.run_engine(T0 + 600 + 1800)                     # archived: only history knows it
        self.disk(T0 + 300, "OK", "CRITICAL", "96", delayed=True)   # from before the recovery
        self.run_engine(T0 + 2500)
        (new,) = self.all_records()
        self.assertNotEqual(new["id"], closed_id)
        self.assertEqual(new["opened_at"], T0 + 300)        # the known limit: old time, new ID


class SilenceTests(AlertingTestCase):
    """The engine and the operator's silence of one occurrence (operator
    contract, "Silence an incident"): every newly generated event of the
    occurrence is held back while it is in force, only an unsent opening
    is sent after it, nothing else is replayed, queued deliveries and
    domain or Master notices are untouched, and a reopening clears it."""

    def setUp(self):
        super().setUp()
        self.settings = self.make_settings(ALERT_REMINDER_INTERVAL="3600")
        (self.state / "alerts" / "audit").mkdir()

    path = CloseTests.path
    record = CloseTests.record
    all_records = CloseTests.all_records
    disk = CloseTests.disk

    def silence(self, at, minutes=60, kind="disk", reason="planned work"):
        incident = next(i for i in self.open_incidents() if i["kind"] == kind)
        revision = hashlib.sha256(self.path(incident["id"]).read_bytes()).hexdigest()[:16]
        status, body = operator_actions.silence(self.state, incident["id"], revision, reason, minutes, 4242, now=at)
        self.assertEqual((status, body["changed"]), (200, True))
        return incident["id"]

    def notified_warning(self):
        self.disk(T0 + 60, "OK", "WARNING", "85")
        self.run_engine(T0 + 70)
        self.run_engine(T0 + 700)                            # past the 600 s WARNING hold: sent
        self.assertEqual(len(self.sent()), 1)

    # -- the eight events --------------------------------------------

    def test_open_is_held_while_silenced_and_sent_after_it_expires(self):
        self.disk(T0 + 60, "OK", "WARNING", "85")
        self.run_engine(T0 + 70)                             # recorded; the WARNING hold runs
        incident_id = self.silence(T0 + 80, minutes=30)
        self.run_engine(T0 + 700)                            # hold over, silenced: not sent
        self.assertEqual((self.sent(), self.record(incident_id)["notified"]), ([], False))
        self.run_engine(T0 + 80 + 1800)                      # expired: the opening goes out now
        self.assertEqual(len(self.sent()), 1)
        self.assertIn("[WARNING]", self.sent()[0])

    def test_escalation_is_dropped_and_not_replayed(self):
        self.notified_warning()
        self.silence(T0 + 720, minutes=10)
        self.disk(T0 + 750, "WARNING", "CRITICAL", "97")
        self.run_engine(T0 + 760)
        self.run_engine(T0 + 720 + 600 + 10)                 # after expiry
        self.assertEqual(len(self.sent()), 1)                # no escalation, then or later
        self.assertEqual(self.all_records()[0]["severity"], "CRITICAL")

    def test_reminder_is_held_while_silenced(self):
        self.notified_warning()
        self.silence(T0 + 720, minutes=1440)
        self.run_engine(T0 + 700 + 3600 + 10)                # a reminder is due
        self.run_engine(T0 + 700 + 7200 + 10)
        self.assertEqual(len(self.sent()), 1)

    def test_resolved_while_silenced_is_dropped_and_not_replayed(self):
        self.notified_warning()
        incident_id = self.silence(T0 + 720, minutes=10)
        self.disk(T0 + 750, "WARNING", "OK", "40")
        self.run_engine(T0 + 760)
        self.run_engine(T0 + 720 + 600 + 10)
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual(self.record(incident_id)["state"], "resolved")

    def test_over_is_dropped(self):
        self.disk(T0 + 60, "OK", "WARNING", "85")
        self.run_engine(T0 + 70)
        self.silence(T0 + 80, minutes=60)
        self.disk(T0 + 900, "WARNING", "OK", "40")           # lasted past the hold, never sent
        self.run_engine(T0 + 910)
        self.run_engine(T0 + 80 + 3600 + 10)
        self.assertEqual(self.sent(), [])

    def test_reported_late_is_dropped(self):
        self.settings = self.make_settings(ALERT_CHANNELS="", ALERT_REMINDER_INTERVAL="3600")
        self.disk(T0 + 60, "OK", "CRITICAL", "97", delayed=True)
        self.run_engine(T0 + 70)                             # no channel: recorded, not sent
        self.settings = self.make_settings(ALERT_REMINDER_INTERVAL="3600")
        self.silence(T0 + 80, minutes=60)
        self.disk(T0 + 90, "CRITICAL", "OK", "40", delayed=True)
        self.run_engine(T0 + 100)
        self.assertEqual(self.sent(), [])

    def reopen(self, at, previous="OK", new="CRITICAL"):
        self.disk(at, previous, new, "97" if new == "CRITICAL" else "40")
        self.run_engine(at + 5)

    def test_flapping_raised_while_silenced_is_dropped_and_the_reopening_clears_the_silence(self):
        self.disk(T0 + 60, "OK", "CRITICAL", "97")
        self.run_engine(T0 + 70)                             # CRITICAL: sent at once
        for at in (T0 + 100, T0 + 200, T0 + 300, T0 + 400):  # OK, reopen, OK, reopen
            self.reopen(at, *(("CRITICAL", "OK") if (at - T0) % 200 else ("OK", "CRITICAL")))
        incident_id = self.silence(T0 + 410, minutes=60)
        sent = len(self.sent())
        self.reopen(T0 + 500, "CRITICAL", "OK")              # resolved while silenced: dropped
        self.reopen(T0 + 600)                                # third reopening: flapping, still silenced
        record = self.record(incident_id)
        self.assertTrue(record["flapping"])
        self.assertEqual(len(self.sent()), sent)
        self.assertFalse(any("[FLAPPING]" in text for text in self.sent()))
        self.assertEqual([f for f in alert_engine.MUTE_FIELDS if f in record], [])   # cleared by the reopening

    def test_stable_is_dropped(self):
        self.disk(T0 + 60, "OK", "CRITICAL", "97")
        self.run_engine(T0 + 70)
        for at in (T0 + 100, T0 + 200, T0 + 300, T0 + 400, T0 + 500, T0 + 600):
            self.reopen(at, *(("CRITICAL", "OK") if (at - T0) % 200 else ("OK", "CRITICAL")))
        self.assertTrue(self.all_records()[0]["flapping"])
        self.silence(T0 + 610, minutes=60)                   # after the last reopening
        sent = len(self.sent())
        self.run_engine(T0 + 600 + 1800 + 10)                # stable for 30 min: notice due
        self.assertFalse(self.all_records()[0]["flapping"])
        self.assertEqual(len(self.sent()), sent)

    # -- what a silence does not touch ---------------------------------

    def test_an_ordinary_reopening_starts_unsilenced(self):
        self.notified_warning()
        incident_id = self.silence(T0 + 720, minutes=1440)
        self.disk(T0 + 750, "WARNING", "OK", "40")
        self.run_engine(T0 + 760)
        self.disk(T0 + 800, "OK", "CRITICAL", "97")          # back within 30 min: same ID
        self.run_engine(T0 + 810)
        record = self.record(incident_id)
        self.assertEqual((record["state"], [f for f in alert_engine.MUTE_FIELDS if f in record]), ("open", []))
        self.assertTrue(any("[CRITICAL]" in text for text in self.sent()))

    def test_a_new_occurrence_after_a_closed_recovery_starts_unsilenced(self):
        self.disk(T0 + 60, "OK", "CRITICAL", "97")
        self.run_engine(T0 + 70)
        incident_id = self.silence(T0 + 80, minutes=1440)
        revision = hashlib.sha256(self.path(incident_id).read_bytes()).hexdigest()[:16]
        operator_actions.close(self.state, incident_id, revision, "replaced", 4242, now=T0 + 90)
        self.disk(T0 + 600, "CRITICAL", "OK", "40")
        self.disk(T0 + 900, "OK", "CRITICAL", "98")
        self.run_engine(T0 + 910)
        old, new = self.all_records()
        self.assertEqual((old["id"], new["id"] != incident_id), (incident_id, True))
        self.assertEqual([f for f in alert_engine.MUTE_FIELDS if f in new], [])
        self.assertTrue(any("disk / at 98%" in text for text in self.sent()))

    def test_a_queued_delivery_is_still_sent(self):
        self.telegram.replies = [(500, {"ok": False, "description": "busy"})]   # first attempt fails
        self.disk(T0 + 60, "OK", "CRITICAL", "97")
        self.run_engine(T0 + 70)                             # queued, not delivered
        self.assertEqual(self.sent(), [])
        self.silence(T0 + 80, minutes=60)
        self.run_engine(T0 + 70 + 31)                        # the retry goes out despite the silence
        self.assertEqual(len(self.sent()), 1)

    def test_domain_and_master_notices_are_not_held(self):
        self.notified_warning()
        self.silence(T0 + 720, minutes=1440)
        pending = self.state / "domain" / "notifications" / "pending"
        pending.mkdir(parents=True)
        (pending / "0001.json").write_text(json.dumps({"event": "opened", "incident_id": "example.com",
                                                       "text": "example.com is DOWN", "created": T0 + 730}))
        self.run_engine(T0 + 740)
        self.assertTrue(any("example.com is DOWN" in text for text in self.sent()))

    def test_routed_domain_notices_are_not_held(self):
        # Integration with per-domain routing (main after 72f7e80): a note
        # naming its domain goes to that domain's chat, a legacy one to the
        # global chat, while an Agent occurrence is silenced.
        import domain_notifications
        custom = "-1004445556667"
        store = self.state / "domain-setup" / "notifications"
        store.mkdir(parents=True)
        (store / domain_notifications.STORE_FILE).write_text(json.dumps({
            "schema": domain_notifications.SCHEMA, "schema_version": 1,
            "domains": {"example.com": {"revision": 1, "mode": "telegram", "connection": "default",
                                        "destination": {"kind": "chat", "chat_id": custom}}}}))
        self.notified_warning()
        incident_id = self.silence(T0 + 720, minutes=1440)
        self.disk(T0 + 725, "WARNING", "CRITICAL", "97")       # held: the occurrence is silenced
        pending = self.state / "domain" / "notifications" / "pending"
        pending.mkdir(parents=True)
        for name, item in (("0001.json", {"domain": "example.com", "text": "example.com is DOWN"}),
                           ("0002.json", {"text": "legacy.com is DOWN"})):
            (pending / name).write_text(json.dumps(dict(item, event="opened", incident_id=name,
                                                        created=T0 + 730)))
        self.run_engine(T0 + 740)
        delivered = list(zip(self.telegram.chats, self.telegram.sent))
        self.assertTrue(any(chat == custom and "example.com is DOWN" in text for chat, text in delivered),
                        delivered)
        self.assertTrue(any(chat == CHAT and "legacy.com is DOWN" in text for chat, text in delivered),
                        delivered)
        self.assertFalse(any("CRITICAL" in text for _, text in delivered), delivered)
        self.assertEqual(list(pending.iterdir()), [])
        self.assertEqual(self.record(incident_id)["mute_minutes"], 1440)

    def test_agent_and_wildcard_silences_keep_their_meaning(self):
        self.disk(T0 + 60, "OK", "WARNING", "85")
        self.run_engine(T0 + 70)
        incident_id = self.silence(T0 + 80, minutes=10)
        silences = self.state / "alerts" / "silences.json"
        for target in (AGENT, "*"):
            with self.subTest(target=target):
                silences.write_text(json.dumps({"silences": [{"agent_id": target, "until": iso(T0 + 7200)}]}))
                self.run_engine(T0 + 80 + 600 + 10)          # own silence expired, server still silenced
                self.assertEqual(self.sent(), [])
        silences.unlink()
        self.run_engine(T0 + 80 + 600 + 20)
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual(self.record(incident_id)["mute_reason"], "planned work")   # kept through saves

    def test_malformed_or_legacy_silence_fields_do_not_hold_anything(self):
        self.disk(T0 + 60, "OK", "WARNING", "85")
        self.run_engine(T0 + 70)
        incident_id = self.open_incidents()[0]["id"]
        record = self.record(incident_id)
        record.update({"mute_until": "tomorrow", "muted_at": T0 + 80, "mute_minutes": 60,
                       "muted_by": {"uid": 1}, "mute_reason": "x"})
        self.path(incident_id).write_text(json.dumps(record))
        self.run_engine(T0 + 700)
        self.assertEqual(len(self.sent()), 1)

    def test_extreme_or_future_silence_values_do_not_hold_anything(self):
        # Each would hold the opening for ever (or for years) if accepted.
        cases = {
            "far future": {"mute_until": 10 ** 18 + 3600, "muted_at": 10 ** 18},
            "beyond 64 bits": {"mute_until": 2 ** 64 + 3600, "muted_at": 2 ** 64},
            "infinite": {"mute_until": float("inf"), "muted_at": float("inf")},
            "start after the run": {"mute_until": T0 + 7200 + 3600, "muted_at": T0 + 7200},
            "reason with a control character": {"mute_reason": "planned\x00work"},
            "uid over 32 bits": {"muted_by": {"uid": 2 ** 32, "user": None}},
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.doCleanups()                                      # a fresh state and outbox
                self.setUp()
                self.disk(T0 + 60, "OK", "WARNING", "85")
                self.run_engine(T0 + 70)
                incident_id = self.silence(T0 + 80, minutes=60)        # a real silence first
                record = dict(self.record(incident_id), **change)
                self.path(incident_id).write_text(json.dumps(record))
                self.run_engine(T0 + 700)                              # hold over: sent despite the fields
                self.assertEqual(len(self.sent()), 1, self.sent())
                self.assertTrue(self.record(incident_id)["notified"])

    def test_the_engine_rule_matches_the_view_rule(self):
        good = {"mute_until": T0 + 1800, "muted_at": T0, "mute_minutes": 30,
                "muted_by": {"uid": 7, "user": None}, "mute_reason": "r", "state": "open"}
        variants = [{}, {"mute_until": "x"}, {"mute_minutes": 4}, {"mute_minutes": 1441}, {"mute_minutes": True},
                    {"mute_until": T0 + 1801}, {"muted_by": {"uid": True}}, {"muted_by": "x"}, {"mute_reason": ""},
                    {"mute_reason": None}, {"muted_at": None},
                    {"mute_until": 10 ** 18 + 1800, "muted_at": 10 ** 18},
                    {"mute_until": float("inf"), "muted_at": float("inf")}, {"mute_until": float("nan")},
                    {"mute_until": T0 + 3600, "muted_at": T0 + 1800},
                    {"muted_by": {"uid": -1}}, {"muted_by": {"uid": 2 ** 32}}, {"muted_by": {"uid": 7, "user": 7}},
                    {"mute_reason": "a\tb"}, {"mute_reason": " r"}, {"mute_reason": "x" * 161}]
        for change in variants:
            for now in (T0 + 1799, T0 + 1800):
                with self.subTest(change=change, now=now):
                    raw = dict(good, **change)
                    self.assertEqual(alert_engine.muted(raw, now), operator_view.mute_of(raw, now) is not None)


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
        self.assertEqual(output.count("Its new chat ID is ***7890 (masked)"), 1)
        self.assertNotIn("1234567890", output)
        self.assertNotIn(TOKEN, output)
        self.assertEqual(self.sent(), [])

    def assert_no_ids(self, *secrets):
        alerts = self.state / "alerts"
        texts = {"log": self.log.getvalue(), "state": (alerts / "state.json").read_text(),
                 "status": (alerts / "channel-status.json").read_text()}
        for name, text in texts.items():
            for secret in secrets:
                with self.subTest(file=name, secret=secret[:8]):
                    self.assertNotIn(secret, text)

    def test_telegram_error_text_is_never_logged_or_saved(self):
        """Telegram's description can name the original chat, a migrated
        chat and (echoed) the token: only codes are logged and saved."""
        migrated = "-1009998887776"
        description = f"Bad Request: chat {CHAT} moved to {migrated}; token {TOKEN}"
        self.telegram.replies = [
            (500, {"ok": False, "description": description}),
            (400, {"ok": False, "description": description,
                   "parameters": {"migrate_to_chat_id": int(migrated)}})]
        self.change(T0 + 60, "disk", "OK", "CRITICAL", {"usage_percent": "93"})
        self.run_engine(T0 + 70)    # retryable: WARN
        self.run_engine(T0 + 101)   # migrated: ERROR
        output = self.log.getvalue()
        self.assertIn("telegram: delivery failing: Telegram had a server error (HTTP 500).", output)
        self.assertIn("telegram: the group became a supergroup with a new chat ID (HTTP 400). "
                      "Its new chat ID is ***7776 (masked);", output)
        state = json.loads((self.state / "alerts" / "state.json").read_text())
        self.assertEqual(state["channels"]["telegram"]["config_error"], "chat_migrated")
        status = json.loads((self.state / "alerts" / "channel-status.json").read_text())
        self.assertEqual((status["global"]["delivery"], status["global"]["reason"]),
                         ("config_error", "chat_migrated"))
        self.assert_no_ids(CHAT, CHAT.lstrip("-"), migrated, migrated.lstrip("-"), TOKEN,
                           "moved to")

    def test_raw_text_left_by_an_earlier_version_is_scrubbed(self):
        migrated = "-1009998887776"
        path = self.state / "alerts" / "state.json"
        state = json.loads(path.read_text())
        state["channels"] = {"telegram": {"failing_since": T0, "config_error":
                                          f"Bad Request: migrated to {migrated}"}}
        path.write_text(json.dumps(state))
        self.run_engine(T0 + 60)
        state = json.loads(path.read_text())
        self.assertEqual(state["channels"]["telegram"]["config_error"], "refused")
        self.assert_no_ids(migrated, migrated.lstrip("-"))

    # -- legacy raw failure text (review round 2) --------------------------

    MIGRATED = "-1009998887776"

    def legacy_text(self):
        return f"Bad Request: chat {CHAT} moved to {self.MIGRATED}; token {TOKEN}"

    def legacy_state(self):
        """state.json as an earlier version left it: raw text as config_error."""
        path = self.state / "alerts" / "state.json"
        state = json.loads(path.read_text())
        state["channels"] = {"telegram": {"failing_since": T0, "config_error": self.legacy_text()}}
        state["routes"] = {"0123456789abcdef": {"masked": "***7776", "failing_since": T0,
                                                "config_error": self.legacy_text()}}
        path.write_text(json.dumps(state))
        return state

    def assert_clean(self, stage, *names):
        secrets = (CHAT, CHAT.lstrip("-"), self.MIGRATED, self.MIGRATED.lstrip("-"), TOKEN,
                   "moved to")
        alerts = self.state / "alerts"
        texts = {"log": self.log.getvalue()}
        for name in names:
            texts[name] = (alerts / name).read_text()
        for name, text in texts.items():
            for secret in secrets:
                with self.subTest(stage=stage, file=name, secret=secret[:8]):
                    self.assertNotIn(secret, text)

    def test_legacy_text_never_reaches_a_new_commit_or_state(self):
        """Loaded state is scrubbed before anything is written: a run that
        stops after its commit record (before delivery), its recovery and
        the retry write no secret."""
        self.legacy_state()
        self.change(T0 + 60, "disk", "OK", "CRITICAL", {"usage_percent": "93"})

        class Crash(BaseException):
            pass

        with patch.object(alert_engine.AlertEngine, "_apply_commit", side_effect=Crash):
            with self.assertRaises(Crash):
                self.run_engine(T0 + 70)
        self.assertTrue((self.state / "alerts" / alert_engine.COMMIT_FILE).exists())
        self.assert_clean("crashed before delivery", alert_engine.COMMIT_FILE)

        self.telegram.replies = [(502, {"ok": False, "description": self.legacy_text()})]
        self.run_engine(T0 + 80)   # recovery, then a failed retry
        self.assertFalse((self.state / "alerts" / alert_engine.COMMIT_FILE).exists())
        self.assert_clean("recovered", "state.json", "channel-status.json")
        state = json.loads((self.state / "alerts" / "state.json").read_text())
        self.assertEqual(state["channels"]["telegram"]["config_error"], "refused")

        self.run_engine(T0 + 111)   # retried after the backoff: sent
        self.assertEqual(len(self.sent()), 1)
        self.assert_clean("retried", "state.json", "channel-status.json")

    def test_recovered_commit_is_rewritten_before_it_is_applied(self):
        """A commit record an earlier version wrote with raw text: rewritten
        without it before anything is applied, so even a second stop
        leaves no secret on disk."""
        commit = {"version": alert_engine.COMMIT_VERSION, "incidents": {}, "outbox": [],
                  "remove": [], "cursor": {"files": {}}, "state": self.legacy_state()}
        path = self.state / "alerts" / alert_engine.COMMIT_FILE
        path.write_text(json.dumps(commit))
        self.assertTrue(alert_engine.valid_commit(commit))

        class Crash(BaseException):
            pass

        with patch.object(alert_engine.AlertEngine, "_apply_commit", side_effect=Crash):
            with self.assertRaises(Crash):
                self.run_engine(T0 + 60)
        self.assert_clean("rewritten", alert_engine.COMMIT_FILE)
        self.assertEqual(json.loads(path.read_text())["state"]["channels"]["telegram"]
                         ["config_error"], "refused")

        self.run_engine(T0 + 61)   # recovery completes, then a normal run
        self.assertFalse(path.exists())
        self.assert_clean("applied", "state.json", "channel-status.json")
        routes = json.loads((self.state / "alerts" / "state.json").read_text()).get("routes", {})
        self.assertEqual(routes, {})   # nothing queued for it: forgotten

    def test_every_failure_maps_to_a_known_code(self):
        cases = ((0, None, "unreachable"), (429, None, "rate_limited"), (502, None, "server_error"),
                 (400, None, "bad_request"), (401, None, "unauthorized"), (403, None, "forbidden"),
                 (404, None, "not_found"), (409, None, "refused"), (400, "-1001", "chat_migrated"))
        for status, migrate_to, expected in cases:
            with self.subTest(status=status):
                error = alert_telegram.TelegramError(f"text {CHAT} {TOKEN}", status=status,
                                                     migrate_to=migrate_to)
                code, text = alert_engine.failure(error)
                self.assertEqual(code, expected)
                self.assertNotIn(CHAT, text)
                self.assertNotIn(TOKEN, text)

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
