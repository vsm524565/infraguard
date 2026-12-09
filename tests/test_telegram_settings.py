"""Panel Telegram settings backend: the root helper, the test queue, the
operator actions and the gateway, end to end on temporary paths.

Synthetic bot credentials only; Telegram is a stand-in (alert_telegram.
send_message is patched), so nothing leaves the machine.
"""

import io
import json
import os
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "master"))

import alert_config  # noqa: E402
import alert_config_helper as helper  # noqa: E402
import alert_engine  # noqa: E402
import alert_telegram  # noqa: E402
import alert_test_queue as queue  # noqa: E402
import operator_alerting  # noqa: E402
import operator_api  # noqa: E402
import panel_gateway  # noqa: E402

TOKEN = "123456789:" + "S" * 35          # synthetic; never a real bot
TOKEN2 = "987654321:" + "R" * 35
CHAT = "-1001234567890"
CHAT2 = "-1009876543210"
NOW = 1_800_000_000.0
ORIGIN = "https://panel.test:8443"
UID = os.getuid()


class Fixture(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = self.root / "alerting.conf"
        self.state = self.root / "state"
        for sub in ("audit", "tests", "incidents/open"):
            (self.state / "alerts" / sub).mkdir(parents=True)
        self.config.write_text(alert_config.render(dict(alert_config.DEFAULTS)))
        os.chmod(self.config, 0o640)

    def apply(self, **request):
        return helper.apply(request, self.config)

    def values(self):
        return alert_config.read_values(self.config)

    def save_credentials(self, revision=0, token=TOKEN, chat=CHAT, **extra):
        return self.apply(op="set_credentials", revision=revision, bot_token=token, chat_id=chat, **extra)


class HelperTests(Fixture):

    def test_save_stores_credentials_without_enabling_or_echoing(self):
        reply = self.save_credentials()
        self.assertEqual((reply["ok"], reply["revision"], reply["enabled"], reply["configured"]),
                         (True, 1, False, True))
        self.assertEqual(reply["masked"], "***7890")
        self.assertNotIn(TOKEN, json.dumps(reply))
        values = self.values()
        self.assertEqual((values["ALERT_TELEGRAM_TOKEN"], values["ALERT_TELEGRAM_CHAT_ID"]), (TOKEN, CHAT))
        self.assertEqual(values["ALERT_CHANNELS"], "")
        settings = alert_config.load(self.config)       # the CLI and the engine still load it
        self.assertEqual((settings.channels, settings.credential_revision), ((), 1))
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o640)
        self.assertEqual([p.name for p in self.root.iterdir() if p.name.startswith(".alerting")], [])

    def test_stale_revision_is_refused_and_changes_nothing(self):
        self.save_credentials()
        before = self.config.read_text()
        reply = self.save_credentials(revision=0, token=TOKEN2)
        self.assertEqual((reply["ok"], reply["code"], reply["revision"]), (False, "stale_revision", 1))
        self.assertEqual(self.config.read_text(), before)

    def test_rotation_keeps_enabled_and_counts(self):
        self.save_credentials()
        self.assertTrue(self.apply(op="set_enabled", revision=1, enabled=True)["enabled"])
        reply = self.save_credentials(revision=1, token=TOKEN2, chat=CHAT2, master_name="Lab Master")
        self.assertEqual((reply["revision"], reply["enabled"]), (2, True))
        values = self.values()
        self.assertEqual((values["ALERT_TELEGRAM_TOKEN"], values["ALERT_MASTER_NAME"]), (TOKEN2, '"Lab Master"'.strip('"')))

    def test_enable_disable_rules(self):
        self.assertEqual(self.apply(op="set_enabled", revision=0, enabled=True)["code"], "not_configured")
        self.save_credentials()
        reply = self.apply(op="set_enabled", revision=1, enabled=True)
        self.assertEqual((reply["ok"], reply["enabled"], reply["revision"], reply["changed"]), (True, True, 1, True))
        self.assertFalse(self.apply(op="set_enabled", revision=1, enabled=True)["changed"])
        reply = self.apply(op="set_enabled", revision=1, enabled=False)
        self.assertEqual((reply["enabled"], reply["revision"]), (False, 1))
        self.assertEqual(self.values()["ALERT_CHANNELS"], "")
        self.assertEqual(self.apply(op="set_enabled", revision=0, enabled=False)["code"], "stale_revision")

    def test_clear_removes_secret_and_disables(self):
        self.save_credentials()
        self.apply(op="set_enabled", revision=1, enabled=True)
        reply = self.apply(op="clear_credentials", revision=1)
        self.assertEqual((reply["configured"], reply["enabled"], reply["revision"], reply["masked"]),
                         (False, False, 2, None))
        self.assertNotIn(TOKEN, self.config.read_text())

    def test_invalid_values_are_refused_without_echo(self):
        for token, chat, name in (("nope", CHAT, None), (TOKEN, "abc", None), (TOKEN, CHAT, 'bad"name')):
            extra = {} if name is None else {"master_name": name}
            reply = self.save_credentials(token=token, chat=chat, **extra)
            self.assertEqual((reply["ok"], reply["code"]), (False, "invalid_request"))
        self.assertEqual(self.values()["ALERT_CREDENTIAL_REVISION"], "0")

    def test_older_config_without_the_revision_key_still_works(self):
        self.config.write_text("ALERT_CHANNELS=\nALERT_TELEGRAM_TOKEN=\nALERT_TELEGRAM_CHAT_ID=\n")
        self.assertEqual(self.apply(op="status")["revision"], 0)
        self.assertEqual(self.save_credentials()["revision"], 1)

    def test_unreadable_config_fails_closed(self):
        self.config.write_text("ALERT_CREDENTIAL_REVISION=abc\n")
        self.assertEqual(self.apply(op="status")["code"], "config_unreadable")
        self.assertEqual(self.save_credentials()["code"], "config_unreadable")

    def test_lock_contention_is_busy(self):
        fd = helper._lock(self.config)
        try:
            with patch.object(helper, "LOCK_WAIT", 0.2):
                self.assertEqual(self.apply(op="status")["code"], "busy")
        finally:
            os.close(fd)

    def test_request_shapes_are_exact(self):
        good = json.dumps({"op": "set_enabled", "revision": 1, "enabled": True}).encode()
        self.assertIsNotNone(helper.parse(good))
        for bad in (b"[]", b"{}", b'{"op":"set_enabled","revision":1}',
                    b'{"op":"set_enabled","revision":true,"enabled":true}',
                    b'{"op":"set_enabled","revision":1,"enabled":true,"x":1}',
                    b'{"op":"status","revision":1}', b'{"op":"clear_credentials","revision":-1}',
                    b'{"op":"set_enabled","revision":1,"revision":2,"enabled":true}',
                    b'{"op":"set_credentials","revision":0,"bot_token":1,"chat_id":"1"}'):
            self.assertIsNone(helper.parse(bad), bad)

    def test_only_the_allowed_user_is_served(self):
        for allowed, expected in ((UID, "ok"), (UID + 1, "forbidden")):
            ours, theirs = socket.socketpair()
            with ours, theirs:
                theirs.sendall(b'{"op":"status"}\n')
                theirs.shutdown(socket.SHUT_WR)
                op, code = helper.serve(ours, allowed, self.config)
                reply = json.loads(theirs.recv(4096))
            self.assertEqual((code, reply["ok"]), (expected, expected == "ok"), reply)
        ours, theirs = socket.socketpair()
        with ours, theirs:
            theirs.sendall(b"x" * 5000)
            theirs.shutdown(socket.SHUT_WR)
            self.assertEqual(helper.serve(ours, UID, self.config), ("?", "invalid_request"))


