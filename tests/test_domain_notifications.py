"""Per-domain notification preferences store, Phase A
(master/domain_notifications.py). Every path is temporary; nothing sends.

    python3 -m unittest tests.test_domain_notifications -v
"""

import copy
import fcntl
import json
import ast
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "master"))

import domain_notifications as notes  # noqa: E402
import domain_setup_save as saver  # noqa: E402

NOW = 1795000000
ACTOR = {"user": "alice", "uid": None, "via": "panel"}
RID = "notify-000000000001"
CHAT = "-1009876547890"
CONFIG = {"schema": "infraguard.domain-config", "schema_version": 1, "revision": 3,
          "timezone": "UTC", "domains": [{"domain": "other.com"}, {"domain": "example.com"}]}


def settings(mode="telegram", action="global", chat_id=None, connection="default"):
    destination = {"action": action}
    if chat_id is not None:
        destination["chat_id"] = chat_id
    return {"mode": mode, "connection": connection, "destination": destination}


class StoreCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.etc, self.state = self.root / "etc", self.root / "state"
        self.etc.mkdir()
        self.state.mkdir()
        self.config = self.etc / "domains.json"
        self.config.write_text(json.dumps(CONFIG))
        self.dir = self.state / notes.STORE_DIR
        self.store = self.dir / notes.STORE_FILE
        self.journal = self.dir / notes.JOURNAL_FILE
        self.logged = []
        quiet = patch.object(saver, "log_error", self.logged.append)
        quiet.start()
        self.addCleanup(quiet.stop)

    def set(self, body=None, domain="example.com", request_id=RID, expected=0, actor=ACTOR):
        return notes.set_preferences(settings() if body is None else body, domain=domain,
                                     config_path=self.config, state_dir=self.state, actor=actor,
                                     request_id=request_id, expected_revision=expected, now=NOW)

    def view(self, domain="example.com"):
        return notes.view(domain, config_path=self.config, state_dir=self.state)

    def events(self):
        if not self.journal.exists():
            return []
        return [json.loads(line) for line in self.journal.read_text().splitlines()]

    def saved(self):
        return json.loads(self.store.read_text())

    def write_store(self, domains):
        self.dir.mkdir(exist_ok=True)
        self.store.write_text(json.dumps({"schema": notes.SCHEMA, "schema_version": 1,
                                          "domains": domains}))
        return self.store.read_bytes()

    def assert_status(self, result, status, code=None):
        self.assertEqual((result["status"], result["code"]), (status, code), result)

    def assert_no_chat_leak(self, *results):
        texts = [json.dumps(r) for r in results] + self.logged
        if self.journal.exists():
            texts.append(self.journal.read_text())
        for text in texts:
            self.assertNotIn(CHAT, text)
            self.assertNotIn(CHAT.lstrip("-"), text)


