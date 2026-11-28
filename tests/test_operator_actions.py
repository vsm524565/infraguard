"""Acknowledge an incident (roadmap step 2, first write action).

operator_actions.acknowledge against the operator fixtures, with the
real alert engine lock file: compare-and-swap under the lock, lock
timeout, recovered and archived incidents, duplicates, concurrency,
audit, and the commit and durability boundary.

    python3 -m unittest tests.test_operator_actions -v
"""

import contextlib
import fcntl
import hashlib
import io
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
sys.path.insert(0, str(ROOT / "tests"))

import operator_actions  # noqa: E402
import operator_fixtures as fx  # noqa: E402
from operator_view import OperatorView  # noqa: E402

UID = os.getuid()


def revision(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16]


class ActionTestCase(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = fx.build(self.root)
        self.alerts = self.state / "alerts"
        (self.alerts / "audit").mkdir()
        (self.alerts / "run.lock").touch()     # as the installer provisions it
        self.open_dir = self.alerts / "incidents" / "open"
        self.disk = self.open_dir / f"{fx.INCIDENT_DISK}.json"
        self.audit = self.alerts / "audit" / "operator-actions.jsonl"

    def ack(self, incident_id=fx.INCIDENT_DISK, rev=None, uid=UID, now=fx.NOW + 60):
        if rev is None:
            rev = revision(self.open_dir / f"{incident_id}.json")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            status, body = operator_actions.acknowledge(self.state, incident_id, rev, uid, now=now)
        self.stderr = err.getvalue()
        return status, body

    def audit_lines(self):
        if not self.audit.exists():
            return []
        return [json.loads(line) for line in self.audit.read_text().splitlines()]


class AcknowledgeTests(ActionTestCase):

    def test_acknowledges_with_the_kernel_uid_and_returns_the_new_revision(self):
        before = revision(self.disk)
        status, body = self.ack(rev=before)

        self.assertEqual(status, 200)
        self.assertEqual((body["changed"], body["audit"], body["commit"]), (True, "recorded", "durable"))
        self.assertEqual(body["revision"], revision(self.disk))
        self.assertNotEqual(body["revision"], before)
        self.assertEqual(body["acknowledged_by"]["uid"], UID)
        self.assertEqual(body["acknowledged_at"], "2026-11-25T12:01:00Z")
        record = json.loads(self.disk.read_text())
        self.assertIs(record["acknowledged"], True)
        self.assertEqual(record["acknowledged_at"], fx.NOW + 60)
        self.assertEqual(record["acknowledged_by"], body["acknowledged_by"])
        # Everything else in the record is unchanged.
        self.assertEqual(record["severity"], "CRITICAL")
        self.assertEqual(self.audit_lines(), [{
            "action": "acknowledge", "incident_id": fx.INCIDENT_DISK, "uid": UID,
            "user": body["acknowledged_by"]["user"], "at": "2026-11-25T12:01:00Z",
            "revision_before": before, "revision_after": body["revision"]}])
        self.assertEqual([p.name for p in self.open_dir.iterdir() if p.name.startswith(".")], [])

    def test_the_view_shows_the_acknowledgement_after_a_restart(self):
        _, body = self.ack()
        incident = OperatorView(self.state, now=fx.NOW).incident(fx.INCIDENT_DISK)["incident"]
        self.assertEqual(incident["lifecycle"], "acknowledged")
        self.assertEqual(incident["acknowledged_by"], body["acknowledged_by"])
        self.assertEqual(incident["acknowledged_at"], body["acknowledged_at"])
        self.assertEqual(incident["revision"], body["revision"])

    def test_repeat_is_idempotent_even_with_a_stale_revision(self):
        old = revision(self.disk)
        _, first = self.ack(rev=old)
        data = self.disk.read_bytes()

        status, again = self.ack(rev=old, uid=UID + 1, now=fx.NOW + 600)

        self.assertEqual(status, 200)
        self.assertEqual(again["changed"], False)
        self.assertEqual(again["audit"], "not_written")
        self.assertEqual(again["acknowledged_by"], first["acknowledged_by"])   # the original actor
        self.assertEqual(again["acknowledged_at"], first["acknowledged_at"])
        self.assertEqual(again["revision"], first["revision"])
        self.assertEqual(self.disk.read_bytes(), data)
        self.assertEqual(len(self.audit_lines()), 1)

    def test_stale_revision_is_409_with_the_current_one_and_nothing_changes(self):
        data = self.disk.read_bytes()
        status, body = self.ack(rev="0" * 16)

        self.assertEqual((status, body["error"]["code"]), (409, "stale_revision"))
        self.assertEqual(body["revision"], revision(self.disk))
        self.assertEqual(self.disk.read_bytes(), data)
        self.assertEqual(self.audit_lines(), [])

    def test_recovered_incident_is_409_before_the_duplicate_check(self):
        # The cron fixture is recovered and already acknowledged.
        path = self.open_dir / f"{fx.INCIDENT_CRON}.json"
        data = path.read_bytes()
        status, body = self.ack(fx.INCIDENT_CRON)

        self.assertEqual((status, body["error"]["code"]), (409, "incident_recovered"))
        self.assertEqual(path.read_bytes(), data)

    def test_archived_and_unknown_incidents_are_404(self):
        for incident_id in (fx.INCIDENT_OLD, "e" * 32):
            with self.subTest(incident_id):
                status, body = self.ack(incident_id, rev="0" * 16)
                self.assertEqual((status, body["error"]["code"]), (404, "not_found"))

    def test_unreadable_record_is_503(self):
        cases = {"invalid JSON": b"{not json", "another ID": json.dumps({"id": "f" * 32}).encode(),
                 "not an object": b"[]"}
        for name, data in cases.items():
            with self.subTest(name):
                self.disk.write_bytes(data)
                status, body = self.ack(rev="0" * 16)
                self.assertEqual((status, body["error"]["code"]), (503, "state_unavailable"))
                self.assertEqual(self.disk.read_bytes(), data)

    def test_missing_uid_is_403(self):
        data = self.disk.read_bytes()
        status, body = self.ack(uid=None)
        self.assertEqual((status, body["error"]["code"]), (403, "forbidden"))
        self.assertEqual(self.disk.read_bytes(), data)

    def test_lock_is_never_created_or_followed(self):
        lock = self.alerts / "run.lock"
        lock.unlink()
        status, body = self.ack()
        self.assertEqual((status, body["error"]["code"]), (503, "state_unavailable"))
        self.assertFalse(lock.exists())

        lock.symlink_to(self.root / "elsewhere.lock")
        status, body = self.ack()
        self.assertEqual((status, body["error"]["code"]), (503, "state_unavailable"))
        self.assertFalse((self.root / "elsewhere.lock").exists())
        self.assertFalse(json.loads(self.disk.read_text())["acknowledged"])


class LockTests(ActionTestCase):

    def hold_engine_lock(self):
        # As the engine does: its own open file description, exclusive.
        handle = open(self.alerts / "run.lock", "a")
        self.addCleanup(handle.close)
        fcntl.flock(handle, fcntl.LOCK_EX)
        return handle

    def test_engine_holding_the_lock_gives_busy_after_the_bounded_wait(self):
        self.hold_engine_lock()
        data = self.disk.read_bytes()
        with patch.object(operator_actions, "LOCK_WAIT", 0.4):
            started = time.monotonic()
            status, body = self.ack()
            elapsed = time.monotonic() - started

        self.assertEqual((status, body["error"]["code"]), (503, "busy"))
        self.assertGreaterEqual(elapsed, 0.4)
        self.assertLess(elapsed, 2)
        self.assertEqual(self.disk.read_bytes(), data)
        self.assertEqual(self.audit_lines(), [])

    def test_waits_for_a_short_engine_run_then_acknowledges(self):
        handle = self.hold_engine_lock()
        threading.Timer(0.3, lambda: fcntl.flock(handle, fcntl.LOCK_UN)).start()
        with patch.object(operator_actions, "LOCK_WAIT", 3):
            status, body = self.ack()
        self.assertEqual((status, body["changed"]), (200, True))

    def test_revision_is_compared_under_the_lock(self):
        # The engine changes the incident while the request waits for the
        # lock: the revision read before is stale once the lock is taken.
        handle = self.hold_engine_lock()
        old = revision(self.disk)

        def engine_run():
            record = json.loads(self.disk.read_text())
            record["seq"] = record.get("seq", 0) + 1
            self.disk.write_text(json.dumps(record, separators=(",", ":")))
            fcntl.flock(handle, fcntl.LOCK_UN)

        threading.Timer(0.3, engine_run).start()
        with patch.object(operator_actions, "LOCK_WAIT", 3):
            status, body = self.ack(rev=old)
        self.assertEqual((status, body["error"]["code"]), (409, "stale_revision"))
        self.assertEqual(body["revision"], revision(self.disk))
        self.assertFalse(json.loads(self.disk.read_text())["acknowledged"])

    def test_concurrent_requests_change_it_once(self):
        rev = revision(self.disk)
        results = []

        def request(uid):
            results.append(operator_actions.acknowledge(self.state, fx.INCIDENT_DISK, rev, uid,
                                                        now=fx.NOW + 60))

        with contextlib.redirect_stderr(io.StringIO()):
            threads = [threading.Thread(target=request, args=(UID + n,)) for n in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)

        self.assertEqual(sorted(status for status, _ in results), [200] * 4)
        self.assertEqual(sum(body["changed"] for _, body in results), 1)
        self.assertEqual(len(self.audit_lines()), 1)


class DurabilityTests(ActionTestCase):

    def test_audit_failure_after_commit_is_reported_and_logged(self):
        (self.alerts / "audit").rmdir()
        (self.alerts / "audit").write_text("not a directory")
        status, body = self.ack()

        self.assertEqual((status, body["changed"], body["audit"]), (200, True, "incomplete"))
        self.assertTrue(json.loads(self.disk.read_text())["acknowledged"])   # committed
        self.assertIn("ERROR: audit record for acknowledge", self.stderr)

    def test_directory_sync_failure_after_replace_is_uncertain(self):
        real = operator_actions.fsync_directory

        def failing(directory):
            if Path(directory) == self.open_dir:
                raise OSError(5, "I/O error")
            return real(directory)

        with patch.object(operator_actions, "fsync_directory", side_effect=failing):
            status, body = self.ack()
        self.assertEqual((status, body["commit"], body["audit"]), (200, "uncertain", "recorded"))
        self.assertTrue(json.loads(self.disk.read_text())["acknowledged"])
        self.assertIn("could not be synced", self.stderr)

    def test_failure_before_the_replace_leaves_the_record_and_no_temporary_file(self):
        data = self.disk.read_bytes()
        with patch.object(operator_actions.os, "replace", side_effect=OSError(28, "No space")):
            status, body = self.ack()
        self.assertEqual((status, body["error"]["code"]), (503, "state_unavailable"))
        self.assertEqual(self.disk.read_bytes(), data)
        self.assertEqual([p.name for p in self.open_dir.iterdir() if p.name.startswith(".")], [])
        self.assertEqual(self.audit_lines(), [])


class PartialAuditTests(ActionTestCase):
    """A short audit write followed by an error must not leave a fragment
    that corrupts the next event (review 1)."""

    real_write = staticmethod(os.write)

    def short_then_fail(self):
        calls = {"n": 0}

        def write(fd, data):
            calls["n"] += 1
            if calls["n"] == 1:
                return self.real_write(fd, bytes(data)[:10])   # partial progress
            raise OSError(28, "No space left on device")
        return write

    def lines(self):
        return [json.loads(line) for line in self.audit.read_bytes().split(b"\n") if line]

    def test_short_write_then_error_is_undone_and_the_next_event_is_clean(self):
        with patch.object(operator_actions.os, "write", side_effect=self.short_then_fail()):
            status, body = self.ack()
        self.assertEqual((status, body["changed"], body["audit"]), (200, True, "incomplete"))
        self.assertTrue(json.loads(self.disk.read_text())["acknowledged"])   # still committed
        self.assertEqual(self.audit.read_bytes(), b"")                       # no fragment left

        status, body = self.ack(fx.INCIDENT_OFFLINE)                         # later, same lock
        self.assertEqual((status, body["audit"]), (200, "recorded"))
        self.assertEqual([event["incident_id"] for event in self.lines()], [fx.INCIDENT_OFFLINE])

    def test_fragment_that_could_not_be_undone_is_removed_by_the_next_append(self):
        with patch.object(operator_actions.os, "write", side_effect=self.short_then_fail()), \
                patch.object(operator_actions.os, "ftruncate", side_effect=OSError(5, "I/O error")):
            status, body = self.ack()
        self.assertEqual(body["audit"], "incomplete")
        self.assertFalse(self.audit.read_bytes().endswith(b"\n"))         # the fragment stayed

        status, body = self.ack(fx.INCIDENT_OFFLINE)
        self.assertEqual(body["audit"], "recorded")
        self.assertEqual([event["incident_id"] for event in self.lines()], [fx.INCIDENT_OFFLINE])
        self.assertIn("partial line", self.stderr)

    def test_complete_earlier_events_are_kept(self):
        self.ack()
        size = self.audit.stat().st_size
        self.audit.write_bytes(self.audit.read_bytes() + b'{"action":"ackno')   # torn tail
        status, body = self.ack(fx.INCIDENT_OFFLINE)
        self.assertEqual(body["audit"], "recorded")
        self.assertEqual([event["incident_id"] for event in self.lines()],
                         [fx.INCIDENT_DISK, fx.INCIDENT_OFFLINE])
        self.assertGreater(self.audit.stat().st_size, size)

    def test_short_writes_that_progress_are_completed(self):
        def tiny(fd, data):
            return self.real_write(fd, bytes(data)[:7])
        with patch.object(operator_actions.os, "write", side_effect=tiny):
            status, body = self.ack()
        self.assertEqual(body["audit"], "recorded")
        self.assertEqual(len(self.lines()), 1)


class CloseTests(ActionTestCase):
    """operator_actions.close: the contract's eligibility, precedence,
    audit and durability rules, with the real engine lock file."""

    def do_close(self, incident_id=fx.INCIDENT_DISK, reason="disk replaced, ticket 42", rev=None,
                 uid=UID, now=fx.NOW + 120):
        if rev is None:
            rev = revision(self.open_dir / f"{incident_id}.json")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            status, body = operator_actions.close(self.state, incident_id, rev, reason, uid, now=now)
        self.stderr = err.getvalue()
        return status, body

    def record(self, incident_id=fx.INCIDENT_DISK):
        return json.loads((self.open_dir / f"{incident_id}.json").read_text())

    def test_closes_an_active_incident(self):
        before = revision(self.disk)
        status, body = self.do_close()
        self.assertEqual(status, 200)
        self.assertEqual((body["changed"], body["condition"], body["lifecycle"], body["audit"], body["commit"]),
                         (True, "active", "closed", "recorded", "durable"))
        self.assertEqual((body["close_reason"], body["closed_at"], body["closed_by"]["uid"]),
                         ("disk replaced, ticket 42", "2026-11-25T12:02:00Z", UID))
        self.assertEqual(body["revision"], revision(self.disk))
        record = self.record()
        self.assertEqual((record["state"], record["closed_at"], record["close_reason"]),
                         ("open", fx.NOW + 120, "disk replaced, ticket 42"))
        self.assertEqual(self.audit_lines(), [{
            "action": "close", "incident_id": fx.INCIDENT_DISK, "uid": UID,
            "user": body["closed_by"]["user"], "at": "2026-11-25T12:02:00Z",
            "revision_before": before, "revision_after": body["revision"],
            "reason": "disk replaced, ticket 42", "prior_lifecycle": "open", "condition": "active"}])

    def test_closes_a_recovered_acknowledged_incident_keeping_the_acknowledgement(self):
        cron = self.open_dir / f"{fx.INCIDENT_CRON}.json"
        acknowledged = json.loads(cron.read_text())["acknowledged"]
        status, body = self.do_close(fx.INCIDENT_CRON, reason="cron fixed")
        self.assertEqual((status, body["changed"], body["condition"]), (200, True, "recovered"))
        record = self.record(fx.INCIDENT_CRON)
        self.assertEqual((record["acknowledged"], record["close_reason"]), (acknowledged, "cron fixed"))
        self.assertEqual(self.audit_lines()[0]["prior_lifecycle"], "acknowledged")

    def test_closes_an_acknowledged_active_incident(self):
        self.ack()
        status, body = self.do_close()
        self.assertEqual((status, body["changed"]), (200, True))
        self.assertTrue(self.record()["acknowledged"])
        self.assertEqual(self.audit_lines()[-1]["prior_lifecycle"], "acknowledged")

    def test_same_reason_again_is_a_no_op_even_with_a_stale_revision(self):
        old = revision(self.disk)
        _, first = self.do_close(rev=old)
        data = self.disk.read_bytes()
        status, again = self.do_close(rev=old, uid=UID + 1,      # trimmed by the parser, as the API does
                                      reason=operator_actions.normalize_reason("  disk replaced, ticket 42 "))
        self.assertEqual((status, again["changed"], again["audit"], again["lifecycle"], again["condition"]),
                         (200, False, "not_written", "closed", "active"))
        self.assertEqual((again["closed_by"], again["closed_at"], again["revision"]),
                         (first["closed_by"], first["closed_at"], first["revision"]))
        self.assertEqual(self.disk.read_bytes(), data)
        self.assertEqual(len(self.audit_lines()), 1)

    def test_another_reason_is_409_incident_closed(self):
        self.do_close()
        data = self.disk.read_bytes()
        status, body = self.do_close(reason="Disk replaced, ticket 42")      # case is kept
        self.assertEqual((status, body["error"]["code"], body["revision"]),
                         (409, "incident_closed", revision(self.disk)))
        self.assertEqual(self.disk.read_bytes(), data)
        self.assertEqual(len(self.audit_lines()), 1)

    def test_stale_revision_on_an_unclosed_incident(self):
        data = self.disk.read_bytes()
        status, body = self.do_close(rev="0" * 16)
        self.assertEqual((status, body["error"]["code"], body["revision"]), (409, "stale_revision", revision(self.disk)))
        self.assertEqual(self.disk.read_bytes(), data)
        self.assertEqual(self.audit_lines(), [])

    def test_archived_unknown_unreadable_unverified_and_missing_lock(self):
        for incident_id in (fx.INCIDENT_OLD, "e" * 32):
            self.assertEqual(self.do_close(incident_id, rev="0" * 16)[0], 404)
        self.assertEqual(self.do_close(uid=None)[1]["error"]["code"], "forbidden")
        (self.alerts / "run.lock").unlink()
        self.assertEqual(self.do_close()[1]["error"]["code"], "state_unavailable")
        (self.alerts / "run.lock").touch()
        self.disk.write_bytes(b"{broken")
        self.assertEqual(self.do_close(rev="0" * 16)[1]["error"]["code"], "state_unavailable")
        self.assertEqual(self.disk.read_bytes(), b"{broken")

    def test_a_matching_record_without_a_known_state_is_503_and_untouched(self):
        base = self.record()
        for name, change in (("unknown state", {"state": "invalid"}), ("no state", None),
                             ("state not a string", {"state": 1})):
            for action in ("close", "acknowledge"):
                with self.subTest(name=name, action=action):
                    record = dict(base)
                    if change is None:
                        record.pop("state")
                    else:
                        record.update(change)
                    self.disk.write_text(json.dumps(record))
                    data = self.disk.read_bytes()
                    status, body = self.do_close() if action == "close" else self.ack()
                    self.assertEqual((status, body["error"]["code"]), (503, "state_unavailable"))
                    self.assertEqual(self.disk.read_bytes(), data)
                    self.assertEqual(self.audit_lines(), [])

    def test_an_unfinished_engine_save_is_503_before_any_other_check(self):
        # The engine's commit record waits (it stopped after saving it): the
        # files may not show that run yet, and the engine would overwrite a
        # change made now. Even an unknown ID is 503, not 404.
        commit = self.alerts / operator_actions.COMMIT_FILE
        commit.write_text("{}")
        data = self.disk.read_bytes()
        for name, call in (("close", self.do_close), ("acknowledge", self.ack),
                           ("unknown", lambda: self.do_close(incident_id="f" * 32, rev="0" * 16))):
            with self.subTest(name):
                status, body = call()
                self.assertEqual((status, body["error"]["code"]), (503, "state_unavailable"))
                self.assertIn("completing a save", body["error"]["message"])
        self.assertEqual(self.disk.read_bytes(), data)
        self.assertEqual(self.audit_lines(), [])
        commit.unlink()                                   # the engine finished
        status, body = self.do_close()
        self.assertEqual((status, body["changed"]), (200, True))

    def test_the_engine_record_removal_is_made_durable_before_any_write(self):
        # Gone from view is not enough: an unsynced removal could come back
        # after a power loss and overwrite this change. A failed sync is 503.
        data = self.disk.read_bytes()
        for name, call in (("close", self.do_close), ("acknowledge", self.ack)):
            with self.subTest(name), patch.object(operator_actions, "fsync_directory",
                                                  side_effect=OSError("sync failed")):
                status, body = call()
                self.assertEqual((status, body["error"]["code"]), (503, "state_unavailable"))
        self.assertEqual(self.disk.read_bytes(), data)
        self.assertEqual(self.audit_lines(), [])
        order, real_sync, real_replace = [], operator_actions.fsync_directory, operator_actions.replace_record

        def sync(path):
            order.append(("sync", Path(path)))
            return real_sync(path)

        def replace(path, new):
            order.append(("write", Path(path).parent.name))
            return real_replace(path, new)

        with patch.object(operator_actions, "fsync_directory", sync), \
                patch.object(operator_actions, "replace_record", replace):
            status, body = self.do_close()
        self.assertEqual((status, body["changed"]), (200, True))
        self.assertEqual(order[0], ("sync", self.alerts))
        self.assertIn(("write", "open"), order)

    def test_a_legacy_record_with_only_the_engine_fields_can_be_closed_and_acknowledged(self):
        legacy = {"id": fx.INCIDENT_DISK, "key": "x/disk", "agent_id": "x", "kind": "disk",
                  "state": "open", "severity": "CRITICAL", "text": "disk", "opened_at": fx.NOW - 60,
                  "changed_at": fx.NOW - 60}
        self.disk.write_text(json.dumps(legacy))
        status, body = self.ack()
        self.assertEqual((status, body["changed"]), (200, True))
        status, body = self.do_close()
        self.assertEqual((status, body["changed"], body["condition"]), (200, True, "active"))

    def test_acknowledge_after_close_is_409_before_recovered_and_duplicate_checks(self):
        for incident_id in (fx.INCIDENT_DISK, fx.INCIDENT_CRON):      # active; recovered and acknowledged
            with self.subTest(incident_id[:4]):
                self.do_close(incident_id)
                path = self.open_dir / f"{incident_id}.json"
                data = path.read_bytes()
                status, body = self.ack(incident_id)
                self.assertEqual((status, body["error"]["code"], body["revision"]),
                                 (409, "incident_closed", revision(path)))
                self.assertEqual(path.read_bytes(), data)

    def test_the_view_shows_the_closure_after_a_restart(self):
        _, body = self.do_close()
        incident = OperatorView(self.state, now=fx.NOW).incident(fx.INCIDENT_DISK)["incident"]
        self.assertEqual((incident["lifecycle"], incident["condition"], incident["close_reason"],
                          incident["closed_by"], incident["closed_at"], incident["revision"]),
                         ("closed", "active", body["close_reason"], body["closed_by"],
                          body["closed_at"], body["revision"]))
        active = [row["incident_id"] for row in OperatorView(self.state, now=fx.NOW).incidents()["incidents"]]
        self.assertIn(fx.INCIDENT_DISK, active)            # a closed active problem stays listed

    def test_busy_engine_lock(self):
        handle = open(self.alerts / "run.lock", "a")
        self.addCleanup(handle.close)
        fcntl.flock(handle, fcntl.LOCK_EX)
        data = self.disk.read_bytes()
        with patch.object(operator_actions, "LOCK_WAIT", 0.3):
            status, body = self.do_close()
        self.assertEqual((status, body["error"]["code"]), (503, "busy"))
        self.assertEqual(self.disk.read_bytes(), data)

    def test_concurrent_close_and_acknowledge_change_it_once(self):
        rev = revision(self.disk)
        results = []
        calls = [lambda: operator_actions.close(self.state, fx.INCIDENT_DISK, rev, "replaced", UID, now=fx.NOW),
                 lambda: operator_actions.acknowledge(self.state, fx.INCIDENT_DISK, rev, UID, now=fx.NOW),
                 lambda: operator_actions.close(self.state, fx.INCIDENT_DISK, rev, "replaced", UID, now=fx.NOW)]
        with contextlib.redirect_stderr(io.StringIO()):
            threads = [threading.Thread(target=lambda c=c: results.append(c())) for c in calls]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
        changed = [body for status, body in results if status == 200 and body.get("changed")]
        self.assertEqual(len(changed), 1)
        self.assertEqual(len(self.audit_lines()), 1)
        record = self.record()
        if "closed_at" in record:      # close won: the ack is 409 incident_closed, the other close a no-op
            self.assertEqual(sorted((s, b.get("changed", b.get("error", {}).get("code"))) for s, b in results),
                             [(200, False), (200, True), (409, "incident_closed")])
        else:                          # acknowledge won: both closes are stale
            self.assertEqual(sorted(s for s, _ in results), [200, 409, 409])

    def test_failure_before_the_replace_leaves_the_record_and_no_audit(self):
        data = self.disk.read_bytes()
        with patch.object(operator_actions.os, "replace", side_effect=OSError(28, "No space")):
            status, body = self.do_close()
        self.assertEqual((status, body["error"]["code"]), (503, "state_unavailable"))
        self.assertEqual(self.disk.read_bytes(), data)
        self.assertEqual(self.audit_lines(), [])

    def test_directory_sync_failure_and_audit_failure_after_the_commit(self):
        real = operator_actions.fsync_directory
        with patch.object(operator_actions, "fsync_directory",
                          side_effect=lambda d: (_ for _ in ()).throw(OSError(5, "I/O")) if Path(d) == self.open_dir else real(d)):
            status, body = self.do_close()
        self.assertEqual((status, body["commit"], body["audit"]), (200, "uncertain", "recorded"))
        (self.alerts / "audit" / "operator-actions.jsonl").unlink()
        (self.alerts / "audit").rmdir()
        (self.alerts / "audit").write_text("not a directory")
        status, body = self.do_close(fx.INCIDENT_CRON, reason="secret-free reason")
        self.assertEqual((status, body["changed"], body["audit"]), (200, True, "incomplete"))
        self.assertIn("ERROR: audit record for close", self.stderr)
        self.assertNotIn("secret-free reason", self.stderr)    # reasons stay out of diagnostics


class CloseRequestTests(unittest.TestCase):

    def parse(self, body, content_type="application/json"):
        return operator_actions.parse_close(content_type, json.dumps(body).encode()
                                            if not isinstance(body, bytes) else body)

    def test_accepted_and_normalized(self):
        rev = "0123456789abcdef"
        cases = {
            "disk replaced": "disk replaced",
            "  Disk  Replaced  ": "Disk  Replaced",                  # trim only; case and inner spaces kept
            "e\u0301t\u00e9": "e\u0301t\u00e9",                    # Unicode form kept (no NFC)
            "\U0001F600" * 160: "\U0001F600" * 160,                  # 160 astral code points
            "x" * 160: "x" * 160,
            "  " + "y" * 160 + "  ": "y" * 160,                      # counted after trimming
        }
        for reason, stored in cases.items():
            with self.subTest(reason=reason[:12]):
                self.assertEqual(self.parse({"revision": rev, "reason": reason}), ((rev, stored), None))

    def test_refused(self):
        rev = "0123456789abcdef"
        bad_reasons = ["", "   ", "x" * 161, "line\nbreak", "tab\there", "nul\x00", "zero\u200bwidth",
                       "line\u2028sep", "para\u2029sep", "no\u00a0break", "private\ue000use",
                       "\ud800 lone surrogate", 42, None, ["list"]]
        for reason in bad_reasons:
            with self.subTest(reason=repr(reason)[:20]):
                _, refusal = self.parse({"revision": rev, "reason": reason})
                self.assertEqual((refusal[0], refusal[1]["error"]["code"]), (400, "invalid_request"))
        for body in ({"revision": rev}, {"reason": "x"}, {"revision": rev, "reason": "x", "uid": 0},
                     b'{"revision": "0123456789abcdef", "reason": "a", "reason": "b"}',
                     {"revision": "0123456789ABCDEF", "reason": "x"}):
            with self.subTest(body=str(body)[:30]):
                _, refusal = self.parse(body)
                self.assertEqual(refusal[0], 400)
        self.assertEqual(self.parse({"revision": rev, "reason": "x"}, "text/plain")[1][0], 415)


class RequestBodyTests(unittest.TestCase):

    def parse(self, content_type, body):
        return operator_actions.parse_acknowledge(content_type, body)

    def test_accepted(self):
        for content_type in ("application/json", "application/json; charset=utf-8",
                             "Application/JSON;charset=UTF-8"):
            with self.subTest(content_type):
                self.assertEqual(self.parse(content_type, b'{"revision": "0123456789abcdef"}'),
                                 ("0123456789abcdef", None))

    def test_media_type_refused(self):
        for content_type in (None, "", "text/plain", "application/json; charset=latin-1",
                             "application/x-www-form-urlencoded"):
            with self.subTest(content_type):
                _, refusal = self.parse(content_type, b'{"revision": "0123456789abcdef"}')
                self.assertEqual((refusal[0], refusal[1]["error"]["code"]), (415, "unsupported_media_type"))

    def test_body_refused(self):
        bodies = [b"", b"\xff", b"not json", b"[]", b"{}", b'{"revision": 1}',
                  b'{"revision": "0123456789ABCDEF"}', b'{"revision": "0123456789abcde"}',
                  b'{"revision": "0123456789abcdef0"}',
                  b'{"revision": "0123456789abcdef", "actor": "root"}',
                  # A member given twice is refused, not the last one taken.
                  b'{"revision": "0000000000000000", "revision": "0123456789abcdef"}',
                  b'{"revision": "0123456789abcdef", "revision": "0123456789abcdef"}']
        for body in bodies:
            with self.subTest(body=body):
                _, refusal = self.parse("application/json", body)
                self.assertEqual((refusal[0], refusal[1]["error"]["code"]), (400, "invalid_request"))


if __name__ == "__main__":
    unittest.main()
