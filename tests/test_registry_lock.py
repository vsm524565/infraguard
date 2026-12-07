"""Receiver registry locking, atomic enrollment and enrollment logging tests."""

import errno
import fcntl
import io
import stat
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from http.client import HTTPConnection
from http.server import HTTPServer
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

MASTER_DIR = Path(__file__).resolve().parents[1] / "master"
sys.path.insert(0, str(MASTER_DIR))

import receiver
import operator_view


class ReceiverStateTestCase(unittest.TestCase):
    """Point the receiver at an isolated state directory."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

        self.root = Path(self.temp_dir.name)
        self.registry = self.root / "registry"
        self.registry.mkdir()
        self.lock_file = self.root / "registry.lock"

        for name, value in {
            "MASTER_STATE_DIR": str(self.root),
            "REGISTRY_DIR": self.registry,
            "REGISTRY_LOCK_FILE": self.lock_file,
            "REGISTRY_LOCK_TIMEOUT": 0.3,
        }.items():
            patcher = patch.object(receiver, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write_record(self, agent_id, status="offline"):
        record = {
            "agent_id": agent_id,
            "agent_status": status,
            "last_seen": "2026-11-15T00:00:00Z",
        }
        (self.registry / agent_id).write_text(json.dumps(record) + "\n")

    def read_record(self, agent_id):
        return json.loads((self.registry / agent_id).read_text())

    def hold_lock(self):
        """Take the lock as fleet_liveness.sh would (separate open file)."""
        fd = os.open(self.lock_file, os.O_RDONLY | os.O_CREAT, 0o640)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.addCleanup(os.close, fd)
        return fd


class RegistryLockTests(ReceiverStateTestCase):

    def test_heartbeat_updates_record_when_lock_is_free(self):
        agent_id = str(uuid4())
        self.write_record(agent_id)

        updated, _status, reason = receiver.update_agent_heartbeat(
            {"agent_id": agent_id, "timestamp": "2026-11-15T10:00:00Z"}
        )

        self.assertTrue(updated, reason)
        record = self.read_record(agent_id)
        self.assertEqual(record["agent_status"], "online")
        # last_seen is the Master's receive time; the Agent's own
        # timestamp is kept for the replay check.
        self.assertRegex(record["last_seen"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertEqual(record["last_heartbeat_timestamp"], "2026-11-15T10:00:00Z")
        self.assertTrue(self.lock_file.exists())

    def test_heartbeat_waits_for_lock_and_gives_up_without_writing(self):
        agent_id = str(uuid4())
        self.write_record(agent_id)
        self.hold_lock()

        started = time.monotonic()
        updated, _status, reason = receiver.update_agent_heartbeat(
            {"agent_id": agent_id, "timestamp": "2026-11-15T10:00:00Z"}
        )
        waited = time.monotonic() - started

        self.assertFalse(updated)
        self.assertEqual(reason, "Agent registry is busy.")
        self.assertGreaterEqual(waited, 0.3)
        self.assertEqual(self.read_record(agent_id)["agent_status"], "offline")

    def test_heartbeat_proceeds_once_lock_is_released(self):
        agent_id = str(uuid4())
        self.write_record(agent_id)

        fd = os.open(self.lock_file, os.O_RDONLY | os.O_CREAT, 0o640)
        fcntl.flock(fd, fcntl.LOCK_EX)
        threading.Timer(0.1, os.close, args=(fd,)).start()

        with patch.object(receiver, "REGISTRY_LOCK_TIMEOUT", 2):
            updated, _status, reason = receiver.update_agent_heartbeat(
                {"agent_id": agent_id, "timestamp": "2026-11-15T10:00:00Z"}
            )

        self.assertTrue(updated, reason)
        self.assertEqual(self.read_record(agent_id)["agent_status"], "online")


def enrollment_message(agent_id, hostname="test-agent"):
    return {
        "agent_id": agent_id,
        "payload": {
            "hostname": hostname,
            "agent_version": "0.3.13",
            "public_key": "dGVzdA==",
        },
    }


class AtomicEnrollmentTests(ReceiverStateTestCase):
    """A new registry record appears complete or not at all."""

    def registry_names(self):
        return sorted(path.name for path in self.registry.iterdir())

    def test_record_is_complete_owner_only_and_leaves_no_temporary_file(self):
        agent_id = str(uuid4())

        self.assertEqual(receiver.register_agent(enrollment_message(agent_id)), (True, None))

        record = self.read_record(agent_id)
        self.assertEqual((record["agent_id"], record["hostname"], record["enrollment_status"]),
                         (agent_id, "test-agent", "enrolled"))
        self.assertEqual(stat.S_IMODE(os.stat(self.registry / agent_id).st_mode), 0o600)
        self.assertEqual(os.stat(self.registry / agent_id).st_nlink, 1)
        self.assertEqual(self.registry_names(), [agent_id])

    def test_record_is_owner_only_before_it_is_published(self):
        """No moment where the record is readable by group or others,
        whatever the process umask."""
        agent_id = str(uuid4())
        seen = []
        real_link = os.link

        def check_then_link(source, target):
            seen.append((stat.S_IMODE(os.stat(source).st_mode), os.path.exists(target)))
            return real_link(source, target)

        old_umask = os.umask(0o000)
        try:
            with patch.object(receiver.os, "link", side_effect=check_then_link):
                receiver.register_agent(enrollment_message(agent_id))
        finally:
            os.umask(old_umask)

        # At publication: the temporary file was 0600 and the final name absent.
        self.assertEqual(seen, [(0o600, False)])

    def test_duplicate_enrollment_is_refused_and_record_unchanged(self):
        agent_id = str(uuid4())
        receiver.register_agent(enrollment_message(agent_id, "first"))
        before = (self.registry / agent_id).read_bytes()

        self.assertEqual(receiver.register_agent(enrollment_message(agent_id, "second")),
                         (False, "Agent is already enrolled."))
        self.assertEqual((self.registry / agent_id).read_bytes(), before)
        self.assertEqual(self.registry_names(), [agent_id])

    def test_publication_never_replaces_an_existing_record(self):
        """Even past the existence check (a writer that ignores the lock),
        the link refuses to overwrite."""
        agent_id = str(uuid4())
        self.write_record(agent_id, status="online")
        before = (self.registry / agent_id).read_bytes()

        published = receiver.publish_new_record(self.registry / agent_id, {"agent_id": agent_id})

        self.assertFalse(published)
        self.assertEqual((self.registry / agent_id).read_bytes(), before)
        self.assertEqual(self.registry_names(), [agent_id])

    def test_failed_write_leaves_no_record_and_no_temporary_file(self):
        for step in ("fsync", "link"):
            with self.subTest(failing=step):
                agent_id = str(uuid4())
                failure = OSError(errno.ENOSPC, "No space left on device")
                with patch.object(receiver.os, step, side_effect=failure):
                    result = receiver.register_agent(enrollment_message(agent_id))

                self.assertEqual(result, (False, "Agent registry is busy."))
                self.assertEqual(self.registry_names(), [])

        # And the Agent can enroll once the problem is gone.
        agent_id = str(uuid4())
        self.assertEqual(receiver.register_agent(enrollment_message(agent_id)), (True, None))

    def test_directory_sync_failure_after_publication_is_still_success(self):
        real_fsync = os.fsync

        def fail_on_directory(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(errno.EIO, "Input/output error")
            return real_fsync(fd)

        agent_id = str(uuid4())
        with patch.object(receiver.os, "fsync", side_effect=fail_on_directory):
            self.assertEqual(receiver.register_agent(enrollment_message(agent_id)), (True, None))
        self.assertEqual(self.read_record(agent_id)["agent_id"], agent_id)

    def test_failure_before_publication_keeps_its_outcome_when_cleanup_also_fails(self):
        """ENOSPC at the link, then EIO removing the temporary name: the
        answer is still the original failure, and no record exists."""
        agent_id = str(uuid4())
        output = io.StringIO()
        with patch.object(receiver.os, "link", side_effect=OSError(errno.ENOSPC, "No space left on device")), \
                patch.object(receiver.os, "unlink", side_effect=OSError(errno.EIO, "Input/output error")), \
                redirect_stdout(output):
            result = receiver.register_agent(enrollment_message(agent_id))

        self.assertEqual(result, (False, "Agent registry is busy."))
        self.assertFalse((self.registry / agent_id).exists())
        self.assertIn(f"WARNING: Agent {agent_id} was not enrolled", output.getvalue())

    def test_concurrent_reads_see_the_record_absent_or_complete(self):
        """The operator API reads the registry while Agents enroll. On a
        slow disk the old in-place write showed an empty or partial file
        (a 503). Every read must now be 200 with complete records."""
        real_write = Path.write_text

        def slow_write_text(path, text, *args, **kwargs):
            # A slow disk for an in-place write: the file exists, half full.
            with open(path, "w", *args[:1], **{k: v for k, v in kwargs.items() if k == "encoding"}) as handle:
                handle.write(text[: len(text) // 2])
                handle.flush()
                time.sleep(0.002)
                handle.write(text[len(text) // 2:])

        real_fsync = os.fsync

        def slow_fsync(fd):
            time.sleep(0.002)  # a slow disk for the temporary file
            return real_fsync(fd)

        view = operator_view.OperatorView(self.root)
        stop = threading.Event()
        problems, reads = [], [0]

        def reader():
            while not stop.is_set():
                try:
                    agents = view.agents(limit="500")["agents"]
                except operator_view.ViewError as failure:
                    problems.append(failure.message)
                    continue
                reads[0] += 1
                for agent in agents:
                    if agent["hostname"] != "test-agent":
                        problems.append(f"incomplete record: {agent}")

        thread = threading.Thread(target=reader)
        thread.start()
        try:
            with patch.object(Path, "write_text", slow_write_text), \
                    patch.object(receiver.os, "fsync", side_effect=slow_fsync):
                for _ in range(60):
                    self.assertEqual(receiver.register_agent(enrollment_message(str(uuid4()))),
                                     (True, None))
        finally:
            stop.set()
            thread.join(timeout=10)
        self.assertEqual(real_write, Path.write_text)  # patch undone

        self.assertGreater(reads[0], 0)
        self.assertEqual(problems, [])
        self.assertEqual(len(view.agents(limit="500")["agents"]), 60)
        self.assertFalse([name for name in self.registry_names() if name.startswith(".")])


class EnrollmentLoggingTests(ReceiverStateTestCase):

    def setUp(self):
        super().setUp()
        p = patch.object(receiver.InfraGuardHandler, 'enrollment_is_tls', return_value=True)
        p.start()
        self.addCleanup(p.stop)

        self.token = "secret-enrollment-token-1234567890"
        store = receiver.enrollment_sessions.SessionStore(self.root, self.registry)
        with store.locked(), patch.object(receiver.enrollment_sessions.secrets, "token_hex", return_value=self.token):
            store.create(1, "ubuntu", "existing")

        # Silence the per-request access log line (stderr) in test output.
        quiet = patch.object(
            receiver.InfraGuardHandler, "log_message", lambda *args: None
        )
        quiet.start()
        self.addCleanup(quiet.stop)

        self.server = HTTPServer(("127.0.0.1", 0), receiver.InfraGuardHandler)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def enroll(self, agent_id):
        message = {
            "protocol_version": "1",
            "message_type": "enrollment_request",
            "message_id": str(uuid4()),
            "agent_id": agent_id,
            "timestamp": str(int(time.time())),
            "payload": {
                "hostname": "test-agent",
                "agent_version": "0.3.13",
                "public_key": "UFVCTElDLUtFWS1NQVJLRVI=",
                "enrollment_token": self.token,
            },
        }
        connection = HTTPConnection(*self.server.server_address)
        try:
            connection.request("POST", "/api/v1/enroll", body=json.dumps(message),
                               headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_cleanup_failure_after_publication_is_still_an_enrollment(self):
        """Regression (review of the atomic write): once the link has
        published the record, failing to remove the temporary name must
        not answer "busy". The Agent is enrolled, so the answer is 200 and
        the token is consumed; otherwise the Agent's retry would be
        refused as a duplicate while the token stayed usable."""
        agent_id = str(uuid4())
        real_unlink = os.unlink

        def fail_on_temporary(path, *args, **kwargs):
            if os.path.basename(path).startswith(".enroll-"):
                raise OSError(errno.EIO, "Input/output error")
            return real_unlink(path, *args, **kwargs)

        output = io.StringIO()
        with patch.object(receiver.os, "unlink", side_effect=fail_on_temporary), redirect_stdout(output):
            status, body = self.enroll(agent_id)

        self.assertEqual((status, body), (200, {"status": "enrolled", "agent_id": agent_id}))
        self.assertEqual(json.loads(next((self.root / "enrollment" / "sessions").glob("*.json")).read_text())["state"], "enrolled")
        self.assertEqual(self.read_record(agent_id)["agent_id"], agent_id)

        log = output.getvalue()
        self.assertIn(f"WARNING: Agent {agent_id} was enrolled, but its temporary file .enroll-", log)
        self.assertIn("Input/output error", log)
        self.assertIn(f"agent={agent_id}", log)
        for secret in (self.token, "UFVCTElDLUtFWS1NQVJLRVI=", '"hostname"'):
            self.assertNotIn(secret, log)

        # The leftover temporary file is not an Agent to any reader.
        leftovers = [p.name for p in self.registry.iterdir() if p.name.startswith(".enroll-")]
        self.assertEqual(len(leftovers), 1)
        agents = operator_view.OperatorView(self.root).agents()["agents"]
        self.assertEqual([a["agent_id"] for a in agents], [agent_id])

        # The token is used up: a second request is refused at the token
        # check and changes nothing.
        before = (self.registry / agent_id).read_bytes()
        status, body = self.enroll(agent_id)
        self.assertEqual((status, body["replayed"]), (200, True))
        self.assertEqual((self.registry / agent_id).read_bytes(), before)

    def test_enrollment_never_prints_the_token(self):
        agent_id = str(uuid4())
        message = {
            "protocol_version": "1",
            "message_type": "enrollment_request",
            "message_id": str(uuid4()),
            "agent_id": agent_id,
            "timestamp": str(int(time.time())),
            "payload": {
                "hostname": "test-agent",
                "agent_version": "0.3.1",
                "public_key": "dGVzdA==",
                "enrollment_token": self.token,
            },
        }

        output = io.StringIO()

        with redirect_stdout(output):
            connection = HTTPConnection(*self.server.server_address)
            connection.request(
                "POST",
                "/api/v1/enroll",
                body=json.dumps(message),
                headers={"Content-Type": "application/json"},
            )
            response = connection.getresponse()
            response.read()
            connection.close()

        self.assertEqual(response.status, 200)
        self.assertNotIn(self.token, output.getvalue())
        self.assertIn(f"agent={agent_id}", output.getvalue())


if __name__ == "__main__":
    unittest.main()