class Saving(StoreCase):
    def test_absent_store_reads_as_no_preferences(self):
        self.assertEqual(self.view(), ("ok", None))
        self.assertFalse(self.dir.exists())

    def test_global_reference_is_saved_with_modes_and_audit(self):
        result = self.set()
        self.assertEqual((result["status"], result["revision"], result["audit"]),
                         ("saved", 1, "recorded"))
        self.assertEqual(self.saved()["domains"], {"example.com": {
            "revision": 1, "mode": "telegram", "connection": "default",
            "destination": {"kind": "global"}}})
        self.assertEqual(stat.S_IMODE(self.dir.stat().st_mode), 0o750)
        self.assertEqual(stat.S_IMODE(self.store.stat().st_mode), 0o640)
        intent, committed = self.events()
        self.assertEqual((intent["event"], committed["event"]), ("intent", "committed"))
        self.assertEqual((committed["op"], committed["actor"], committed["from_revision"],
                          committed["to_revision"]), (notes.OP, ACTOR, 0, 1))
        self.assertEqual(committed["before"], {"mode": "inherit",
                                               "destination": {"kind": None, "masked": None}})
        self.assertEqual(committed["after"]["destination"], {"kind": "global", "masked": None})
        self.assertEqual(json.loads(self.config.read_text()), CONFIG)   # domains.json untouched

    def test_custom_chat_is_stored_only_in_the_store(self):
        result = self.set(settings(action="replace", chat_id=CHAT))
        self.assertEqual(result["status"], "saved")
        self.assertEqual(self.saved()["domains"]["example.com"]["destination"],
                         {"kind": "chat", "chat_id": CHAT})
        self.assertEqual(self.events()[-1]["after"]["destination"],
                         {"kind": "chat", "masked": "***7890"})
        self.assert_no_chat_leak(result)
        # view() is internal and returns the raw entry; the panel masks it.
        self.assertEqual(self.view()[1]["destination"]["chat_id"], CHAT)
        self.assertEqual(notes.mask("-1234567"), "***")

    def test_keep_retains_the_destination_across_none(self):
        self.set(settings(action="replace", chat_id=CHAT))
        result = self.set(settings(mode="none", action="keep"), request_id="notify-000000000002",
                          expected=1)
        self.assertEqual(result["revision"], 2)
        entry = self.saved()["domains"]["example.com"]
        self.assertEqual((entry["mode"], entry["destination"]["chat_id"]), ("none", CHAT))
        self.set(settings(action="keep"), request_id="notify-000000000003", expected=2)
        self.assertEqual(self.saved()["domains"]["example.com"]["mode"], "telegram")

    def test_mode_none_without_a_destination_is_saved(self):
        self.assertEqual(self.set(settings(mode="none", action="keep"))["status"], "saved")
        self.assertIsNone(self.saved()["domains"]["example.com"]["destination"])

    def test_telegram_keep_with_nothing_saved_is_refused(self):
        result = self.set(settings(action="keep"))
        self.assert_status(result, "invalid", "destination_required")
        self.assertEqual(self.events(), [])
        self.assertFalse(self.store.exists())

    def test_invalid_settings_are_refused_before_any_lock(self):
        bad = [
            "not an object",
            {"mode": "telegram", "connection": "default"},
            dict(settings(), token="x"),
            settings(mode="inherit"),
            settings(mode="email"),
            settings(connection="other"),
            settings(action="reset"),
            {"mode": "telegram", "connection": "default", "destination": "global"},
            settings(action="global", chat_id=CHAT),
            settings(action="replace"),
            settings(action="replace", chat_id=-1001234567890),
            settings(action="replace", chat_id="0"),
            settings(action="replace", chat_id="0123"),
            settings(action="replace", chat_id="+123"),
            settings(action="replace", chat_id="1" * 21),
            settings(action="replace", chat_id=CHAT + "\n"),
            settings(mode="none", action="global"),
            settings(mode="none", action="replace", chat_id=CHAT),
        ]
        for body in bad:
            with self.subTest(body=body):
                result = self.set(body)
                self.assert_status(result, "invalid", "invalid_settings")
                self.assertTrue(result["errors"]["notifications"])
                self.assert_no_chat_leak(result)
        self.assertFalse(self.dir.exists())
        self.assert_status(self.set(domain="www.example.com"), "invalid", "invalid_settings")
        self.assert_status(self.set(request_id="short"), "invalid", "invalid_settings")
        self.assertFalse(self.dir.exists())

    def test_semantic_no_op_writes_nothing(self):
        self.set(settings(action="replace", chat_id=CHAT))
        before, lines = self.store.read_bytes(), len(self.events())
        for body in (settings(action="keep"), settings(action="replace", chat_id=CHAT)):
            with self.subTest(body=body):
                result = self.set(body, request_id="notify-000000000009", expected=1)
                self.assert_status(result, "invalid", "no_changes")
                self.assertEqual(self.store.read_bytes(), before)
                self.assertEqual(len(self.events()), lines)

    def test_other_domains_are_kept_as_parsed(self):
        other = {"revision": 7, "mode": "none", "connection": "default",
                 "destination": {"kind": "chat", "chat_id": "-1009999999999"}}
        self.write_store({"other.com": other})
        self.assertEqual(self.set()["status"], "saved")
        domains = self.saved()["domains"]
        self.assertEqual(list(domains), ["other.com", "example.com"])
        self.assertEqual(domains["other.com"], other)

    def test_revisions_are_per_domain(self):
        self.write_store({"other.com": {"revision": 7, "mode": "none", "connection": "default",
                                        "destination": None}})
        result = self.set(expected=7)
        self.assert_status(result, "conflict", "stale_revision")
        self.assertEqual(result["current_revision"], 0)
        self.assertEqual(self.set()["revision"], 1)

    def test_revision_exhausted(self):
        self.write_store({"example.com": {"revision": saver.MAX_REVISION, "mode": "none",
                                          "connection": "default", "destination": None}})
        result = self.set(expected=saver.MAX_REVISION)
        self.assert_status(result, "unavailable", "revision_exhausted")


