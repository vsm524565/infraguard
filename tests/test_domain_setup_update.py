"""Edit one saved domain (master/domain_setup_update.py).

Offline. Uses the real domain-monitor/domain-dispatch.sh with a fixed
clock; every path is a temporary directory. Crash seams are patched at
named domain_setup_save steps (_append, _replace_config, fsync_directory).

    python3 -m unittest tests.test_domain_setup_update -v
"""

import calendar
import copy
import fcntl
import hashlib
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "master"))

import domain_setup  # noqa: E402
import domain_setup_save as saver  # noqa: E402
import domain_setup_update as updater  # noqa: E402

NOW = calendar.timegm(time.strptime("2026-11-30T10:00Z", "%Y-%m-%dT%H:%MZ"))
ACTOR = {"user": "alice", "uid": 1001, "via": "operator-api"}
RID = "upd-000000000000001"
DEFAULT_CHECKS = {name: {"enabled": True, "schedule": schedule}
                  for name, schedule in domain_setup.DEFAULT_SCHEDULES.items()}
RICH = {"domain": "example.com", "include_www": True, "marker": "Example Shop <secret-ish>",
        "require_http_redirect": True, "require_www_redirect": True,
        "dkim_selectors": ["s1", "google"], "checks": copy.deepcopy(DEFAULT_CHECKS)}
SIBLING = {"domain": "other.com"}
BASE = {"schema": "infraguard.domain-config", "schema_version": 1, "revision": 3,
        "timezone": "UTC", "probe_label": "lab-1", "domains": [SIBLING, RICH]}


class Crash(BaseException):
    """Stops an update between two steps, as a killed process would."""


def draft(domain="example.com", timezone="UTC", include_www=True, **checks):
    full = copy.deepcopy(DEFAULT_CHECKS)
    for name, value in checks.items():
        full[name] = dict(full[name], **value)
    return {"domain": domain, "include_www": include_www, "timezone": timezone, "checks": full,
            "notifications": {"channel": "none"}}


class UpdateCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.etc, self.state = self.root / "etc", self.root / "state"
        self.etc.mkdir()
        self.state.mkdir()
        self.config = self.etc / "domains.json"
        self.journal = self.state / saver.JOURNAL_FILE
        quiet = patch.object(saver, "log_error")
        self.log = quiet.start()
        self.addCleanup(quiet.stop)

    def write(self, config=BASE):
        self.config.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
        return self.config.read_bytes()

    def update(self, body=None, domain="example.com", request_id=RID, expected=3, actor=ACTOR):
        return updater.update(draft() if body is None else body, domain=domain,
                              config_path=self.config, state_dir=self.state, actor=actor,
                              request_id=request_id, expected_revision=expected, now=NOW)

    def create(self, domain, request_id, expected=3):
        return saver.save({"domain": domain}, config_path=self.config, state_dir=self.state,
                          actor=ACTOR, request_id=request_id, expected_revision=expected, now=NOW)

    def events(self):
        if not self.journal.exists():
            return []
        return [json.loads(line) for line in self.journal.read_text().splitlines()]

    def loaded(self):
        return json.loads(self.config.read_text())

    def assert_refused(self, result, status, code, before):
        self.assertEqual((result["status"], result["code"]), (status, code), result)
        self.assertEqual(self.config.read_bytes(), before)


TLS_EDIT = {"tls": {"schedule": "5 */2 * * *"}}