class FakeTelegram:
    def __init__(self, failure=None):
        self.sent, self.failure = [], failure

    def __call__(self, token, chat_id, text, timeout=10):
        if self.failure:
            raise self.failure
        self.sent.append((token, chat_id, text))


class QueueTests(Fixture):

    def settings(self, revision=1, enabled=False, token=TOKEN, chat=CHAT):
        values = dict(alert_config.DEFAULTS, ALERT_TELEGRAM_TOKEN=token, ALERT_TELEGRAM_CHAT_ID=chat,
                      ALERT_CHANNELS="telegram" if enabled else "", ALERT_MASTER_NAME="Lab",
                      ALERT_CREDENTIAL_REVISION=str(revision))
        return alert_config.AlertSettings(values)

    def deliver(self, settings, telegram, now=NOW):
        delivery = alert_engine.AlertDelivery(self.state / "alerts", settings, {}, now)
        with patch.object(alert_telegram, "send_message", telegram):
            queue.deliver(delivery)

    def enqueue(self, revision=1, now=NOW):
        return queue.enqueue(self.state, revision, UID, now)

    def record(self):
        return queue.summary(self.state)

    def test_enqueue_bounds(self):
        status, fields = self.enqueue()
        self.assertEqual(status, "queued")
        self.assertEqual(self.enqueue(now=NOW + 1)[0], "busy")
        self.deliver(self.settings(), FakeTelegram(), NOW + 5)
        self.assertEqual(self.record()["state"], "sent")
        status, fields = self.enqueue(now=NOW + 30)
        self.assertEqual((status, fields["retry_after"]), ("too_soon", 31))
        self.assertEqual(self.enqueue(now=NOW + 61)[0], "queued")

    def test_unusable_directory(self):
        self.assertEqual(queue.enqueue(self.root / "absent", 1, UID, NOW)[0], "unavailable")

    def test_test_is_sent_once_while_the_channel_is_disabled(self):
        self.enqueue()
        telegram = FakeTelegram()
        self.deliver(self.settings(enabled=False), telegram, NOW + 1)
        self.deliver(self.settings(enabled=False), telegram, NOW + 2)
        self.assertEqual(len(telegram.sent), 1)
        token, chat, text = telegram.sent[0]
        self.assertEqual((token, chat), (TOKEN, CHAT))
        self.assertRegex(text, r"^Lab InfraGuard test message \([0-9a-f]{8}\)\.$")
        record = self.record()
        self.assertEqual((record["state"], record["code"]), ("sent", None))
        self.assertNotIn(TOKEN, json.dumps(record))

    def test_rotation_matrix(self):
        self.enqueue(revision=1)
        telegram = FakeTelegram()
        self.deliver(self.settings(revision=2, token=TOKEN2, chat=CHAT2), telegram, NOW + 1)
        self.assertEqual((telegram.sent, self.record()["state"]), ([], "superseded"))
        self.enqueue(revision=3, now=NOW + 100)
        self.deliver(self.settings(revision=2), telegram, NOW + 101)   # engine still has older settings
        self.assertEqual((telegram.sent, self.record()["state"]), ([], "queued"))
        self.deliver(self.settings(revision=3, token=TOKEN2, chat=CHAT2), telegram, NOW + 102)
        self.assertEqual([(t, c) for t, c, _ in telegram.sent], [(TOKEN2, CHAT2)])
        self.assertEqual(self.record()["state"], "sent")

    def test_expiry_and_missing_credentials(self):
        self.enqueue()
        telegram = FakeTelegram()
        self.deliver(self.settings(), telegram, NOW + queue.EXPIRY + 1)
        self.assertEqual((telegram.sent, self.record()["state"]), ([], "expired"))
        self.enqueue(now=NOW + 1000)
        self.deliver(self.settings(token="", chat=""), telegram, NOW + 1001)
        self.assertEqual((self.record()["state"], self.record()["code"]), ("failed", "not_configured"))

    def test_credential_errors_fail_at_once_and_are_redacted(self):
        self.enqueue()
        error = alert_telegram.TelegramError(f"refused {TOKEN} {CHAT}", status=401, retryable=False)
        self.deliver(self.settings(), FakeTelegram(error), NOW + 1)
        record = self.record()
        self.assertEqual((record["state"], record["code"]), ("failed", "unauthorized"))
        text = "".join(p.read_text() for p in (self.state / "alerts" / "tests").glob("*.json"))
        self.assertNotIn(TOKEN, text)
        self.assertNotIn(CHAT, text)

    def test_network_errors_retry_three_times_then_fail(self):
        self.enqueue()
        error = alert_telegram.TelegramError("down", status=0, retryable=True)
        self.deliver(self.settings(), FakeTelegram(error), NOW + 1)
        self.assertEqual((self.record()["state"], self.record()["code"]), ("queued", "unreachable"))
        self.deliver(self.settings(), FakeTelegram(error), NOW + 2)         # backing off
        self.deliver(self.settings(), FakeTelegram(error), NOW + 40)
        self.assertEqual(self.record()["state"], "queued")
        self.deliver(self.settings(), FakeTelegram(error), NOW + 120)
        self.assertEqual((self.record()["state"], self.record()["code"]), ("failed", "unreachable"))
        telegram = FakeTelegram()
        self.deliver(self.settings(), telegram, NOW + 4000)
        self.assertEqual(telegram.sent, [])                                  # never retried hourly

    def test_old_records_are_pruned(self):
        directory = self.state / "alerts" / "tests"
        for position in range(25):
            created = NOW + position
            record = {"schema": 1, "id": f"{position:032x}", "state": "sent", "created": created,
                      "revision": 1, "requested_by_uid": UID, "attempts": 1, "next_attempt": created,
                      "code": None, "finished": created}
            (directory / f"{int(created * 1000):015d}-{position:032x}.json").write_text(json.dumps(record))
        self.deliver(self.settings(), FakeTelegram(), NOW + 100)
        self.assertEqual(len(list(directory.glob("*.json"))), 20)
        self.deliver(self.settings(), FakeTelegram(), NOW + 8 * 86400)
        self.assertEqual(list(directory.glob("*.json")), [])

    def test_saving_credentials_sends_nothing(self):
        self.assertTrue(self.save_credentials()["ok"])
        telegram = FakeTelegram()
        settings = alert_config.load(self.config)
        delivery = alert_engine.AlertDelivery(self.state / "alerts", settings, {}, NOW)
        with patch.object(alert_telegram, "send_message", telegram):
            delivery.send_all()
        self.assertEqual(telegram.sent, [])

    def test_new_credentials_release_queued_alerts_at_once(self):
        outbox = self.state / "alerts" / "outbox" / "telegram"
        outbox.mkdir(parents=True)
        item = {"id": "x", "label": "x", "text": "[CRITICAL] a", "created": NOW, "attempts": 3,
                "next_attempt": NOW + 3600}
        (outbox / f"{int(NOW * 1000):015d}-0000-x.json").write_text(json.dumps(item))
        state = {"credential_revision": 1,
                 "channels": {"telegram": {"config_error": "unauthorized", "failing_since": NOW - 100}}}
        settings = self.settings(revision=2, enabled=True, token=TOKEN2)
        telegram = FakeTelegram()
        delivery = alert_engine.AlertDelivery(self.state / "alerts", settings, state, NOW)
        with patch.object(alert_telegram, "send_message", telegram):
            delivery.send_all()
        self.assertEqual([t for t, _, _ in telegram.sent], [TOKEN2])
        self.assertEqual(list(outbox.glob("*.json")), [])
        self.assertEqual(state["credential_revision"], 2)
        self.assertNotIn("config_error", state["channels"]["telegram"])