class Refusals(StoreCase):
    def test_domain_must_be_listed(self):
        self.assert_status(self.set(domain="absent.com"), "conflict", "domain_missing")
        self.assertEqual(self.view("absent.com"), ("domain_missing", None))
        self.assertFalse(self.store.exists())

    def test_unreadable_domains_json(self):
        for data in ("{not json", json.dumps(dict(CONFIG, domains=[{"domain": "example.com"}] * 2))):
            with self.subTest(data=data[:20]):
                self.config.write_text(data)
                self.assert_status(self.set(), "unavailable", "domains_unreadable")
                self.assertEqual(self.view(), ("domains_unreadable", None))
        self.assertFalse(self.store.exists())

    def test_corrupt_store_is_never_overwritten(self):
        entry = {"revision": 1, "mode": "telegram", "connection": "default",
                 "destination": {"kind": "chat", "chat_id": CHAT}}
        good = {"schema": notes.SCHEMA, "schema_version": 1, "domains": {"example.com": entry}}
        corrupt = [
            "{not json",
            '{"schema": "x", "schema": "y"}',
            json.dumps(dict(good, extra=1)),
            json.dumps(dict(good, schema_version=True)),
            json.dumps(dict(good, domains={"Example.COM": entry})),
            json.dumps(dict(good, domains={"example.com": dict(entry, revision=0)})),
            json.dumps(dict(good, domains={"example.com": dict(entry, destination=None)})),
            json.dumps(dict(good, domains={"example.com": dict(entry, destination={
                "kind": "chat", "chat_id": 12345678})})),
            json.dumps(dict(good, domains={"example.com": dict(entry, note="x")})),
            json.dumps(good).replace("1,", "NaN,", 1),
        ]
        self.dir.mkdir()
        for data in corrupt:
            with self.subTest(data=data[:40]):
                self.store.write_text(data)
                before = self.store.read_bytes()
                self.assertEqual(self.view(), ("config_unreadable", None))
                self.assert_status(self.set(expected=1), "unavailable", "config_unreadable")
                self.assertEqual(self.store.read_bytes(), before)
        self.assertEqual([e for e in self.events()], [])
        self.assert_no_chat_leak()

    def test_symbolic_links_are_refused(self):
        self.dir.mkdir()
        target = self.root / "elsewhere.json"
        target.write_text(json.dumps({"schema": notes.SCHEMA, "schema_version": 1, "domains": {}}))
        self.store.symlink_to(target)
        self.assertEqual(self.view(), ("config_unreadable", None))
        self.assert_status(self.set(), "unavailable", "config_unreadable")
        shutil.rmtree(self.dir)
        self.dir.symlink_to(self.root)
        self.assertEqual(self.view(), ("config_unreadable", None))
        self.assert_status(self.set(), "unavailable", "state_unavailable")


class Retries(StoreCase):
    def test_replay_answers_before_revision_and_existence(self):
        self.set(settings(action="replace", chat_id=CHAT))
        self.set(settings(mode="none", action="keep"), request_id="notify-000000000002", expected=1)
        self.config.write_text(json.dumps(dict(CONFIG, domains=[{"domain": "other.com"}])))
        result = self.set(settings(action="replace", chat_id=CHAT))
        self.assertEqual((result["status"], result["revision"]), ("duplicate", 1))

    def test_retry_binding(self):
        self.set(settings(action="replace", chat_id=CHAT))
        before = self.store.read_bytes()
        for label, kwargs in (
                ("other chat", {"body": settings(action="replace", chat_id="-1009876547891")}),
                ("other actor", {"actor": dict(ACTOR, user="bob")}),
                ("other revision", {"expected": 1}),
                ("other domain", {"domain": "other.com"})):
            with self.subTest(label):
                body = kwargs.pop("body", settings(action="replace", chat_id=CHAT))
                self.assert_status(self.set(body, **kwargs), "conflict", "request_reused")
                self.assertEqual(self.store.read_bytes(), before)

    def test_domain_setup_request_ids_are_never_reused(self):
        record = {"v": 1, "event": "committed", "request_id": RID, "actor": ACTOR,
                  "domain": "example.com", "digest": "0" * 64, "from_revision": 2,
                  "to_revision": 3, "config_sha256": "0" * 64}
        (self.state / saver.JOURNAL_FILE).write_text(json.dumps(record) + "\n")
        self.assert_status(self.set(), "conflict", "request_reused")
        self.assertFalse(self.store.exists())

    def test_unlanded_intent_is_aborted_and_the_same_request_retried(self):
        with patch.object(saver, "_replace_config", side_effect=OSError("disk")):
            self.assert_status(self.set(), "pending", "commit_unconfirmed")
        self.assertFalse(self.store.exists())
        result = self.set()
        self.assertEqual((result["status"], result["revision"]), ("saved", 1))
        self.assertEqual([e["event"] for e in self.events()],
                         ["intent", "aborted", "intent", "committed"])

    def test_landed_intent_is_committed_and_answered_as_duplicate(self):
        real = saver._replace_config

        def landed_then_fail(temp, path):
            real(temp, path)
            raise OSError("sync")

        with patch.object(saver, "_replace_config", landed_then_fail):
            self.assert_status(self.set(), "pending", "commit_unconfirmed")
        result = self.set()
        self.assertEqual((result["status"], result["revision"]), ("duplicate", 1))
        self.assertEqual([e["event"] for e in self.events()], ["intent", "committed"])
        self.assertTrue(self.events()[-1]["recovered"])

    def test_intent_not_written_changes_nothing(self):
        with patch.object(saver, "_append", side_effect=OSError("full")):
            self.assert_status(self.set(), "unavailable", "audit_unavailable")
        self.assertFalse(self.store.exists())
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()),
                         [notes.JOURNAL_FILE, notes.LOCK_FILE])


