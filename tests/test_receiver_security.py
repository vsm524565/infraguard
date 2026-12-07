"""Master receiver hardening: request size, slow clients, replay, tokens."""

import base64
import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import HTTPServer
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

MASTER_DIR = Path(__file__).resolve().parents[1] / "master"
sys.path.insert(0, str(MASTER_DIR))

import receiver
from diagnostic_storage import DiagnosticStorage


def utc_iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


class ReceiverTestCase(unittest.TestCase):
    """A real receiver on a random local port with isolated state."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.registry = self.root / "registry"
        self.registry.mkdir()

        for name, value in {
            "MASTER_STATE_DIR": str(self.root),
            "REGISTRY_DIR": self.registry,
            "REGISTRY_LOCK_FILE": self.root / "registry.lock",
            "DIAGNOSTIC_STORAGE": DiagnosticStorage(self.root),
        }.items():
            patcher = patch.object(receiver, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        quiet = patch.object(
            receiver.InfraGuardHandler, "log_message", lambda *args: None
        )
        quiet.start()
        self.addCleanup(quiet.stop)

        self.server = HTTPServer(("127.0.0.1", 0), receiver.InfraGuardHandler)
        # A slow-client test makes the handler raise a timeout; keep the
        # default traceback out of the test output.
        self.server.handle_error = lambda *args: None
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

        self.agent_id = str(uuid4())
        self.private_key = self.root / "agent.key"
        public_key = self.root / "agent.pub"
        subprocess.run(
            ["openssl", "genpkey", "-algorithm", "Ed25519", "-out", str(self.private_key)],
            check=True, capture_output=True,
        )
        subprocess.run(
            ["openssl", "pkey", "-in", str(self.private_key), "-pubout", "-out", str(public_key)],
            check=True, capture_output=True,
        )
        self.public_key = public_key.read_text()

    def register(self, **extra):
        record = {
            "agent_id": self.agent_id,
            "public_key": self.public_key,
            "agent_status": "online",
            "last_seen": "2026-11-17T00:00:00Z",
        }
        record.update(extra)
        (self.registry / self.agent_id).write_text(json.dumps(record))

    def record(self):
        return json.loads((self.registry / self.agent_id).read_text())

    def sign(self, canonical):
        path = self.root / "canonical.txt"
        path.write_text(canonical, encoding="utf-8")
        signature = subprocess.run(
            ["openssl", "pkeyutl", "-sign", "-rawin",
             "-inkey", str(self.private_key), "-in", str(path)],
            check=True, capture_output=True,
        ).stdout
        return base64.b64encode(signature).decode()

    def heartbeat(self, timestamp, hostname="test-agent", version="0.3.6"):
        message = {
            "protocol_version": "1",
            "message_type": "heartbeat",
            "message_id": str(uuid4()),
            "agent_id": self.agent_id,
            "timestamp": timestamp,
            "payload": {"hostname": hostname, "agent_version": version},
        }
        canonical = "|".join([
            "1", "heartbeat", message["message_id"], self.agent_id,
            timestamp, hostname, version,
        ])
        message["authentication"] = {
            "algorithm": "Ed25519",
            "signature": self.sign(canonical),
        }
        return message

    def post(self, path, body):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            connection.request(
                "POST", path, body=json.dumps(body),
                headers={"Content-Type": "application/json"},
            )
            response = connection.getresponse()
            return response.status, json.loads(response.read() or b"{}")
        finally:
            connection.close()

    def raw_request(self, data, wait=5):
        """Send raw bytes and return the first response line."""
        with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=wait) as sock:
            sock.sendall(data)
            try:
                return sock.recv(200).split(b"\r\n", 1)[0].decode()
            except socket.timeout:
                return "no response"


class RequestSizeTests(ReceiverTestCase):

    def test_oversized_body_is_refused_without_reading_it(self):
        """A huge Content-Length gets 413 straight away."""
        started = time.monotonic()
        line = self.raw_request(
            b"POST /api/v1/messages HTTP/1.1\r\n"
            b"Host: x\r\nContent-Type: application/json\r\n"
            b"Content-Length: 1073741824\r\n\r\n{}"
        )
        self.assertIn("413", line)
        self.assertLess(time.monotonic() - started, 3)

    def test_negative_length_is_rejected(self):
        line = self.raw_request(
            b"POST /api/v1/messages HTTP/1.1\r\nHost: x\r\n"
            b"Content-Length: -5\r\n\r\n"
        )
        self.assertIn("400", line)

    def test_receiver_sets_a_request_timeout(self):
        """Without a socket timeout one stalled client blocks every Agent."""
        self.assertEqual(receiver.InfraGuardHandler.timeout, receiver.REQUEST_TIMEOUT)
        self.assertLessEqual(receiver.REQUEST_TIMEOUT, 30)

    def test_slow_client_does_not_block_others(self):
        """A client that never finishes its body is cut off by a timeout."""
        with patch.object(receiver.InfraGuardHandler, "timeout", 1):
            slow = socket.create_connection(("127.0.0.1", self.server.server_port))
            self.addCleanup(slow.close)
            slow.sendall(
                b"POST /api/v1/messages HTTP/1.1\r\nHost: x\r\n"
                b"Content-Length: 100\r\n\r\n{\"a\":"
            )
            time.sleep(0.2)

            started = time.monotonic()
            status, _ = self.post("/api/v1/messages", [])

        self.assertEqual(status, 400)
        self.assertLess(time.monotonic() - started, 5)


class ReplayTests(ReceiverTestCase):

    def test_current_heartbeat_is_accepted(self):
        self.register()
        status, response = self.post("/api/v1/messages", self.heartbeat(utc_iso(time.time())))
        self.assertEqual(status, 200, response)

    def test_old_heartbeat_is_rejected(self):
        self.register()
        status, response = self.post(
            "/api/v1/messages", self.heartbeat(utc_iso(time.time() - 600))
        )
        self.assertEqual(status, 400)
        self.assertIn("timestamp", response["reason"])
        self.assertEqual(self.record()["last_seen"], "2026-11-17T00:00:00Z")

    def test_future_heartbeat_is_rejected(self):
        self.register()
        status, _ = self.post(
            "/api/v1/messages", self.heartbeat(utc_iso(time.time() + 600))
        )
        self.assertEqual(status, 400)

    def test_malformed_timestamp_is_rejected(self):
        self.register()
        status, _ = self.post("/api/v1/messages", self.heartbeat("yesterday"))
        self.assertEqual(status, 400)

    def test_replayed_heartbeat_is_rejected(self):
        """The same signed heartbeat sent twice cannot refresh last_seen."""
        self.register()
        message = self.heartbeat(utc_iso(time.time()))

        first, _ = self.post("/api/v1/messages", message)
        last_seen = self.record()["last_seen"]
        time.sleep(1.1)
        second, response = self.post("/api/v1/messages", message)

        self.assertEqual(first, 200)
        self.assertEqual(second, 409)
        self.assertIn("replay", response["reason"].lower())
        self.assertEqual(self.record()["last_seen"], last_seen)

    def test_older_heartbeat_after_newer_is_rejected(self):
        self.register()
        now = time.time()
        newer = self.heartbeat(utc_iso(now))
        older = self.heartbeat(utc_iso(now - 30))

        self.assertEqual(self.post("/api/v1/messages", newer)[0], 200)
        self.assertEqual(self.post("/api/v1/messages", older)[0], 409)

    def test_last_seen_uses_the_master_clock(self):
        """An Agent clock a few minutes behind must not look stale."""
        self.register()
        before = time.time()
        status, _ = self.post(
            "/api/v1/messages", self.heartbeat(utc_iso(before - 200))
        )
        self.assertEqual(status, 200)

        last_seen = time.mktime(
            time.strptime(self.record()["last_seen"], "%Y-%m-%dT%H:%M:%SZ")
        ) - time.timezone
        self.assertGreaterEqual(last_seen, int(before) - 1)


class AgentDetailsTests(ReceiverTestCase):
    """Finding 24: the registry must follow the Agent's version and name."""

    def events(self):
        path = self.root / "events" / "agent-status.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def test_upgrade_updates_version_and_records_it(self):
        self.register(agent_version="0.3.0", hostname="test-agent")

        status, _ = self.post(
            "/api/v1/messages", self.heartbeat(utc_iso(time.time()), version="0.3.7")
        )

        self.assertEqual(status, 200)
        self.assertEqual(self.record()["agent_version"], "0.3.7")
        changes = [e for e in self.events() if e["event_type"] == "agent_details_changed"]
        self.assertEqual(len(changes), 1)
        self.assertEqual(
            changes[0]["changes"],
            {"agent_version": {"previous": "0.3.0", "new": "0.3.7"}},
        )

    def test_hostname_change_is_recorded(self):
        self.register(agent_version="0.3.6", hostname="old-name")

        self.post("/api/v1/messages", self.heartbeat(utc_iso(time.time()), hostname="new-name"))

        self.assertEqual(self.record()["hostname"], "new-name")
        changes = [e for e in self.events() if e["event_type"] == "agent_details_changed"]
        self.assertEqual(changes[0]["changes"], {"hostname": {"previous": "old-name", "new": "new-name"}})

    def test_unchanged_details_record_no_event(self):
        self.register(agent_version="0.3.6", hostname="test-agent")

        self.post("/api/v1/messages", self.heartbeat(utc_iso(time.time())))

        self.assertEqual(
            [e for e in self.events() if e["event_type"] == "agent_details_changed"], []
        )

    def test_implausible_values_are_not_stored(self):
        """A signed heartbeat is still accepted, but junk is not written."""
        self.register(agent_version="0.3.6", hostname="test-agent")

        status, _ = self.post(
            "/api/v1/messages",
            self.heartbeat(utc_iso(time.time()), hostname="x" * 300, version="1\n2"),
        )

        self.assertEqual(status, 200)
        record = self.record()
        self.assertEqual(record["hostname"], "test-agent")
        self.assertEqual(record["agent_version"], "0.3.6")