class Preserve(UpdateCase):
    def test_edit_keeps_entry_index_order_and_unrelated_values(self):
        self.write()
        result = self.update(draft(**TLS_EDIT))
        self.assertEqual((result["status"], result["revision"], result["audit"]),
                         ("saved", 4, "recorded"), result)
        config = self.loaded()
        self.assertEqual(list(config), list(BASE))
        self.assertEqual(config["probe_label"], "lab-1")
        self.assertEqual(config["domains"][0], SIBLING)
        entry = config["domains"][1]
        self.assertEqual(list(entry), list(RICH))
        for key in ("marker", "require_http_redirect", "require_www_redirect", "dkim_selectors"):
            self.assertEqual(entry[key], RICH[key], key)
        self.assertEqual(entry["checks"]["tls"], {"enabled": True, "schedule": "5 */2 * * *"})
        self.assertEqual(entry["checks"]["dns"], DEFAULT_CHECKS["dns"])
        errors = saver._errors()
        saver._validate(self.config, errors)
        self.assertFalse(errors.any(), errors.by_step)
        events = self.events()
        self.assertEqual([e["event"] for e in events], ["intent", "committed"])
        self.assertEqual({e["op"] for e in events}, {"update"})
        self.assertEqual((events[1]["from_revision"], events[1]["to_revision"]), (3, 4))
        self.assertEqual(events[1]["config_sha256"],
                         hashlib.sha256(self.config.read_bytes()).hexdigest())

    def test_include_www_and_enabled_toggles_are_editable(self):
        self.write()
        result = self.update(draft(include_www=False, mail_dns={"enabled": False},
                                   registration={"enabled": False, "schedule": "0 6 * * 1"}))
        self.assertEqual(result["status"], "saved", result)
        entry = self.loaded()["domains"][1]
        self.assertFalse(entry["include_www"])
        self.assertEqual(entry["checks"]["mail_dns"], {"enabled": False, "schedule": "30 * * * *"})
        self.assertEqual(entry["checks"]["registration"],
                         {"enabled": False, "schedule": "0 6 * * 1"})

    def test_legacy_entry_gets_six_checks_and_no_preserved_keys_added(self):
        self.write(dict(BASE, domains=[{"domain": "example.com"}, SIBLING]))
        result = self.update(draft(**TLS_EDIT))
        self.assertEqual(result["status"], "saved", result)
        entry = self.loaded()["domains"][0]
        self.assertEqual(list(entry), ["domain", "include_www", "checks"])
        self.assertEqual(list(entry["checks"]), list(domain_setup.CHECKS))

    def test_dispatcher_refusal_of_a_sibling_writes_nothing(self):
        before = self.write(dict(BASE, domains=[dict(SIBLING, marker=""), RICH]))
        result = self.update(draft(**TLS_EDIT))
        self.assert_refused(result, "invalid", None, before)
        self.assertTrue(any("marker" in m for m in result["errors"]["review"]), result)
        self.assertEqual(self.events(), [])


class NoChange(UpdateCase):
    def test_snapshot_round_trip_is_no_changes_and_writes_nothing(self):
        before = self.write()
        code, snap = updater.snapshot(self.config, "example.com")
        self.assertEqual(code, "ok")
        result = self.update(snap["draft"])
        self.assert_refused(result, "invalid", "no_changes", before)
        self.assertEqual(result["current_revision"], 3)
        self.assertEqual(self.events(), [])

    def test_semantic_no_op_on_legacy_defaults(self):
        legacy = {"domain": "example.com",
                  "checks": {"tls": {"schedule": "0  *  * * *"}, "dns": {"enabled": True}}}
        before = self.write(dict(BASE, domains=[legacy]))
        result = self.update(draft())
        self.assert_refused(result, "invalid", "no_changes", before)
        self.assertEqual(self.events(), [])


class Completeness(UpdateCase):
    def test_partial_drafts_are_refused_before_the_lock(self):
        before = self.write()
        cases = {"include_www": ("domain", lambda d: d.pop("include_www")),
                 "timezone": ("schedules", lambda d: d.pop("timezone")),
                 "checks": ("schedules", lambda d: d.pop("checks")),
                 "a check": ("schedules", lambda d: d["checks"].pop("tls")),
                 "a schedule": ("schedules", lambda d: d["checks"]["http"].pop("schedule")),
                 "an enabled": ("schedules", lambda d: d["checks"]["dns"].pop("enabled"))}
        for label, (step, cut) in cases.items():
            body = draft()
            cut(body)
            with self.subTest(missing=label):
                result = self.update(body)
                self.assert_refused(result, "invalid", None, before)
                self.assertTrue(any("required when editing" in m
                                    for m in result["errors"][step]), result)
        self.assertEqual(sorted(p.name for p in self.state.iterdir()), [])

    def test_https_disable_and_telegram_refused(self):
        before = self.write()
        result = self.update(draft(https={"enabled": False}))
        self.assert_refused(result, "invalid", None, before)
        self.assertIn("checks.https.enabled: primary HTTPS cannot be disabled",
                      result["errors"]["schedules"])
        body = dict(draft(**TLS_EDIT), notifications={"channel": "telegram",
                                                     "destination": "-1001234567890"})
        result = self.update(body)
        self.assert_refused(result, "invalid", None, before)
        self.assertIn("Telegram cannot be saved", " ".join(result["errors"]["notifications"]))