class CliSetupTests(Fixture):
    """`infraguard-alerts setup` against the same file, revision and lock as the panel."""

    settings, deliver, enqueue, record = (QueueTests.settings, QueueTests.deliver,
                                          QueueTests.enqueue, QueueTests.record)

    def run_setup(self, answers, during_confirmation=None, token=TOKEN2, chat=CHAT2):
        """command_setup with its prompts and Telegram stubbed. `during_confirmation` runs while
        it waits for the final "did the test arrive?" answer."""
        import infraguard_alerts as cli
        import types

        class Tty:
            def isatty(self):
                return True

        shim_os = types.SimpleNamespace(geteuid=lambda: 0)
        shim_sys = types.SimpleNamespace(stdin=Tty(), stdout=Tty(), stderr=sys.stderr, path=sys.path)
        replies = iter(answers)

        def yes(prompt):
            if prompt.startswith("Did the test message arrive") and during_confirmation:
                during_confirmation()
            return next(replies)

        patches = [
            patch.object(alert_config, "CONFIG_FILE", self.config),
            patch.object(cli, "os", shim_os), patch.object(cli, "sys", shim_sys),
            patch.object(cli, "yes", yes), patch.object(cli, "ask", lambda prompt, default="": default),
            patch.object(cli, "read_token", lambda: token),
            patch.object(cli, "choose_chat", lambda t, u: (chat, "Ops")),
            patch.object(alert_telegram, "get_me", lambda t: {"username": "lab_bot"}),
            patch.object(alert_telegram, "send_message", lambda *a, **k: None),
        ]
        for item in patches:
            item.start()
        try:
            with patch("builtins.print"):
                return cli.command_setup()
        finally:
            for item in reversed(patches):
                item.stop()

    def test_setup_adds_one_to_the_revision_and_keeps_the_file_loadable(self):
        self.assertEqual(self.run_setup([True]), 0)
        values = self.values()
        self.assertEqual((values["ALERT_CREDENTIAL_REVISION"], values["ALERT_TELEGRAM_TOKEN"],
                          values["ALERT_CHANNELS"]), ("1", TOKEN2, "telegram"))
        self.assertEqual(alert_config.load(self.config).credential_revision, 1)
        self.assertEqual(self.run_setup([True, True], token=TOKEN, chat=CHAT), 0)       # replace
        self.assertEqual((self.values()["ALERT_CREDENTIAL_REVISION"], self.values()["ALERT_TELEGRAM_CHAT_ID"]),
                         ("2", CHAT))
        self.assertEqual(self.apply(op="status")["revision"], 2)                         # the panel agrees

    def test_a_test_queued_before_setup_is_never_sent_to_the_new_chat(self):
        self.assertTrue(self.save_credentials()["ok"])                                    # revision 1, CHAT
        self.enqueue(revision=1)
        self.assertEqual(self.run_setup([True, True], token=TOKEN2, chat=CHAT2), 0)      # revision 2, CHAT2
        telegram = FakeTelegram()
        self.deliver(alert_config.load(self.config), telegram, NOW + 1)
        self.assertEqual((telegram.sent, self.record()["state"]), ([], "superseded"))

    def test_setup_refuses_when_the_settings_changed_while_it_waited(self):
        self.assertTrue(self.save_credentials()["ok"])
        before = self.config.read_text()

        def panel_changes_it():
            self.assertTrue(self.save_credentials(revision=1, token=TOKEN2, chat=CHAT2)["ok"])

        self.assertEqual(self.run_setup([True, True], during_confirmation=panel_changes_it,
                                        token="555555555:" + "Z" * 35, chat="-1005550005550"), 1)
        values = self.values()
        self.assertEqual((values["ALERT_CREDENTIAL_REVISION"], values["ALERT_TELEGRAM_TOKEN"]), ("2", TOKEN2))
        self.assertNotIn("Z" * 35, self.config.read_text())
        self.assertNotEqual(self.config.read_text(), before)                              # the panel's change stays

    def test_setup_refuses_a_hand_edit_made_while_it_waited(self):
        def hand_edit():
            self.config.write_text(self.config.read_text().replace("ALERT_TELEGRAM_CHAT_ID=",
                                                                   "ALERT_TELEGRAM_CHAT_ID=-1007770007770"))

        self.assertEqual(self.run_setup([True], during_confirmation=hand_edit), 1)
        self.assertIn("-1007770007770", self.config.read_text())
        self.assertEqual(self.values()["ALERT_CREDENTIAL_REVISION"], "0")

    def test_setup_takes_the_same_lock_as_the_helper(self):
        fd = helper._lock(self.config)
        try:
            with patch.object(alert_config, "LOCK_WAIT", 0.2):
                self.assertEqual(self.run_setup([True]), 1)
            self.assertEqual(self.values()["ALERT_TELEGRAM_TOKEN"], "")
        finally:
            os.close(fd)
        self.assertEqual(self.run_setup([True]), 0)                                     # free again

    def test_a_hand_edit_without_a_new_revision_still_supersedes_a_waiting_test(self):
        self.assertTrue(self.save_credentials()["ok"])
        telegram = FakeTelegram()
        state = {}
        delivery = alert_engine.AlertDelivery(self.state / "alerts", alert_config.load(self.config), state, NOW)
        with patch.object(alert_telegram, "send_message", telegram):
            delivery.send_all()                                                           # records the digest
        self.assertIn("credential_digest", state)
        self.enqueue(revision=1, now=NOW + 5)
        edited = self.config.read_text().replace(CHAT, CHAT2)                             # same revision
        self.config.write_text(edited)
        self.assertEqual(self.values()["ALERT_CREDENTIAL_REVISION"], "1")
        delivery = alert_engine.AlertDelivery(self.state / "alerts", alert_config.load(self.config), state, NOW + 10)
        with patch.object(alert_telegram, "send_message", telegram):
            delivery.send_all()
        self.assertEqual((telegram.sent, self.record()["state"]), ([], "superseded"))

    def test_the_digest_guard_does_not_disturb_normal_runs(self):
        self.assertTrue(self.save_credentials()["ok"])
        self.enqueue(revision=1, now=NOW)
        telegram = FakeTelegram()
        state = {}
        for step in range(3):
            delivery = alert_engine.AlertDelivery(self.state / "alerts", alert_config.load(self.config), state, NOW + step)
            with patch.object(alert_telegram, "send_message", telegram):
                delivery.send_all()
        self.assertEqual((len(telegram.sent), self.record()["state"]), (1, "sent"))


