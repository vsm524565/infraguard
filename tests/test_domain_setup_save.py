"""Save a new domain (master/domain_setup_save.py).

Offline. Uses the real domain-monitor/domain-dispatch.sh with a fixed
clock; every path is a temporary directory. Failure and crash seams are
patched at named steps (_append, _replace_config, fsync_directory).

    python3 -m unittest tests.test_domain_setup_save -v
"""

import calendar
import fcntl
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "master"))

import domain_setup  # noqa: E402
import domain_setup_save as saver  # noqa: E402

NOW = calendar.timegm(time.strptime("2026-11-30T10:00Z", "%Y-%m-%dT%H:%MZ"))
ACTOR = {"user": "alice", "uid": 1001, "via": "operator-api"}
EXAMPLE = json.loads((ROOT / "domain-monitor" / "domains.example.json").read_text())


class Crash(BaseException):
    """Stops a save between two steps, as a killed process would."""


class SaveCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.etc = self.root / "etc"
        self.state = self.root / "state"
        self.etc.mkdir()
        self.state.mkdir()
        self.config = self.etc / "domains.json"
        self.journal = self.state / saver.JOURNAL_FILE
        stderr = patch.object(saver, "log_error")   # keep test output clean
        self.log = stderr.start()
        self.addCleanup(stderr.stop)

    def write_config(self, config, mode=0o644):
        self.config.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
        self.config.chmod(mode)
        return self.config.read_bytes()

    def save(self, domain="example.com", request_id="req-0000000000000001", expected=0,
             actor=ACTOR, **draft):
        return saver.save({"domain": domain, **draft}, config_path=self.config,
                          state_dir=self.state, actor=actor, request_id=request_id,
                          expected_revision=expected, now=NOW)

    def events(self):
        if not self.journal.exists():
            return []
        return [json.loads(line) for line in self.journal.read_text().splitlines()]

    def loaded(self):
        return json.loads(self.config.read_text())


class CreateTests(SaveCase):
    def test_first_save_creates_revision_one_and_records_intent_then_commit(self):
        result = self.save()
        self.assertEqual((result["status"], result["saved"], result["revision"], result["audit"]),
                         ("saved", True, 1, "recorded"), result)
        config = self.loaded()
        self.assertEqual((config["revision"], config["timezone"]), (1, "UTC"))
        self.assertEqual([d["domain"] for d in config["domains"]], ["example.com"])
        self.assertEqual(self.config.stat().st_mode & 0o777, saver.NEW_FILE_MODE)
        intent, committed = self.events()
        self.assertEqual((intent["event"], committed["event"]), ("intent", "committed"))
        self.assertEqual(intent["actor"], ACTOR)
        self.assertEqual((intent["from_revision"], intent["to_revision"]), (0, 1))
        self.assertEqual(intent["config_sha256"], saver._sha256(self.config.read_bytes()))
        self.assertFalse(committed["recovered"])
        self.assertEqual(intent["at"], "2026-11-30T10:00:00Z")

    def test_existing_domains_and_metadata_are_preserved_and_revision_bumped(self):
        self.write_config(EXAMPLE, mode=0o640)
        result = self.save(expected=1)
        self.assertEqual((result["status"], result["revision"]), ("saved", 2), result)
        config = self.loaded()
        self.assertEqual(config["domains"][0], EXAMPLE["domains"][0])
        self.assertEqual(config["probe_label"], "local")
        self.assertEqual(config["revision"], 2)
        self.assertEqual(config["domains"][1]["domain"], "example.com")
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o640)
        self.assertEqual(list(self.etc.iterdir()), [self.config], "no temporary file left")

    def test_saved_file_passes_the_dispatcher(self):
        self.write_config(EXAMPLE)
        self.save(expected=1)
        errors = domain_setup._Errors()
        saver._validate(self.config, errors)
        self.assertFalse(errors.any(), errors.by_step)