class Identity(UpdateCase):
    def test_rename_and_bad_path_domain_are_immutable(self):
        before = self.write()
        for path, name in (("example.com", "other.com"), ("Example.com", "example.com"),
                           ("example.com/", "example.com"), (None, "example.com")):
            with self.subTest(path=path, name=name):
                result = self.update(draft(domain=name, **TLS_EDIT), domain=path)
                self.assert_refused(result, "invalid", "domain_immutable", before)
                self.assertTrue(result["errors"]["domain"])

    def test_www_form_is_refused_and_case_normalizes(self):
        before = self.write()
        result = self.update(draft(domain="www.example.com", **TLS_EDIT))
        self.assert_refused(result, "invalid", None, before)
        self.assertTrue(result["errors"]["domain"])
        result = self.update(draft(domain=" EXAMPLE.com. ", **TLS_EDIT))
        self.assertEqual((result["status"], result["domain"]), ("saved", "example.com"), result)

    def test_missing_domain_and_absent_file(self):
        before = self.write()
        result = self.update(draft(domain="absent.com"), domain="absent.com")
        self.assert_refused(result, "conflict", "domain_missing", before)
        self.config.unlink()
        result = self.update(draft(), expected=0)
        self.assertEqual((result["status"], result["code"]), ("conflict", "domain_missing"))
        self.assertFalse(self.config.exists())

    def test_duplicate_entries_and_malformed_files_are_unreadable(self):
        texts = {
            "duplicate entry": json.dumps(dict(BASE, domains=[RICH, RICH])),
            "duplicate key": json.dumps(BASE)[:-1] + ', "revision": 9}',
            "duplicate entry key": json.dumps(BASE).replace('"marker":', '"marker": "x", "marker":'),
            "NaN": json.dumps(BASE).replace('"revision": 3', '"revision": NaN'),
            "float revision": json.dumps(BASE).replace('"revision": 3', '"revision": 3.0'),
            "checks not object": json.dumps(dict(BASE, domains=[dict(RICH, checks=[])])),
            "check enabled string": json.dumps(dict(BASE, domains=[dict(
                RICH, checks={"tls": {"enabled": "yes"}})])),
            "timezone number": json.dumps(dict(BASE, timezone=5)),
            "not utf-8": b"\xff",
        }
        for label, text in texts.items():
            with self.subTest(label=label):
                data = text if isinstance(text, bytes) else text.encode()
                self.config.write_bytes(data)
                result = self.update(draft(**TLS_EDIT))
                self.assert_refused(result, "unavailable", "config_unreadable", data)
                self.assertEqual(updater.snapshot(self.config, "example.com"),
                                 ("config_unreadable", None))


class UnknownSavedFields(UpdateCase):
    """The edit replaces the entry's checks object, so a saved check or
    check field it does not know is refused, never dropped."""

    def test_unknown_check_or_check_field_is_unreadable_and_nothing_changes(self):
        checks = copy.deepcopy(DEFAULT_CHECKS)
        cases = {
            "unknown check": dict(checks, ping={"enabled": True, "schedule": "* * * * *"}),
            "unknown check field": dict(checks, tls=dict(checks["tls"], timeout=5)),
            "unknown field on a defaulted check": {"dns": {"enabled": True, "retries": 2}},
        }
        self.journal.write_bytes(b"")
        for label, saved in cases.items():
            with self.subTest(label):
                before = self.write(dict(BASE, domains=[SIBLING, dict(RICH, checks=saved)]))
                result = self.update(draft(**TLS_EDIT))
                self.assert_refused(result, "unavailable", "config_unreadable", before)
                self.assertEqual(updater.snapshot(self.config, "example.com"),
                                 ("config_unreadable", None))
                self.assertEqual(self.journal.read_bytes(), b"")
                self.assertEqual(sorted(p.name for p in self.etc.iterdir()), ["domains.json"])

    def test_unknown_sibling_field_is_kept_for_the_dispatcher_to_judge(self):
        sibling = {"domain": "other.com", "checks": {"dns": {"enabled": True, "timeout": 5}}}
        before = self.write(dict(BASE, domains=[sibling, RICH]))
        result = self.update(draft(**TLS_EDIT))
        self.assert_refused(result, "invalid", None, before)
        self.assertTrue(any("timeout" in m for m in result["errors"]["review"]), result)
        self.assertEqual(self.events(), [])


class Revisions(UpdateCase):
    def test_stale_revision_is_checked_before_a_missing_domain(self):
        before = self.write()
        result = self.update(draft(**TLS_EDIT), expected=2)
        self.assert_refused(result, "conflict", "stale_revision", before)
        self.assertEqual(result["current_revision"], 3)
        result = self.update(draft(domain="absent.com"), domain="absent.com", expected=2)
        self.assertEqual(result["code"], "stale_revision")

    def test_absent_revision_is_zero(self):
        self.write({k: v for k, v in BASE.items() if k != "revision"})
        result = self.update(draft(**TLS_EDIT), expected=0)
        self.assertEqual((result["status"], result["revision"]), ("saved", 1), result)
        self.assertEqual(self.loaded()["revision"], 1)

    def test_revision_exhausted(self):
        before = self.write(dict(BASE, revision=saver.MAX_REVISION))
        result = self.update(draft(**TLS_EDIT), expected=saver.MAX_REVISION)
        self.assert_refused(result, "unavailable", "revision_exhausted", before)