class HelperServer:
    """The real helper on a temporary Unix socket, as systemd would run it."""

    def __init__(self, directory, config):
        self.path = str(Path(directory) / "helper.sock")
        self.config = config
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.path)
        self.listener.listen(4)
        self.running = True
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    def loop(self):
        while self.running:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            with connection:
                helper.serve(connection, UID, self.config)

    def close(self):
        self.running = False
        self.listener.close()


class OperatorTests(Fixture):

    def setUp(self):
        super().setUp()
        self.server = HelperServer(self.root, self.config)
        self.addCleanup(self.server.close)
        patcher = patch.object(operator_alerting, "HELPER_SOCKET", self.server.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def act(self, kind, now=NOW, **data):
        return operator_alerting.act(self.state, kind, data, UID, now)

    def audit(self):
        path = self.state / "alerts" / "audit" / "operator-actions.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_credentials_flow_audit_and_redaction(self):
        status, body = self.act("credentials", revision=0, bot_token=TOKEN, chat_id=CHAT)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["credentials"], {"state": "configured", "revision": 1, "enabled": False,
                                               "masked": "***7890"})
        self.assertEqual(body["audit"], "recorded")
        everything = json.dumps(body) + (self.state / "alerts" / "audit" / "operator-actions.jsonl").read_text()
        self.assertNotIn(TOKEN, everything)
        event = self.audit()[0]
        self.assertEqual((event["action"], event["actor_uid"], event["revision"]), ("telegram_credentials", UID, 1))
        status, body = self.act("credentials", revision=0, bot_token=TOKEN2, chat_id=CHAT)
        self.assertEqual((status, body["error"]["code"], body["revision"]), (409, "stale_revision", 1))

    def test_get_shows_state_without_secrets(self):
        status, body = operator_alerting.get(self.state)
        self.assertEqual(body["telegram"]["credentials"]["state"], "unset")
        self.act("credentials", revision=0, bot_token=TOKEN, chat_id=CHAT)
        status, body = operator_alerting.get(self.state)
        self.assertEqual(body["telegram"]["credentials"]["masked"], "***7890")
        self.assertIsNone(body["telegram"]["test"])
        self.assertNotIn(TOKEN, json.dumps(body))

    def test_enable_requires_acknowledging_the_backlog(self):
        self.act("credentials", revision=0, bot_token=TOKEN, chat_id=CHAT)
        incident = {"state": "open", "notified": False}
        (self.state / "alerts" / "incidents" / "open" / ("a" * 32 + ".json")).write_text(json.dumps(incident))
        (self.state / "alerts" / "incidents" / "open" / ("b" * 32 + ".json")).write_text(
            json.dumps({"state": "open", "notified": True}))
        status, body = self.act("enabled", revision=1, enabled=True)
        self.assertEqual((status, body["error"]["code"], body["backlog"]), (409, "backlog_unacknowledged", 1))
        self.assertEqual(self.values()["ALERT_CHANNELS"], "")
        status, body = self.act("enabled", revision=1, enabled=True, acknowledge_backlog=True)
        self.assertEqual((status, body["credentials"]["enabled"], body["changed"]), (200, True, True))
        status, body = self.act("enabled", revision=1, enabled=False)
        self.assertEqual((status, body["credentials"]["enabled"]), (200, False))
        self.assertEqual([e["action"] for e in self.audit()],
                         ["telegram_credentials", "telegram_enabled", "telegram_disabled"])

    def test_test_request_rules(self):
        status, body = self.act("test", revision=0)
        self.assertEqual((status, body["error"]["code"]), (409, "not_configured"))
        self.act("credentials", revision=0, bot_token=TOKEN, chat_id=CHAT)
        status, body = self.act("test", revision=0)
        self.assertEqual((status, body["error"]["code"], body["revision"]), (409, "stale_revision", 1))
        status, body = self.act("test", revision=1)
        self.assertEqual((status, body["test"]["state"], body["test"]["revision"]), (202, "queued", 1))
        self.assertEqual(self.audit()[-1]["test_id"], body["test"]["id"])
        status, body = self.act("test", revision=1)
        self.assertEqual((status, body["error"]["code"]), (409, "test_pending"))

    def test_test_cooldown(self):
        self.act("credentials", revision=0, bot_token=TOKEN, chat_id=CHAT)
        self.act("test", revision=1)
        path = next((self.state / "alerts" / "tests").glob("*.json"))
        record = json.loads(path.read_text())
        record.update(state="sent", finished=NOW)
        path.write_text(json.dumps(record))
        status, body = self.act("test", revision=1, now=NOW + 10)
        self.assertEqual((status, body["error"]["code"], body["retry_after"]), (429, "test_too_soon", 51))

    def test_helper_unavailable(self):
        with patch.object(operator_alerting, "HELPER_SOCKET", str(self.root / "absent.sock")):
            self.check_helper_unavailable()

    def check_helper_unavailable(self):
        status, body = self.act("credentials", revision=0, bot_token=TOKEN, chat_id=CHAT)
        self.assertEqual((status, body["error"]["code"]), (503, "helper_unavailable"))
        self.assertNotIn(TOKEN, json.dumps(body))
        status, body = operator_alerting.get(self.state)
        self.assertEqual(body["telegram"]["credentials"]["state"], "unavailable")

    def test_request_bodies_are_strict(self):
        parse = operator_alerting.parse_body
        media = "application/json"
        good = json.dumps({"revision": 0, "bot_token": TOKEN, "chat_id": CHAT}).encode()
        self.assertIsNone(parse(media, good, "credentials")[1])
        self.assertEqual(parse("text/plain", good, "credentials")[1][0], 415)
        for bad in ({"revision": 0, "bot_token": TOKEN},
                    {"revision": 0, "bot_token": TOKEN, "chat_id": CHAT, "extra": 1},
                    {"revision": "0", "bot_token": TOKEN, "chat_id": CHAT},
                    {"revision": True, "bot_token": TOKEN, "chat_id": CHAT},
                    {"revision": 0, "bot_token": "short", "chat_id": CHAT},
                    {"revision": 0, "bot_token": TOKEN, "chat_id": "x"},
                    {"revision": 0, "bot_token": TOKEN, "chat_id": CHAT, "master_name": 'a"b'}):
            status, body = parse(media, json.dumps(bad).encode(), "credentials")[1]
            self.assertEqual(status, 400, bad)
            self.assertNotIn(TOKEN, json.dumps(body))
        status, body = parse(media, b'{"revision":0,"revision":1}', "test")[1]
        self.assertEqual(status, 400)
        self.assertEqual(parse(media, b'{"revision":0,"enabled":"yes"}', "enabled")[1][0], 400)
        self.assertIsNone(parse(media, b'{"revision":0,"enabled":true,"acknowledge_backlog":true}', "enabled")[1])