class RefusalTests(SaveCase):
    def assert_untouched(self, before):
        self.assertEqual(self.config.read_bytes() if self.config.exists() else None, before)
        self.assertFalse([e for e in self.events() if e["event"] == "intent"])

    def test_invalid_draft_touches_nothing(self):
        result = self.save(domain="not a domain")
        self.assertEqual((result["status"], result["saved"]), ("invalid", False))
        self.assertTrue(result["errors"]["domain"])
        self.assertEqual(list(self.state.iterdir()), [], "no lock or journal for an invalid draft")
        self.assertFalse(self.config.exists())

    def test_bad_schedule_is_refused_by_the_preview(self):
        result = self.save(checks={"tls": {"schedule": "61 * * * *"}})
        self.assertEqual(result["status"], "invalid")
        self.assertTrue(result["errors"]["schedules"], result)

    def test_telegram_is_refused_until_the_schema_can_hold_it(self):
        result = self.save(notifications={"channel": "telegram", "destination": "-1001234567890"})
        self.assertEqual(result["status"], "invalid")
        self.assertIn("Telegram cannot be saved yet", result["errors"]["notifications"][0])
        self.assertFalse(self.config.exists())

    def test_explicit_none_notifications_are_accepted(self):
        self.assertEqual(self.save(notifications={"channel": "none"})["status"], "saved")

    def test_request_fields_are_checked(self):
        for request_id, expected in (("short", 0), ("x" * 65, 0), ("req;0000000000000", 0),
                                     ("req-0000000000000001", True),
                                     ("req-0000000000000001", -1), ("req-0000000000000001", "0")):
            with self.subTest(request_id=request_id, expected=expected):
                result = self.save(request_id=request_id, expected=expected)
                self.assertEqual(result["status"], "invalid")
                self.assertTrue(result["errors"]["review"])

    def test_actor_must_be_trusted_shape(self):
        for actor in (None, {"user": "Alice", "uid": 1, "via": "panel"},
                      {"user": "alice", "uid": -1, "via": "panel"},
                      {"user": "alice", "uid": True, "via": "panel"},
                      {"user": "alice", "uid": None, "via": "request"},
                      {"user": "alice", "uid": None, "via": "panel", "extra": 1}):
            with self.subTest(actor=actor), self.assertRaises(ValueError):
                self.save(actor=actor)

    def test_stale_revision_is_a_conflict(self):
        before = self.write_config(EXAMPLE)
        result = self.save(expected=0)
        self.assertEqual((result["status"], result["code"], result["current_revision"]),
                         ("conflict", "stale_revision", 1))
        self.assert_untouched(before)

    def test_existing_domain_is_a_conflict(self):
        before = self.write_config(EXAMPLE)
        result = self.save(domain="vivekshyamm.com", expected=1)
        self.assertEqual((result["status"], result["code"]), ("conflict", "domain_exists"))
        self.assert_untouched(before)

    def test_other_timezone_is_refused_not_rescheduled(self):
        before = self.write_config(dict(EXAMPLE, timezone="Europe/London"))
        result = self.save(expected=1, timezone="UTC")
        self.assertEqual(result["status"], "invalid")
        self.assertIn("saved domains use Europe/London", result["errors"]["schedules"][0])
        self.assert_untouched(before)
        self.assertEqual(self.save(expected=1, timezone="Europe/London")["status"], "saved")
        self.assertEqual(self.loaded()["timezone"], "Europe/London")

    def test_missing_saved_zone_means_utc(self):
        config = dict(EXAMPLE)
        del config["timezone"]
        self.write_config(config)
        self.assertEqual(self.save(expected=1, timezone="Asia/Kolkata")["status"], "invalid")
        self.assertEqual(self.save(expected=1, timezone="UTC")["status"], "saved")

    def test_merged_config_is_refused_by_dispatcher_validate(self):
        domains = [dict(EXAMPLE["domains"][0], domain=f"site{i}.com") for i in range(20)]
        before = self.write_config(dict(EXAMPLE, domains=domains))
        result = self.save(expected=1)
        self.assertEqual(result["status"], "invalid")
        self.assertIn("domains: at most 20", result["errors"]["review"])
        self.assert_untouched(before)
        self.assertEqual(list(self.etc.iterdir()), [self.config])

    def test_invalid_existing_config_blocks_the_save(self):
        broken = dict(EXAMPLE, domains=[dict(EXAMPLE["domains"][0], marker="")])
        before = self.write_config(broken)
        result = self.save(expected=1)
        self.assertEqual(result["status"], "invalid")
        self.assertTrue(any("marker" in line for line in result["errors"]["review"]), result)
        self.assert_untouched(before)

    def test_unreadable_existing_config(self):
        self.config.write_text("{not json", encoding="utf-8")
        self.assertEqual(self.save()["code"], "config_unreadable")
        self.config.unlink()
        self.config.symlink_to(self.root / "elsewhere.json")
        self.assertEqual(self.save()["code"], "config_unreadable")

    def test_validate_timeout_saves_nothing(self):
        real = domain_setup._run

        def run(scratch, deadline, *args):
            if args[0] == "validate" and os.path.basename(scratch).startswith("infraguard-save-"):
                return "timeout", "", ""
            return real(scratch, deadline, *args)
        with patch.object(domain_setup, "_run", run):
            result = self.save()
        self.assertEqual(result["status"], "invalid")
        self.assertIn("The configuration check timed out. Try again.", result["errors"]["review"])
        self.assertFalse(self.config.exists())
        self.assertEqual(list(self.etc.iterdir()), [])

    def test_validate_scratch_failure_is_a_review_error_not_an_exception(self):
        real = tempfile.mkdtemp

        def mkdtemp(*args, **kwargs):
            if kwargs.get("prefix") == "infraguard-save-":
                raise OSError("no space left")
            return real(*args, **kwargs)
        with patch.object(saver.tempfile, "mkdtemp", mkdtemp):
            result = self.save()
        self.assertEqual(result["status"], "invalid")
        self.assertEqual(result["errors"]["review"], ["The configuration check is unavailable."])
        self.assertFalse(self.config.exists())
        self.assertEqual(list(self.etc.iterdir()), [])
        self.assertEqual(self.events(), [])

    def test_lock_error_is_state_unavailable_not_an_exception(self):
        with patch.object(saver, "take_lock", side_effect=OSError("no locks available")):
            result = self.save()
        self.assertEqual((result["status"], result["saved"], result["code"]),
                         ("unavailable", False, "state_unavailable"))
        self.assertFalse(self.config.exists())
        self.assertEqual(self.events(), [])

    def test_config_read_is_bounded_if_the_file_grows_after_fstat(self):
        self.config.write_bytes(b" " * (saver.MAX_CONFIG_BYTES + 70000))
        real_fstat, real_read, read = os.fstat, os.read, []

        def fstat(fd):   # the size seen before the file "grew"
            info = real_fstat(fd)
            return os.stat_result((info.st_mode, *info[1:6], 10, *info[7:]))

        def counting_read(fd, size):
            chunk = real_read(fd, size)
            read.append(len(chunk))
            return chunk
        with patch.object(saver.os, "fstat", fstat), patch.object(saver.os, "read", counting_read):
            with self.assertRaisesRegex(OSError, "larger than the dispatcher accepts"):
                saver._read_config(self.config)
        self.assertEqual(sum(read), saver.MAX_CONFIG_BYTES + 1)
        self.assertEqual(self.save(expected=0)["code"], "config_unreadable")

    def test_oversized_result_is_refused(self):
        with patch.object(saver, "MAX_CONFIG_BYTES", 200):
            result = self.save()
        self.assertEqual(result["status"], "invalid")
        self.assertFalse(self.config.exists())