class Timezone(UpdateCase):
    def test_zone_change_with_other_domains_is_refused(self):
        before = self.write()
        result = self.update(draft(timezone="Europe/London"))
        self.assert_refused(result, "invalid", None, before)
        self.assertIn("timezone: saved domains use UTC", " ".join(result["errors"]["schedules"]))

    def test_sole_domain_zone_change_persists(self):
        self.write(dict(BASE, domains=[RICH]))
        result = self.update(draft(timezone="Europe/London"))
        self.assertEqual(result["status"], "saved", result)
        config = self.loaded()
        self.assertEqual((config["timezone"], list(config)), ("Europe/London", list(BASE)))

    def test_absent_zone_stays_absent_when_unchanged(self):
        self.write({k: v for k, v in dict(BASE, domains=[RICH]).items() if k != "timezone"})
        result = self.update(draft(**TLS_EDIT))
        self.assertEqual(result["status"], "saved", result)
        self.assertNotIn("timezone", self.loaded())


class Retries(UpdateCase):
    def test_duplicate_and_reused_ids(self):
        self.write()
        self.assertEqual(self.update(draft(**TLS_EDIT))["status"], "saved")
        result = self.update(draft(**TLS_EDIT))
        self.assertEqual((result["status"], result["saved"], result["revision"]),
                         ("duplicate", True, 4))
        before = self.config.read_bytes()
        for label, kwargs in (("other draft", {"body": draft(include_www=False)}),
                              ("other actor", {"actor": dict(ACTOR, user="bob")}),
                              ("other revision", {"expected": 4})):
            with self.subTest(label):
                body = kwargs.pop("body", draft(**TLS_EDIT))
                self.assert_refused(self.update(body, **kwargs), "conflict", "request_reused",
                                    before)

    def test_replay_precedes_revision_existence_and_config_checks(self):
        """A committed edit's retry is answered from the journal even after
        the file moved on: a later revision, the domain gone, or the file
        unreadable. Nothing is written and no journal line is added."""
        self.write()
        self.assertEqual(self.update(draft(**TLS_EDIT))["status"], "saved")
        lines = len(self.events())
        later = dict(BASE, revision=9, domains=[SIBLING])
        for label, data in (("revision moved and domain gone", json.dumps(later)),
                            ("unreadable", "{not json")):
            with self.subTest(label):
                self.config.write_text(data, encoding="utf-8")
                before = self.config.read_bytes()
                result = self.update(draft(**TLS_EDIT))
                self.assertEqual((result["status"], result["revision"]), ("duplicate", 4), result)
                self.assertEqual(self.config.read_bytes(), before)
                self.assertEqual(len(self.events()), lines)

    def test_ids_never_cross_between_create_and_update(self):
        self.write()
        self.assertEqual(self.create("new.com", "create-00000000001")["status"], "saved")
        before = self.config.read_bytes()
        self.assert_refused(self.update(draft(**TLS_EDIT), request_id="create-00000000001",
                                        expected=4), "conflict", "request_reused", before)
        self.assertEqual(self.update(draft(**TLS_EDIT), expected=4)["status"], "saved")
        before = self.config.read_bytes()
        self.assert_refused(self.create("third.com", RID, expected=5), "conflict",
                            "request_reused", before)

    def abort(self, call):
        """Run call with the replace failing, so the next call aborts its intent."""
        with patch.object(saver, "_replace_config", side_effect=OSError("disk")):
            result = call()
        self.assertEqual((result["status"], result["code"]), ("pending", "commit_unconfirmed"))

    def test_aborted_ids_never_cross_either_way(self):
        before = self.write()
        self.abort(lambda: self.create("new.com", "create-00000000001"))
        self.assert_refused(self.update(draft(**TLS_EDIT), request_id="create-00000000001"),
                            "conflict", "request_reused", before)
        self.abort(lambda: self.update(draft(**TLS_EDIT)))
        self.assert_refused(self.create("new.com", RID), "conflict", "request_reused", before)
        self.assertEqual([e["event"] for e in self.events()],
                         ["intent", "aborted", "intent", "aborted"])

    def test_aborted_update_retries_only_when_everything_matches(self):
        before = self.write()
        self.abort(lambda: self.update(draft(**TLS_EDIT)))
        for label, kwargs in (("other actor", {"actor": dict(ACTOR, user="bob")}),
                              ("other revision", {"expected": 2}),
                              ("other draft", {"body": draft(include_www=False)})):
            with self.subTest(label):
                body = kwargs.pop("body", draft(**TLS_EDIT))
                self.assert_refused(self.update(body, **kwargs), "conflict", "request_reused",
                                    before)
        result = self.update(draft(**TLS_EDIT))
        self.assertEqual((result["status"], result["revision"]), ("saved", 4), result)