class GatewayChainTests(Fixture):
    """Panel gateway -> real operator API -> real helper, with a sentinel
    token that must appear nowhere but the saved alerting.conf."""

    def setUp(self):
        super().setUp()
        self.helper = HelperServer(self.root, self.config)
        self.addCleanup(self.helper.close)
        patcher = patch.object(operator_alerting, "HELPER_SOCKET", self.helper.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.socket_path = str(self.root / "op.sock")
        self.server = operator_api.OperatorServer(self.socket_path, str(self.state))
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close()))
        self.gateway = panel_gateway.PanelGateway(self.socket_path, timeout=10, origins=[ORIGIN])

    def post(self, kind, body, origin=ORIGIN, content_type="application/json", extra=()):
        raw = json.dumps(body).encode() if not isinstance(body, bytes) else body
        headers = [("Origin", origin), ("Content-Type", content_type),
                   ("Content-Length", str(len(raw))), ("Sec-Fetch-Site", "same-origin"), *extra]
        status, response_headers, data = self.gateway.handle(
            "POST", f"/api/v1/operator/alerting/telegram/{kind}", headers, io.BytesIO(raw).read)
        return status, json.loads(data), dict(response_headers)

    def get(self):
        status, headers, data = self.gateway.handle("GET", "/api/v1/operator/alerting/telegram", [])
        return status, json.loads(data)

    def test_full_flow_and_redaction(self):
        status, body, headers = self.post("credentials", {"revision": 0, "bot_token": TOKEN, "chat_id": CHAT})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["credentials"]["revision"], 1)
        self.assertEqual(headers["Cache-Control"], "no-store")
        status, body = self.get()
        self.assertEqual((status, body["telegram"]["credentials"]["masked"]), (200, "***7890"))
        status, body, _ = self.post("test", {"revision": 1})
        self.assertEqual((status, body["test"]["state"]), (202, "queued"))
        status, body, _ = self.post("enabled", {"revision": 1, "enabled": True})
        self.assertEqual((status, body["credentials"]["enabled"]), (200, True))
        self.assertEqual(self.post("clear", {"revision": 1})[0], 200)
        everything = "".join(p.read_text() for p in self.state.rglob("*") if p.is_file())
        self.assertNotIn(TOKEN, everything)              # not in audit, tests or any state file
        self.assertNotIn(TOKEN, self.config.read_text())  # cleared

    def test_token_reaches_only_the_config(self):
        self.post("credentials", {"revision": 0, "bot_token": TOKEN, "chat_id": CHAT})
        self.assertIn(TOKEN, self.config.read_text())
        written = [p for p in self.state.rglob("*") if p.is_file() and TOKEN in p.read_text()]
        self.assertEqual(written, [])

    def test_origin_media_and_size_are_enforced_before_forwarding(self):
        body = {"revision": 0, "bot_token": TOKEN, "chat_id": CHAT}
        self.assertEqual(self.post("credentials", body, origin="https://evil.test")[0], 403)
        self.assertEqual(self.post("credentials", body, content_type="text/plain")[0], 415)
        self.assertEqual(self.post("credentials", b"x" * 5000)[0], 413)
        self.assertEqual(self.post("credentials", body, extra=[("Cookie", "a=b")])[0], 200)
        self.assertEqual(self.values()["ALERT_CREDENTIAL_REVISION"], "1")

    def test_only_these_routes_exist(self):
        status, _, _ = self.gateway.handle("GET", "/api/v1/operator/alerting/telegram/credentials", [])
        self.assertEqual(status, 405)                      # POST-only, as the setup preview
        status, _, _ = self.gateway.handle("PUT", "/api/v1/operator/alerting/telegram", [])
        self.assertEqual(status, 405)
        status, _, _ = self.gateway.handle("GET", "/api/v1/operator/alerting/telegram?x=1", [])
        self.assertEqual(status, 400)
        status, body, _ = self.post("rotate", {"revision": 0})
        self.assertIn(status, (404, 405))

    def test_errors_carry_codes_not_text(self):
        status, body, _ = self.post("credentials", {"revision": 5, "bot_token": TOKEN, "chat_id": CHAT})
        self.assertEqual((status, body["error"]["code"], body["revision"]), (409, "stale_revision", 0))
        self.assertEqual(set(body["error"]), {"code", "message"})
        self.assertNotIn(TOKEN, json.dumps(body))

    def test_rebuilt_answers_drop_unexpected_fields(self):
        raw = {"api_version": "1", "telegram": {"credentials": {"state": "configured", "revision": 1,
               "enabled": False, "masked": "***7890", "token": TOKEN}, "test": None}}
        self.assertIsNone(panel_gateway._telegram_answer(200, raw, "get"))
        raw["telegram"]["credentials"].pop("token")
        raw["telegram"]["credentials"]["masked"] = TOKEN
        self.assertIsNone(panel_gateway._telegram_answer(200, raw, "get"))
        raw["telegram"]["credentials"]["masked"] = "***7890"
        self.assertEqual(panel_gateway._telegram_answer(200, raw, "get")["telegram"]["credentials"]["masked"], "***7890")

    def values(self):
        return alert_config.read_values(self.config)


if __name__ == "__main__":
    unittest.main()
