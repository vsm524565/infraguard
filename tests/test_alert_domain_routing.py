"""Per-domain routing of domain notifications in the alert engine (runtime B1,
master/alert_domain_routing.py). The real engine runs against a temporary
state directory with a local stand-in for the Telegram Bot API; nothing
leaves the machine.

    python3 -m unittest tests.test_alert_domain_routing -v
"""

import contextlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_alerting import CHAT, TOKEN, FakeTelegram, alert_config, alert_engine, \
    alert_telegram

import alert_domain_routing as routing  # noqa: E402  (master/ is on sys.path)
import alert_status_view  # noqa: E402
import domain_notifications  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
CUSTOM = "-1004445556667"
OTHER = "-1007778889990"
T0 = 1795000000
BASELINE = "a868a8357e36c1b1fbabcb748cca0568ae6015e7"


def entry(revision=1, mode="telegram", chat_id=None):
    destination = {"kind": "chat", "chat_id": chat_id} if chat_id else {"kind": "global"}
    return {"revision": revision, "mode": mode, "connection": "default",
            "destination": None if mode == "none" else destination}


class RoutingCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.telegram = FakeTelegram()
        self.addCleanup(self.telegram.stop)
        for target, name, value in ((alert_telegram, "API_URL", self.telegram.url),
                                    (alert_engine, "GAP_THRESHOLD", 10 ** 9)):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.settings = alert_config.AlertSettings({
            "ALERT_CHANNELS": "telegram", "ALERT_TELEGRAM_TOKEN": TOKEN,
            "ALERT_TELEGRAM_CHAT_ID": CHAT, "ALERT_MASTER_NAME": "lab-master"})
        self.pending_dir = self.state / "domain" / "notifications" / "pending"
        self.pending_dir.mkdir(parents=True)
        self.store_dir = self.state / "domain-setup" / "notifications"
        self.alerts = self.state / "alerts"
        self.now = T0
        self.output = ""
        self.run_engine()   # first run: bootstrap

    def note(self, domain="example.com", event="opened", incident="inc-1", created=None,
             legacy=False, **extra):
        item = {"event": event, "incident_id": incident, "created": created or self.now,
                "text": f"[DOMAIN] {domain} {event}", **extra}
        if not legacy:
            item["domain"] = domain
        path = self.pending_dir / f"{int(self.now)}-{incident}-{event}.json"
        path.write_text(json.dumps(item))
        return path

    def prefs(self, domains, raw=None):
        self.store_dir.mkdir(parents=True, exist_ok=True)
        path = self.store_dir / domain_notifications.STORE_FILE
        path.write_text(raw if raw is not None else json.dumps(
            {"schema": domain_notifications.SCHEMA, "schema_version": 1, "domains": domains}))

    def run_engine(self, at=None, settings=None):
        self.now = self.now if at is None else at
        with contextlib.redirect_stdout(io.StringIO()) as output:
            alert_engine.AlertEngine(self.state, settings or self.settings, now=self.now).run()
        self.output += output.getvalue()
        return output.getvalue()

    def status(self):
        return json.loads((self.alerts / routing.STATUS_FILE).read_text())

    def routed_files(self):
        return sorted((self.alerts / "outbox" / routing.ROUTES_CHANNEL).glob("*.json"))

    def assert_redacted(self):
        texts = [self.output, (self.alerts / routing.STATUS_FILE).read_text(),
                 (self.alerts / "state.json").read_text()]
        for text in texts:
            for secret in (CUSTOM, OTHER, CUSTOM.lstrip("-"), OTHER.lstrip("-"), TOKEN):
                self.assertNotIn(secret, text)