class Transaction(UpdateCase):
    def test_busy_lock_refuses_update_and_create(self):
        before = self.write()
        fd = os.open(self.state / saver.LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        with patch.object(saver, "LOCK_WAIT", 0.1):
            self.assert_refused(self.update(draft(**TLS_EDIT)), "busy", "busy", before)
            self.assert_refused(self.create("new.com", "create-00000000001"), "busy", "busy",
                                before)

    def crash_after_replace(self):
        appended = []
        real = saver._append

        def append(fd, record):
            if appended:
                raise Crash()
            appended.append(record)
            real(fd, record)

        with patch.object(saver, "_append", append), self.assertRaises(Crash):
            self.update(draft(**TLS_EDIT))

    def test_landed_update_intent_is_committed_by_the_next_create(self):
        self.write()
        self.crash_after_replace()
        result = self.create("new.com", "create-00000000001", expected=4)
        self.assertEqual(result["status"], "saved", result)
        recovered = self.events()[1]
        self.assertEqual((recovered["event"], recovered["op"], recovered["recovered"]),
                         ("committed", "update", True))
        self.assertEqual(self.update(draft(**TLS_EDIT))["status"], "duplicate")

    def test_unlanded_update_intent_is_aborted_by_the_next_update(self):
        before = self.write()
        with patch.object(saver, "_replace_config", side_effect=Crash()), \
                self.assertRaises(Crash):
            self.update(draft(**TLS_EDIT))
        self.assertEqual(self.config.read_bytes(), before)
        result = self.update(draft(include_www=False), request_id="upd-000000000000002")
        self.assertEqual(result["status"], "saved", result)
        self.assertEqual([(e["event"], e["op"]) for e in self.events()],
                         [("intent", "update"), ("aborted", "update"),
                          ("intent", "update"), ("committed", "update")])

    def test_unconfirmed_sync_is_pending(self):
        self.write()
        self.crash_after_replace()
        with patch.object(saver, "fsync_directory", side_effect=OSError("io")):
            result = self.update(draft(include_www=False), request_id="upd-000000000000002")
        self.assertEqual((result["status"], result["code"]), ("pending", "commit_unconfirmed"))


class CreateUnchanged(UpdateCase):
    def test_create_digest_and_record_format(self):
        self.write()
        self.assertEqual(self.create("new.com", "create-00000000001")["status"], "saved")
        preview = domain_setup.preview({"domain": "new.com"}, NOW)
        canonical = json.dumps({"config": preview["config"],
                                "notifications": preview["notifications"]},
                               separators=(",", ":"), sort_keys=True)
        for event in self.events():
            self.assertEqual(set(event) - {"recovered"},
                             {"v", "event", "at", "request_id", "actor", "domain", "digest",
                              "from_revision", "to_revision", "config_sha256"})
            self.assertEqual(event["digest"], hashlib.sha256(canonical.encode()).hexdigest())


class Snapshot(UpdateCase):
    def test_shape_defaults_and_no_marker_text(self):
        self.write(dict(BASE, domains=[{"domain": "other.com"}, RICH]))
        code, snap = updater.snapshot(self.config, "example.com")
        self.assertEqual(code, "ok")
        self.assertEqual(snap, {
            "revision": 3, "timezone": "UTC", "other_domains": 1,
            "draft": draft(), "preserved": {"marker": True, "require_http_redirect": True,
                                            "require_www_redirect": True, "dkim_selectors": 2}})
        self.assertNotIn("Example Shop", json.dumps(snap))
        code, legacy = updater.snapshot(self.config, "other.com")
        self.assertEqual(legacy["draft"], draft(domain="other.com"))
        self.assertEqual(legacy["preserved"], {"marker": False, "require_http_redirect": False,
                                               "require_www_redirect": False,
                                               "dkim_selectors": 0})

    def test_missing(self):
        self.assertEqual(updater.snapshot(self.config, "example.com"), ("domain_missing", None))
        self.write()
        self.assertEqual(updater.snapshot(self.config, "absent.com"), ("domain_missing", None))


if __name__ == "__main__":
    unittest.main()