class Locks(StoreCase):
    def hold(self, path):
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_either_lock_held_is_busy(self):
        self.dir.mkdir()
        with patch.object(saver, "LOCK_WAIT", 0.05):
            for path in (self.state / saver.LOCK_FILE, self.dir / notes.LOCK_FILE):
                with self.subTest(path.name):
                    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
                    fcntl.flock(fd, fcntl.LOCK_EX)
                    try:
                        self.assert_status(self.set(), "busy", "busy")
                    finally:
                        os.close(fd)
        self.assertFalse(self.store.exists())

    def test_setup_lock_is_held_when_the_notifications_lock_is_taken(self):
        seen = []
        real = notes.take_lock

        def check(fd, wait):
            probe = os.open(self.state / saver.LOCK_FILE, os.O_RDWR)
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                seen.append("free")
            except BlockingIOError:
                seen.append("held")
            finally:
                os.close(probe)
            return real(fd, wait)

        with patch.object(notes, "take_lock", check):
            self.assertEqual(self.set()["status"], "saved")
        self.assertEqual(seen, ["held"])


class Resolver(unittest.TestCase):
    """The store directory the alert engine reads (runtime B1)."""

    def test_default_is_the_panel_store_under_the_master_state(self):
        resolved = notes.resolve_store_dir("/var/lib/infraguard-master", environ={})
        self.assertEqual(resolved, Path("/var/lib/infraguard-master/domain-setup/notifications"))
        self.assertEqual(resolved, notes.store_dir("/var/lib/infraguard-master/domain-setup"))

    def test_override_must_be_absolute_and_normalized(self):
        name = "INFRAGUARD_DOMAIN_NOTIFICATIONS_DIR"
        self.assertEqual(notes.resolve_store_dir("/x", environ={name: "/srv/notes"}),
                         Path("/srv/notes"))
        for bad in ("relative", "", "//srv", "/srv/../etc", "/srv/notes/"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                notes.resolve_store_dir("/x", environ={name: bad})


class Isolation(unittest.TestCase):
    def test_create_digest_and_records_unchanged(self):
        # The journal name is the only change to domain_setup_save.
        self.assertEqual(saver.JOURNAL_FILE, "domain-setup-audit.jsonl")
        with tempfile.TemporaryDirectory() as tmp:
            fd = saver._open_journal(Path(tmp))
            os.close(fd)
            self.assertTrue((Path(tmp) / saver.JOURNAL_FILE).exists())

    def test_module_never_reads_alerting_conf_or_the_network(self):
        tree = ast.parse((ROOT / "master" / "domain_notifications.py").read_text())
        tree.body = tree.body[1:]   # the docstring says what is never read
        source = ast.unparse(tree)
        for word in ("alerting.conf", "alert_config", "alert_telegram", "urllib", "socket",
                     "http.client", "TOKEN"):
            self.assertNotIn(word, source)

    def test_settings_are_not_mutated(self):
        body = settings(action="replace", chat_id=CHAT)
        copied = copy.deepcopy(body)
        notes.check_settings(body, saver._errors())
        self.assertEqual(body, copied)


if __name__ == "__main__":
    unittest.main()