class Routing(RoutingCase):
    def test_absent_preferences_keep_the_global_route(self):
        self.note()
        self.run_engine()
        self.assertEqual(self.telegram.chats, [CHAT])
        self.assertEqual(self.telegram.sent, ["lab-master [DOMAIN] example.com opened"])
        prefs = self.status()["preferences"]
        self.assertEqual((prefs["state"], prefs["hold"], prefs["adopted"]), ("absent", None, {}))

    def test_none_suppresses_and_consumes_the_note(self):
        self.prefs({"example.com": entry(revision=2, mode="none")})
        path = self.note()
        self.run_engine()
        self.assertEqual(self.telegram.sent, [])
        self.assertFalse(path.exists())
        self.assertEqual(list((self.alerts / "outbox").rglob("*.json")), [])
        self.assertIn("not sent: notifications are off for example.com", self.output)
        prefs = self.status()["preferences"]
        self.assertEqual((prefs["suppressed"], prefs["adopted"]), (1, {"example.com": 2}))

    def test_global_and_custom_destinations(self):
        self.prefs({"example.com": entry(revision=4, chat_id=CUSTOM), "other.com": entry()})
        self.note("example.com", incident="inc-1")
        self.note("other.com", incident="inc-2")
        self.run_engine()
        self.assertEqual(sorted(zip(self.telegram.chats, self.telegram.sent)), sorted([
            (CHAT, "lab-master [DOMAIN] other.com opened"),
            (CUSTOM, "lab-master [DOMAIN] example.com opened")]))
        self.assertEqual(self.routed_files(), [])
        self.assertEqual(self.status()["preferences"]["adopted"],
                         {"example.com": 4, "other.com": 1})
        self.assertIn("telegram-routes: sent domain inc-1 opened to ***6667", self.output)
        self.assert_redacted()

    def test_legacy_note_is_global_and_never_guessed_from_text(self):
        self.prefs({"example.com": entry(mode="none")})
        self.note(legacy=True)   # its text names example.com
        self.run_engine()
        self.assertEqual(self.telegram.chats, [CHAT])
        self.assertIn("has no domain field; sent to the global chat", self.output)
        self.assertEqual(self.status()["preferences"]["legacy"], 1)

    def test_invalid_domain_field_is_an_unreadable_note(self):
        path = self.note(domain="Example.COM")
        self.run_engine()
        self.assertFalse(path.exists())
        self.assertEqual(self.telegram.sent, [])
        self.assertIn("unreadable notification", self.output)


class Holding(RoutingCase):
    def test_corrupt_store_holds_every_note_until_fixed(self):
        self.prefs({}, raw="{corrupt")
        paths = [self.note(incident="inc-1"), self.note(incident="inc-2", legacy=True)]
        self.run_engine()
        self.run_engine(at=self.now + 30)
        self.assertEqual(self.telegram.sent, [])
        self.assertTrue(all(path.exists() for path in paths))
        prefs = self.status()["preferences"]
        self.assertEqual((prefs["state"], prefs["hold"], prefs["held_notes"], prefs["adopted"]),
                         ("unreadable", "preferences_unreadable", 2, {}))
        self.assertEqual(self.output.count("notification preferences cannot be read"), 1)
        self.prefs({"example.com": entry(chat_id=CUSTOM)})
        self.run_engine(at=self.now + 30)
        self.assertEqual(sorted(self.telegram.chats), sorted([CHAT, CUSTOM]))
        self.assertIn("notification preferences readable again", self.output)

    @unittest.skipIf(os.geteuid() == 0, "root reads any file")
    def test_permission_denied_is_unreadable_not_absent(self):
        self.prefs({})
        self.store_dir.chmod(0)
        self.addCleanup(self.store_dir.chmod, 0o750)
        path = self.note()
        self.run_engine()
        self.assertTrue(path.exists())
        self.assertEqual(self.status()["preferences"]["state"], "unreadable")

    def test_invalid_override_path_holds(self):
        path = self.note()
        with patch.dict(os.environ, {"INFRAGUARD_DOMAIN_NOTIFICATIONS_DIR": "relative/dir"}):
            self.run_engine()
        self.assertTrue(path.exists())
        self.assertEqual(self.status()["preferences"]["hold"], "preferences_unreadable")

    def test_no_channel_holds_and_adopts_nothing(self):
        self.prefs({"example.com": entry(chat_id=CUSTOM)})
        path = self.note()
        self.run_engine(settings=alert_config.AlertSettings(dict(alert_config.DEFAULTS)))
        self.assertTrue(path.exists())
        status = self.status()
        self.assertEqual((status["alerting_enabled"], status["global"]["delivery"],
                          status["preferences"]["hold"], status["preferences"]["adopted"]),
                         (False, "disabled", "alerting_disabled", {}))