class EnrollmentTests(ReceiverTestCase):

    def setUp(self):
        super().setUp()
        p = patch.object(receiver.InfraGuardHandler, 'enrollment_is_tls', return_value=True)
        p.start()
        self.addCleanup(p.stop)

    def write_token(self, token="t" * 32):
        store = receiver.enrollment_sessions.SessionStore(self.root, self.registry)
        with store.locked(), patch.object(receiver.enrollment_sessions.secrets, "token_hex", return_value=token):
            store.create(1, "ubuntu", "existing")
        return token

    def enrollment(self, token):
        return {
            "protocol_version": "1",
            "message_type": "enrollment_request",
            "message_id": str(uuid4()),
            "agent_id": self.agent_id,
            "timestamp": str(int(time.time())),
            "payload": {
                "hostname": "test-agent",
                "agent_version": "0.3.6",
                "public_key": self.public_key,
                "enrollment_token": token,
            },
        }

    def test_token_is_compared_in_constant_time(self):
        token = self.write_token()
        with patch.object(receiver.hmac, "compare_digest", wraps=receiver.hmac.compare_digest) as spy:
            status, _ = self.post("/api/v1/enroll", self.enrollment(token))
        self.assertEqual(status, 200)
        self.assertTrue(spy.called)

    def test_wrong_and_non_string_tokens_are_rejected(self):
        self.write_token()
        for bad in ("x" * 32, 12345, None, ["t"], "tötö"):
            with self.subTest(token=bad):
                status, response = self.post("/api/v1/enroll", self.enrollment(bad))
                self.assertEqual(status, 403, response)

    def test_enrollment_stores_iso_times(self):
        token = self.write_token()
        status, _ = self.post("/api/v1/enroll", self.enrollment(token))
        self.assertEqual(status, 200)

        record = self.record()
        for field in ("created_at", "last_seen"):
            with self.subTest(field=field):
                self.assertRegex(record[field], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


if __name__ == "__main__":
    unittest.main()
