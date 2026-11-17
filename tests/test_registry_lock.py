"""Receiver registry locking and enrollment logging tests."""

import fcntl
import io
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
            "ENROLLMENT_TOKEN_FILE": self.root / "enrollment" / "token",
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


class EnrollmentLoggingTests(ReceiverStateTestCase):

    def setUp(self):
        super().setUp()

        self.token = "secret-enrollment-token-1234567890"
        now = int(time.time())
        token_file = receiver.ENROLLMENT_TOKEN_FILE
        token_file.parent.mkdir()
        token_file.write_text(
            f"token={self.token}\ncreated_at={now}\n"
            f"expires_at={now + 600}\nconsumed=false\n"
        )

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
        self.assertIn(f"Agent enrolled: {agent_id}", output.getvalue())


if __name__ == "__main__":
    unittest.main()