class Delivery(RoutingCase):
    def test_bound_route_survives_a_later_preference_change(self):
        self.prefs({"example.com": entry(chat_id=CUSTOM)})
        self.note(incident="inc-1")
        self.telegram.replies = [(500, {"ok": False, "description": "busy"})]
        self.run_engine()
        self.assertEqual(len(self.routed_files()), 1)
        self.prefs({"example.com": entry(revision=2, mode="none")})
        self.note(incident="inc-2")
        self.run_engine(at=self.now + 60)
        self.assertEqual(self.telegram.chats, [CUSTOM])   # queued earlier: still sent
        self.assertEqual(self.telegram.sent, ["lab-master [DOMAIN] example.com opened"])
        self.assertEqual(self.status()["preferences"]["suppressed"], 1)   # pending: dropped

    def test_a_failing_destination_blocks_only_itself(self):
        self.prefs({"example.com": entry(chat_id=CUSTOM), "other.com": entry(chat_id=OTHER),
                    "third.com": entry()})
        self.note("example.com", incident="inc-1")
        self.note("example.com", incident="inc-2")
        self.note("other.com", incident="inc-3")
        self.note("third.com", incident="inc-4")
        self.telegram.replies = [(200, {"ok": True, "result": {}}),   # global
                                 (400, {"ok": False, "error_code": 400,
                                        "description": f"Bad Request: chat {CUSTOM} not found"})]
        self.run_engine()
        self.assertEqual(self.telegram.chats, [CHAT, OTHER])
        self.assertEqual(len(self.routed_files()), 2)   # both inc-1 and inc-2 wait, in order
        self.assertIn("telegram-routes: ***6667: Telegram refused the message (wrong chat ID?) "
                      "(HTTP 400). Retrying hourly.", self.output)
        status = self.status()
        self.assertEqual((status["global"]["delivery"], status["routes"]),
                         ("ok", [{"masked": "***6667", "queued": 2, "delivery": "config_error",
                                  "reason": "bad_request", "failing_since": T0,
                                  "dropped_at": None}]))
        self.run_engine(at=self.now + 60)   # backing off: not tried again
        self.assertEqual(len(self.telegram.chats), 2)
        self.run_engine(at=self.now + alert_engine.CONFIG_ERROR_RETRY)
        self.assertEqual(self.telegram.chats[2:], [CUSTOM, CUSTOM])
        self.assertIn("delivery to ***6667 restored", self.output)
        self.assertEqual(self.status()["routes"], [])
        self.assertNotIn(routing.route_key(CUSTOM), json.loads(
            (self.alerts / "state.json").read_text()).get("routes", {}))
        self.assert_redacted()

    def test_telegram_error_text_never_reaches_logs_state_or_status(self):
        """The original chat, a different migrated chat and the token, all
        in Telegram's description: only codes and masked IDs remain."""
        migrated = "-1003332221110"
        description = f"Bad Request: chat {CUSTOM} moved to {migrated}; token {TOKEN}"
        self.prefs({"example.com": entry(chat_id=CUSTOM)})
        self.note()
        self.telegram.replies = [
            (502, {"ok": False, "description": description}),
            (400, {"ok": False, "description": description,
                   "parameters": {"migrate_to_chat_id": int(migrated)}})]
        self.run_engine()
        self.run_engine(at=self.now + 31)
        self.assertIn("telegram-routes: delivery to ***6667 failing: Telegram had a server error "
                      "(HTTP 502).", self.output)
        self.assertIn("telegram-routes: ***6667: the group became a supergroup with a new chat ID "
                      "(HTTP 400). Save its new chat ID (***1110) for this domain.", self.output)
        state = json.loads((self.alerts / "state.json").read_text())
        self.assertEqual(state["routes"][routing.route_key(CUSTOM)],
                         {"masked": "***6667", "config_error": "chat_migrated",
                          "failing_since": self.now - 31})
        self.assertEqual(self.status()["routes"][0]["reason"], "chat_migrated")
        texts = [self.output, (self.alerts / routing.STATUS_FILE).read_text(),
                 (self.alerts / "state.json").read_text()]
        for text in texts:
            for secret in (CUSTOM, CUSTOM.lstrip("-"), migrated, migrated.lstrip("-"), TOKEN,
                           "moved to"):
                self.assertNotIn(secret, text)

    def test_no_secret_survives_failure_crash_and_retry(self):
        """Both queues refused (descriptions naming the original chats, a
        different migrated chat and the token), then a run stopped after
        its commit record, then recovery and a successful retry."""
        migrated = "-1003332221110"
        description = f"Bad Request: chat {CUSTOM} {CHAT} moved to {migrated}; token {TOKEN}"
        refusal = (400, {"ok": False, "description": description,
                         "parameters": {"migrate_to_chat_id": int(migrated)}})
        self.prefs({"example.com": entry(chat_id=CUSTOM), "other.com": entry()})
        self.note("example.com", incident="inc-1")
        self.note("other.com", incident="inc-2")
        self.telegram.replies = [refusal, refusal]   # global first, then the route
        self.run_engine()
        never = (migrated, migrated.lstrip("-"), TOKEN, "moved to")
        nowhere = never + (CHAT, CHAT.lstrip("-"), CUSTOM, CUSTOM.lstrip("-"))

        def check(stage):
            texts = {"log": self.output, "state": (self.alerts / "state.json").read_text(),
                     "status": (self.alerts / routing.STATUS_FILE).read_text()}
            commit = self.alerts / alert_engine.COMMIT_FILE
            if commit.exists():
                record = json.loads(commit.read_text())
                for item in record["outbox"]:
                    item["data"].pop("route", None)   # the bound route is the only full ID
                texts["commit"] = json.dumps(record)
            for name, text in texts.items():
                for secret in nowhere:
                    with self.subTest(stage=stage, file=name, secret=secret[:8]):
                        self.assertNotIn(secret, text)
            for path in self.alerts.rglob("*.json"):   # outbox entries included
                for secret in never:
                    with self.subTest(stage=stage, file=path.name, secret=secret[:8]):
                        self.assertNotIn(secret, path.read_text())

        check("refused")
        state = json.loads((self.alerts / "state.json").read_text())
        self.assertEqual((state["channels"]["telegram"]["config_error"],
                          state["routes"][routing.route_key(CUSTOM)]["config_error"]),
                         ("chat_migrated", "chat_migrated"))

        class Crash(BaseException):
            pass

        self.note("example.com", incident="inc-3")
        with patch.object(alert_engine.AlertEngine, "_apply_commit", side_effect=Crash):
            with self.assertRaises(Crash):
                self.run_engine(at=self.now + 30)
        self.assertTrue((self.alerts / alert_engine.COMMIT_FILE).exists())
        check("crashed")

        self.run_engine(at=self.now + alert_engine.CONFIG_ERROR_RETRY)   # recovery, then retry
        self.assertFalse((self.alerts / alert_engine.COMMIT_FILE).exists())
        self.assertEqual(sorted(self.telegram.chats), sorted([CHAT, CUSTOM, CUSTOM]))
        self.assertEqual(self.status()["routes"], [])
        check("retried")

    def test_summary_covers_only_the_global_queue(self):
        self.prefs({"example.com": entry(chat_id=CUSTOM)})
        for number in range(3):
            self.note(f"site{number}.com", incident=f"inc-{number}")
        self.note("example.com", incident="inc-9")
        with patch.object(alert_engine, "BURST_LIMIT", 2):
            self.run_engine()
        self.assertEqual(sorted(self.telegram.chats), sorted([CHAT, CUSTOM]))
        summary = self.telegram.sent[self.telegram.chats.index(CHAT)]
        self.assertTrue(summary.startswith("lab-master [SUMMARY] 3 alerts"))
        self.assertNotIn("example.com", summary)

    def test_crash_after_the_commit_record_keeps_the_route(self):
        self.prefs({"example.com": entry(chat_id=CUSTOM)})
        path = self.note()

        class Crash(BaseException):
            pass

        with patch.object(alert_engine.AlertEngine, "_apply_commit", side_effect=Crash):
            with self.assertRaises(Crash):
                self.run_engine()
        commit = json.loads((self.alerts / alert_engine.COMMIT_FILE).read_text())
        self.assertTrue(alert_engine.valid_commit(commit))
        self.assertEqual(commit["outbox"][0]["data"]["route"], {"kind": "chat", "chat_id": CUSTOM})
        self.prefs({"example.com": entry(revision=2)})   # changed before recovery
        self.run_engine(at=self.now + 30)
        self.assertEqual(self.telegram.chats, [CUSTOM])
        self.assertFalse(path.exists())
        self.run_engine(at=self.now + 60)
        self.assertEqual(len(self.telegram.sent), 1)

    def test_outbox_entries_and_routes_are_validated(self):
        data = {"id": "x", "label": "l", "text": "t", "created": 1, "next_attempt": 1,
                "attempts": 0}
        route = {"kind": "chat", "chat_id": CUSTOM}
        cases = ((routing.ROUTES_CHANNEL, dict(data, route=route), True),
                 ("telegram", data, True),
                 (routing.ROUTES_CHANNEL, data, False),
                 ("telegram", dict(data, route=route), False),
                 (routing.ROUTES_CHANNEL, dict(data, route=dict(route, chat_id="12ab")), False),
                 (routing.ROUTES_CHANNEL, dict(data, route=dict(route, extra=1)), False))
        for channel, item, expected in cases:
            with self.subTest(channel=channel, item=item):
                self.assertEqual(alert_engine.valid_outbox_entry(
                    {"channel": channel, "name": "000000000000001-0000-x.json", "data": item}),
                    expected)
        bad = self.alerts / "outbox" / routing.ROUTES_CHANNEL
        bad.mkdir(parents=True, exist_ok=True)
        (bad / "000000000000001-0000-x.json").write_text(json.dumps(data))
        self.run_engine()
        self.assertEqual(self.routed_files(), [])
        self.assertEqual(self.telegram.sent, [])

    @unittest.skipIf(os.geteuid() == 0, "modes are checked for the service user")
    def test_restricted_modes_and_fresh_status(self):
        self.prefs({"example.com": entry(chat_id=CUSTOM)})
        self.note()
        self.telegram.replies = [(500, {"ok": False, "description": "busy"})]
        self.run_engine(at=T0 + 300)
        routes = self.alerts / "outbox" / routing.ROUTES_CHANNEL
        self.assertEqual(stat.S_IMODE(routes.stat().st_mode) & 0o027, 0)
        for path in (*self.routed_files(), self.alerts / routing.STATUS_FILE):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        status = self.status()
        self.assertEqual((status["schema"], status["generated_at"], status["run_interval_seconds"]),
                         (routing.STATUS_SCHEMA, T0 + 300, 30))
        self.assertEqual(status["routes"][0]["delivery"], "failing")
        lock = open(self.alerts / "run.lock", "a")
        self.addCleanup(lock.close)
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_EX)
        self.run_engine(at=T0 + 600)   # skipped run: the status is not refreshed
        self.assertEqual(self.status()["generated_at"], T0 + 300)
        self.assert_redacted()