class DuplicateAndConcurrencyTests(SaveCase):
    def test_repeated_request_returns_the_first_result(self):
        first = self.save()
        saved = self.config.read_bytes()
        again = self.save()   # same request_id, same (now stale) expected revision
        self.assertEqual((again["status"], again["saved"], again["revision"]), ("duplicate", True, 1))
        self.assertEqual(self.config.read_bytes(), saved)
        self.assertEqual(len(self.events()), 2)
        self.assertEqual(first["revision"], again["revision"])

    def test_equivalent_raw_draft_is_the_same_request(self):
        self.save(domain="Example.com.")
        self.assertEqual(self.save(domain=" example.com")["status"], "duplicate")

    def test_reused_request_id_with_other_draft_or_actor_is_refused(self):
        self.save()
        self.assertEqual(self.save(domain="other.com", expected=1)["code"], "request_reused")
        other = dict(ACTOR, user="bob")
        self.assertEqual(self.save(actor=other)["code"], "request_reused")
        self.assertEqual(self.loaded()["revision"], 1)

    def test_concurrent_writers_with_same_revision_one_wins(self):
        results = []
        barrier = threading.Barrier(2)

        def writer(domain, request_id):
            barrier.wait()
            results.append(self.save(domain=domain, request_id=request_id))
        threads = [threading.Thread(target=writer, args=("alpha.com", "req-alpha-00000001")),
                   threading.Thread(target=writer, args=("beta.com", "req-beta-000000001"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        statuses = sorted((r["status"], r["code"]) for r in results)
        self.assertEqual(statuses, [("conflict", "stale_revision"), ("saved", None)])
        self.assertEqual(len(self.loaded()["domains"]), 1)
        self.assertEqual([e["event"] for e in self.events()], ["intent", "committed"])

    def test_sequential_writers_each_bump_the_revision(self):
        self.save(domain="alpha.com", request_id="req-alpha-00000001", expected=0)
        result = self.save(domain="beta.com", request_id="req-beta-000000001", expected=1)
        self.assertEqual(result["revision"], 2)
        self.assertEqual([d["domain"] for d in self.loaded()["domains"]], ["alpha.com", "beta.com"])

    def test_held_lock_is_busy(self):
        fd = os.open(self.state / saver.LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        with patch.object(saver, "LOCK_WAIT", 0.1):
            result = self.save()
        self.assertEqual(result["status"], "busy")
        self.assertFalse(self.config.exists())


class AuditRecoveryTests(SaveCase):
    def crash_in_replace(self, after):
        real = saver._replace_config

        def replace(temp, path):
            if after:
                real(temp, path)
            raise Crash()
        return patch.object(saver, "_replace_config", replace)

    def test_crash_before_replace_is_recorded_aborted_and_retry_saves(self):
        before = self.write_config(EXAMPLE)
        with self.crash_in_replace(after=False), self.assertRaises(Crash):
            self.save(expected=1)
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(self.events()[-1]["event"], "intent")
        result = self.save(expected=1)
        self.assertEqual((result["status"], result["revision"]), ("saved", 2))
        events = self.events()
        self.assertEqual([e["event"] for e in events], ["intent", "aborted", "intent", "committed"])
        self.assertTrue(events[1]["recovered"])

    def test_crash_after_replace_is_recovered_as_committed_and_retry_is_duplicate(self):
        self.write_config(EXAMPLE)
        with self.crash_in_replace(after=True), self.assertRaises(Crash):
            self.save(expected=1)
        self.assertEqual(self.loaded()["revision"], 2)
        result = self.save(expected=1)
        self.assertEqual((result["status"], result["revision"]), ("duplicate", 2))
        events = self.events()
        self.assertEqual([e["event"] for e in events], ["intent", "committed"])
        self.assertTrue(events[1]["recovered"])
        self.assertEqual(events[1]["actor"], ACTOR)

    def test_recovery_runs_for_a_different_request_too(self):
        with self.crash_in_replace(after=True), self.assertRaises(Crash):
            self.save()
        result = self.save(domain="other.com", request_id="req-other-00000001", expected=1)
        self.assertEqual((result["status"], result["revision"]), ("saved", 2))
        self.assertEqual([e["event"] for e in self.events()],
                         ["intent", "committed", "intent", "committed"])

    def test_other_temporary_files_are_never_deleted(self):
        # Could belong to another writer of this directory; only the save's
        # own temporary file is removed.
        foreign = self.etc / (saver.TEMP_PREFIX + "abc")
        foreign.write_text("partial")
        with self.crash_in_replace(after=False), self.assertRaises(Crash):
            self.save()
        self.assertTrue(foreign.exists())
        self.assertEqual(self.save()["status"], "saved")
        self.assertTrue(foreign.exists())
        self.assertEqual(sorted(self.etc.iterdir()), sorted([self.config, foreign]))

    def test_recovery_syncs_the_directory_before_recording_committed(self):
        with self.crash_in_replace(after=True), self.assertRaises(Crash):
            self.save()
        order = []
        real_sync, real_append = saver.fsync_directory, saver._append

        def sync(directory):
            order.append(("sync", Path(directory)))
            real_sync(directory)

        def append(fd, record):
            order.append(("append", record["event"]))
            real_append(fd, record)
        with patch.object(saver, "fsync_directory", sync), patch.object(saver, "_append", append):
            self.assertEqual(self.save()["status"], "duplicate")
        self.assertEqual(order, [("sync", self.etc), ("append", "committed")])

    def test_repeated_recovery_sync_failure_keeps_intent_open_then_resolves(self):
        with self.crash_in_replace(after=True), self.assertRaises(Crash):
            self.save()
        landed = self.config.read_bytes()
        failing = patch.object(saver, "fsync_directory", side_effect=OSError("io error"))
        with failing as sync:
            for attempt in range(3):
                with self.subTest(attempt=attempt):
                    same = self.save()
                    self.assertEqual((same["status"], same["saved"], same["code"], same["audit"]),
                                     ("pending", False, "commit_unconfirmed", "pending"))
                    # A later writer must not get through the open intent.
                    other = self.save(domain="other.com", request_id="req-other-00000001",
                                      expected=1)
                    self.assertEqual((other["status"], other["code"]),
                                     ("pending", "commit_unconfirmed"))
                    self.assertEqual([e["event"] for e in self.events()], ["intent"])
                    self.assertEqual(self.config.read_bytes(), landed)
            self.assertEqual(sync.call_count, 6)
        self.assertEqual(list(self.etc.iterdir()), [self.config])
        retry = self.save()
        self.assertEqual((retry["status"], retry["revision"]), ("duplicate", 1))
        events = self.events()
        self.assertEqual([e["event"] for e in events], ["intent", "committed"])
        self.assertTrue(events[1]["recovered"])
        later = self.save(domain="other.com", request_id="req-other-00000001", expected=1)
        self.assertEqual((later["status"], later["revision"]), ("saved", 2))

    def test_aborted_recovery_does_not_need_the_directory_sync(self):
        with self.crash_in_replace(after=False), self.assertRaises(Crash):
            self.save()
        with patch.object(saver, "fsync_directory", side_effect=OSError("io error")):
            self.assertEqual(self.save(domain="other.com", request_id="req-other-00000001")
                             ["code"], "commit_unconfirmed")   # its own replace sync fails
        self.assertEqual([e["event"] for e in self.events()], ["intent", "aborted", "intent"])

    def test_intent_append_failure_changes_nothing(self):
        before = self.write_config(EXAMPLE)
        with patch.object(saver, "_append", side_effect=OSError("disk full")):
            result = self.save(expected=1)
        self.assertEqual((result["status"], result["code"]), ("unavailable", "audit_unavailable"))
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(self.events(), [])
        self.assertEqual(list(self.etc.iterdir()), [self.config])

    def test_committed_append_failure_is_pending_not_saved(self):
        self.write_config(EXAMPLE)
        real, calls = saver._append, []

        def append(fd, record):
            calls.append(record["event"])
            if record["event"] == "committed":
                raise OSError("disk full")
            real(fd, record)
        with patch.object(saver, "_append", append):
            result = self.save(expected=1)
        self.assertEqual((result["status"], result["saved"], result["audit"]),
                         ("pending", False, "pending"))
        self.assertEqual(self.loaded()["revision"], 2)
        retry = self.save(expected=1)
        self.assertEqual((retry["status"], retry["revision"]), ("duplicate", 2))
        self.assertEqual([e["event"] for e in self.events()], ["intent", "committed"])

    def test_directory_sync_failure_is_pending_until_resolved(self):
        self.journal.touch()   # so only the configuration directory sync fails
        with patch.object(saver, "fsync_directory", side_effect=OSError("io error")):
            result = self.save()
        self.assertEqual((result["status"], result["code"]), ("pending", "commit_unconfirmed"))
        self.assertEqual([e["event"] for e in self.events()], ["intent"])
        self.assertEqual(self.save()["status"], "duplicate")

    def test_failed_rename_is_aborted_and_retry_saves(self):
        with patch.object(saver.os, "replace", side_effect=OSError("cross-device")):
            result = self.save()
        self.assertEqual(result["status"], "pending")
        self.assertFalse(self.config.exists())
        retry = self.save()
        self.assertEqual((retry["status"], retry["revision"]), ("saved", 1))
        self.assertEqual([e["event"] for e in self.events()],
                         ["intent", "aborted", "intent", "committed"])

    def test_partial_last_line_is_removed_before_appending(self):
        self.save()
        with self.journal.open("ab") as file:
            file.write(b'{"event":"inte')
        result = self.save(domain="other.com", request_id="req-other-00000001", expected=1)
        self.assertEqual(result["status"], "saved")
        self.assertEqual(len(self.events()), 4)

    def test_unreadable_last_record_blocks_saves(self):
        self.journal.write_text("not json\n")
        result = self.save()
        self.assertEqual((result["status"], result["code"]), ("unavailable", "audit_unavailable"))
        self.assertFalse(self.config.exists())

    def test_journal_that_is_not_a_file_blocks_saves(self):
        self.journal.symlink_to(self.root / "elsewhere")
        self.assertEqual(self.save()["code"], "audit_unavailable")
        self.assertFalse(self.config.exists())


if __name__ == "__main__":
    unittest.main()