class Attribution(RoutingCase):
    """B2: routed entries name their domain; the status attributes them
    by full chat ID in memory, never by masked suffix; drops stay
    reported for 24 hours."""

    def projected(self):
        alerting = alert_status_view.project(
            alert_status_view.read_status(str(self.alerts / routing.STATUS_FILE)), self.now)
        self.assertEqual(alerting["evidence"], "fresh", alerting)   # the engine's own file is valid
        return alerting

    def queue(self, chat_id, name, created, domain=None, legacy=False, **extra):
        directory = self.alerts / "outbox" / routing.ROUTES_CHANNEL
        directory.mkdir(parents=True, exist_ok=True)
        data = {"id": name, "label": name, "text": f"text {name}", "created": created,
                "attempts": 0, "next_attempt": created,
                "route": {"kind": "chat", "chat_id": chat_id}, **extra}
        if not legacy:
            data["domain"] = domain or "example.com"
        path = directory / f"{int(created * 1000):015d}-0000-{name}.json"
        path.write_text(json.dumps(data))
        return path

    def test_routed_entry_keeps_its_domain_through_crash_and_recovery(self):
        self.prefs({"example.com": entry(revision=3, chat_id=CUSTOM)})
        self.note()

        class Crash(BaseException):
            pass

        with patch.object(alert_engine.AlertEngine, "_apply_commit", side_effect=Crash):
            with self.assertRaises(Crash):
                self.run_engine()
        record = json.loads((self.alerts / alert_engine.COMMIT_FILE).read_text())
        self.assertEqual(record["outbox"][0]["data"]["domain"], "example.com")
        self.assertTrue(alert_engine.valid_commit(record))
        self.telegram.replies = [(500, {"ok": False, "description": "busy"})]
        self.run_engine(at=self.now + 30)                    # recovery, then a failed send
        (path,) = self.routed_files()
        self.assertEqual(json.loads(path.read_text())["domain"], "example.com")   # retry kept it
        status = self.status()
        self.assertEqual(status["domains"]["example.com"], {
            "destination": "chat", "earlier_queued": 0,
            "current": {"delivery": "failing", "reason": None, "failing_since": self.now,
                        "dropped_at": None, "queued": 1}})
        self.assertEqual(status["preferences"]["unattributed_queued"], 0)
        self.projected()
        self.run_engine(at=self.now + 31)
        self.assertEqual(self.telegram.chats, [CUSTOM])
        self.assert_redacted()

    def test_domain_metadata_is_validated(self):
        data = {"id": "x", "label": "l", "text": "t", "created": 1, "next_attempt": 1,
                "attempts": 0}
        route = {"kind": "chat", "chat_id": CUSTOM}
        name = "000000000000001-0000-x.json"
        cases = ((routing.ROUTES_CHANNEL, dict(data, route=route, domain="example.com"), True),
                 (routing.ROUTES_CHANNEL, dict(data, route=route), True),        # legacy
                 (routing.ROUTES_CHANNEL, dict(data, route=route, domain="Example.com"), False),
                 (routing.ROUTES_CHANNEL, dict(data, route=route, domain=None), False),
                 (routing.ROUTES_CHANNEL, dict(data, route=route, domain=["a.com"]), False),
                 ("telegram", dict(data, domain="example.com"), False))
        for channel, item, expected in cases:
            with self.subTest(item=item):
                self.assertEqual(alert_engine.valid_outbox_entry(
                    {"channel": channel, "name": name, "data": item}), expected)

    def test_invalid_domain_is_unreadable_never_legacy_or_global(self):
        path = self.queue(CUSTOM, "bad", self.now, domain="not a domain")
        self.run_engine()
        self.assertFalse(path.exists())
        self.assertEqual(self.telegram.sent, [])
        self.assertIn(f"telegram-routes: unreadable notification {path.name} removed.", self.output)
        self.assertEqual(self.status()["preferences"]["unattributed_queued"], 0)

    def test_legacy_routed_entry_is_sent_and_never_attributed(self):
        self.prefs({"example.com": entry(revision=2, chat_id=CUSTOM)})
        self.telegram.replies = [(500, {"ok": False, "description": "busy"})]
        self.queue(CUSTOM, "old", self.now, legacy=True)
        self.run_engine()
        status = self.status()
        self.assertEqual(status["preferences"]["unattributed_queued"], 1)
        self.assertEqual(status["domains"]["example.com"]["current"]["queued"], 0)
        self.assertEqual(status["domains"]["example.com"]["earlier_queued"], 0)
        self.projected()
        self.run_engine(at=self.now + 31)
        self.assertEqual(self.telegram.chats, [CUSTOM])
        self.assertEqual(self.status()["preferences"]["unattributed_queued"], 0)

    def test_route_change_separates_current_from_earlier(self):
        self.prefs({"example.com": entry(revision=1, chat_id=CUSTOM)})
        self.note()
        self.telegram.replies = [(400, {"ok": False, "description": "chat not found"})]
        self.run_engine()                                     # bound to CUSTOM, refused
        self.prefs({"example.com": entry(revision=2, chat_id=OTHER)})
        self.run_engine(at=self.now + 30)
        status = self.status()
        self.assertEqual(status["preferences"]["adopted"], {"example.com": 2})
        self.assertEqual(status["domains"]["example.com"], {
            "destination": "chat", "earlier_queued": 1,
            "current": {"delivery": "ok", "reason": None, "failing_since": None,
                        "dropped_at": None, "queued": 0}})   # CUSTOM's refusal is not OTHER's
        self.assertEqual([row["delivery"] for row in status["routes"]], ["config_error"])
        alerting = self.projected()
        runtime = alert_status_view.domain_runtime(
            "example.com", entry(revision=2, chat_id=OTHER), alerting)
        self.assertEqual((runtime["adoption"], runtime["delivery"], runtime["earlier_queued"]),
                         ("current", "no_recent_failure", 1))
        self.prefs({"example.com": entry(revision=3)})        # now the global chat
        self.run_engine(at=self.now + 30)
        row = self.status()["domains"]["example.com"]
        self.assertEqual((row["destination"], row["current"], row["earlier_queued"]),
                         ("global", None, 1))
        self.prefs({})                                        # entry removed, one still queued
        self.run_engine(at=self.now + 30)
        status = self.status()
        self.assertEqual(status["domains"], {"example.com": {
            "destination": "unconfigured", "current": None, "earlier_queued": 1}})
        self.assertEqual(status["preferences"]["adopted"], {})
        self.projected()
        self.assert_redacted()

    def test_hold_reports_no_adoption_or_attribution(self):
        self.prefs({"example.com": entry(chat_id=CUSTOM)})
        self.queue(CUSTOM, "q1", self.now)
        self.prefs({}, raw="{broken")
        self.run_engine()
        prefs = self.status()["preferences"]
        self.assertEqual((prefs["hold"], prefs["adopted"], prefs["unattributed_queued"]),
                         ("preferences_unreadable", {}, None))
        self.assertEqual(self.status()["domains"], {})
        self.projected()

    def test_a_drop_is_reported_for_24_hours_never_as_delivered(self):
        self.prefs({"example.com": entry(chat_id=CUSTOM)})
        day = alert_engine.MAX_NOTIFICATION_AGE
        old = self.queue(CUSTOM, "old", self.now - day - 1)
        self.queue(CUSTOM, "new", self.now)
        self.run_engine()
        self.assertFalse(old.exists())
        self.assertEqual(self.telegram.sent, ["text new"])    # a later send succeeded
        self.assertIn("dropped old for ***6667 after 24 h", self.output)
        key = routing.route_key(CUSTOM)
        state = json.loads((self.alerts / "state.json").read_text())
        self.assertEqual(state["routes"][key], {"masked": "***6667", "dropped_at": self.now})
        current = self.status()["domains"]["example.com"]["current"]
        self.assertEqual((current["delivery"], current["dropped_at"], current["queued"]),
                         ("failing", self.now, 0))
        self.assertEqual(self.status()["routes"], [
            {"masked": "***6667", "queued": 0, "delivery": "failing", "reason": None,
             "failing_since": None, "dropped_at": self.now}])
        runtime = alert_status_view.domain_runtime("example.com", entry(chat_id=CUSTOM),
                                                   self.projected())
        self.assertEqual((runtime["delivery"], runtime["dropped_at"]), ("failing", self.now))
        dropped = self.now
        self.run_engine(at=dropped + day)                     # restart: still reported
        self.assertEqual(self.status()["domains"]["example.com"]["current"]["dropped_at"], dropped)
        self.run_engine(at=dropped + day + 1)                 # expired
        self.assertEqual(self.status()["routes"], [])
        self.assertEqual(self.status()["domains"]["example.com"]["current"]["delivery"], "ok")
        self.assertNotIn(key, json.loads((self.alerts / "state.json").read_text())["routes"])
        self.assert_redacted()

    def test_drop_is_saved_before_the_entry_is_removed(self):
        self.prefs({"example.com": entry(chat_id=CUSTOM)})
        path = self.queue(CUSTOM, "old", self.now - alert_engine.MAX_NOTIFICATION_AGE - 1)
        real = Path.unlink

        class Crash(BaseException):
            pass

        def unlink(target, *args, **kwargs):
            if target.name == path.name:
                raise Crash
            return real(target, *args, **kwargs)

        with patch.object(Path, "unlink", unlink):
            with self.assertRaises(Crash):
                self.run_engine()
        state = json.loads((self.alerts / "state.json").read_text())
        self.assertEqual(state["routes"][routing.route_key(CUSTOM)]["dropped_at"], self.now)
        self.assertTrue(path.exists())
        self.run_engine(at=self.now + 30)                     # dropped again: still reported
        self.assertFalse(path.exists())
        self.assertEqual(self.status()["domains"]["example.com"]["current"]["delivery"], "failing")

    def test_global_drop_is_reported_after_a_later_success(self):
        directory = self.alerts / "outbox" / "telegram"
        directory.mkdir(parents=True, exist_ok=True)
        created = self.now - alert_engine.MAX_NOTIFICATION_AGE - 1
        for name, when in (("old", created), ("new", self.now)):
            (directory / f"{int(when * 1000):015d}-0000-{name}.json").write_text(json.dumps(
                {"id": name, "label": name, "text": name, "created": when, "attempts": 0,
                 "next_attempt": when}))
        self.run_engine()
        self.assertEqual(self.telegram.sent, ["new"])
        glob = self.status()["global"]
        self.assertEqual((glob["delivery"], glob["dropped_at"], glob["failing_since"]),
                         ("failing", self.now, None))
        self.projected()
        dropped = self.now
        self.run_engine(at=dropped + alert_engine.MAX_NOTIFICATION_AGE + 1)
        self.assertEqual(self.status()["global"]["delivery"], "ok")
        self.assertNotIn("dropped_at", json.loads(
            (self.alerts / "state.json").read_text())["channels"]["telegram"])


class Downgrade(RoutingCase):
    def baseline_engine(self):
        try:
            source = subprocess.run(["git", "-C", str(ROOT), "show",
                                     f"{BASELINE}:master/alert_engine.py"],
                                    capture_output=True, text=True, timeout=30, check=True).stdout
        except (OSError, subprocess.SubprocessError):
            self.skipTest("baseline alert_engine.py not available from git")
        path = self.state / "baseline_engine.py"
        path.write_text(source)
        spec = importlib.util.spec_from_file_location("baseline_alert_engine", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_an_older_engine_never_sends_routed_entries_to_the_global_chat(self):
        old = self.baseline_engine()
        self.prefs({"example.com": entry(chat_id=CUSTOM)})
        self.note()
        self.telegram.replies = [(500, {"ok": False, "description": "busy"})]
        self.run_engine()
        self.assertEqual(len(self.routed_files()), 1)
        commit = {"version": 1, "incidents": {}, "remove": [], "state": {},
                  "cursor": {"files": {}}, "outbox": [{
                      "channel": routing.ROUTES_CHANNEL, "name": "000000000000001-0000-y.json",
                      "data": {"id": "y", "label": "l", "text": "t", "created": 1,
                               "next_attempt": 1, "attempts": 0,
                               "route": {"kind": "chat", "chat_id": CUSTOM}}}]}
        self.assertTrue(old.valid_commit(commit))   # recovery after a downgrade still applies
        with contextlib.redirect_stdout(io.StringIO()), \
                patch.object(old, "GAP_THRESHOLD", 10 ** 9):
            old.AlertEngine(self.state, self.settings, now=self.now + 3600).run()
        self.assertEqual(self.telegram.chats, [])   # the routed entry was never sent
        self.assertFalse(any("example.com" in text for text in self.telegram.sent))
        self.assertEqual(len(self.routed_files()), 1)


class Packaging(unittest.TestCase):
    def test_every_module_the_engine_imports_is_shipped(self):
        script = ("import sys, json; sys.path.insert(0, 'master'); import alert_engine; "
                  "print(json.dumps(sorted(m.__file__ for m in list(sys.modules.values()) "
                  "if getattr(m, '__file__', None))))")
        loaded = json.loads(subprocess.run([sys.executable, "-c", script], cwd=ROOT, check=True,
                                           capture_output=True, text=True, timeout=60).stdout)
        master = ROOT / "master"
        needed = {f"master/{Path(f).name}" for f in loaded if Path(f).parent == master}
        manifest = set((ROOT / "packaging" / "manifests" / "master.files").read_text().split())
        self.assertIn("master/alert_domain_routing.py", needed)
        self.assertIn("master/alert_status_view.py", manifest)
        self.assertEqual(needed - manifest, set())


if __name__ == "__main__":
    unittest.main()
