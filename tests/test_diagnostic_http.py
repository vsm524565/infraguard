
"""HTTP integration tests for authenticated diagnostic ingestion."""

import json
import sys
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import HTTPServer
from pathlib import Path
from unittest.mock import patch

MASTER_DIR = Path(__file__).resolve().parents[1] / "master"
sys.path.insert(0, str(MASTER_DIR))

import receiver
from diagnostic_storage import DiagnosticStorage
import subprocess
from uuid import uuid4

class DiagnosticHTTPTests(unittest.TestCase):
    """Verify the Master HTTP authentication and storage pipeline."""

    def setUp(self):
        import tempfile
        from uuid import uuid4

        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

        self.root = Path(self.temp_dir.name)
        self.agent_id = str(uuid4())

        self.registry = self.root / "registry"
        self.registry.mkdir()

        self.storage = DiagnosticStorage(self.root)

        self.registry_patch = patch.object(
            receiver, "REGISTRY_DIR", self.registry
        )
        self.storage_patch = patch.object(
            receiver, "DIAGNOSTIC_STORAGE", self.storage
        )

        self.registry_patch.start()
        self.storage_patch.start()

        self.addCleanup(self.registry_patch.stop)
        self.addCleanup(self.storage_patch.stop)

        self.server = HTTPServer(
            ("127.0.0.1", 0),
            receiver.InfraGuardHandler,
        )

        self.thread = threading.Thread(
            target=self.server.serve_forever,
            daemon=True,
        )
        self.thread.start()

        self.addCleanup(self.stop_server)

    def stop_server(self):
        """Stop the temporary HTTP server."""
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()

    def post(self, body):
        """Send a JSON request to the local Master receiver."""
        connection = HTTPConnection(
            "127.0.0.1",
            self.server.server_port,
            timeout=5,
        )

        try:
            connection.request(
                "POST",
                "/api/v1/messages",
                body=json.dumps(body),
                headers={"Content-Type": "application/json"},
            )

            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_invalid_json_structure(self):
        """Reject JSON arrays without crashing the receiver."""
        status, response = self.post([])

        self.assertEqual(status, 400)
        self.assertEqual(response["status"], "rejected")

    def test_invalid_json_types(self):
        """Reject non-object JSON inputs without server errors."""
        invalid_inputs = [
            [],
            ["diagnostic_result"],
            "diagnostic_result",
            123,
            True,
        ]

        for body in invalid_inputs:
            with self.subTest(body=body):
                status, response = self.post(body)

                self.assertEqual(status, 400)
                self.assertEqual(response["status"], "rejected")

    def make_signed_message(self):
        """Create a signed diagnostic using an isolated test identity."""
        private_key = self.root / "agent.key"
        public_key = self.root / "agent.pub"

        subprocess.run(
            [
                "openssl", "genpkey",
                "-algorithm", "Ed25519",
                "-out", str(private_key),
            ],
            check=True,
            capture_output=True,
        )

        subprocess.run(
            [
                "openssl", "pkey",
                "-in", str(private_key),
                "-pubout",
                "-out", str(public_key),
            ],
            check=True,
            capture_output=True,
        )

        (self.registry / self.agent_id).write_text(
            json.dumps({
                "agent_id": self.agent_id,
                "public_key": public_key.read_text(),
            }),
            encoding="utf-8",
        )

        # A current timestamp: the receiver rejects messages more than
        # five minutes from its clock.
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        message = {
            "protocol_version": "1",
            "message_type": "diagnostic_result",
            "message_id": str(uuid4()),
            "agent_id": self.agent_id,
            "timestamp": now,
            "payload": {
                "result": {
                    "component": "cpu",
                    "timestamp": now,
                    "status": "OK",
                    "metrics": {
                        "usage_percent": "25",
                    },
                },
            },
        }

        canonical = "|".join([
            "1",
            "diagnostic_result",
            message["message_id"],
            message["agent_id"],
            message["timestamp"],
            "cpu",
            message["timestamp"],
            "OK",
            '"usage_percent":"25"',
        ])

        canonical_file = self.root / "canonical.txt"
        canonical_file.write_text(canonical, encoding="utf-8")

        signature = subprocess.run(
            [
                "openssl", "pkeyutl",
                "-sign",
                "-rawin",
                "-inkey", str(private_key),
                "-in", str(canonical_file),
            ],
            check=True,
            capture_output=True,
        ).stdout

        import base64

        message["authentication"] = {
            "algorithm": "Ed25519",
            "signature": base64.b64encode(signature).decode(),
        }
        return message


    @staticmethod
    def history_lines(agent_dir):
        """All history records of one Agent across its hour files."""
        lines = []
        for path in sorted((agent_dir / "history").glob("*.jsonl")):
            lines.extend(path.read_text(encoding="utf-8").splitlines())
        return lines

    def test_authenticated_diagnostic_persistence(self):
        """Persist a valid authenticated diagnostic received over HTTP."""
        message = self.make_signed_message()

        status, response = self.post(message)

        self.assertEqual(status, 200)
        self.assertEqual(response["status"], "accepted")
        self.assertTrue(response["authenticated"])

        agent_dir = self.root / "diagnostics" / self.agent_id
        latest_path = agent_dir / "latest" / "cpu.json"

        self.assertTrue(latest_path.is_file())
        self.assertTrue(self.history_lines(agent_dir))

        latest = json.loads(latest_path.read_text())

        self.assertEqual(latest["message_id"], message["message_id"])
        self.assertEqual(
            latest["result"]["metrics"]["usage_percent"],
            "25",
        )
        self.assertEqual(
            len(self.history_lines(agent_dir)),
            1,
        )

    def test_tampered_diagnostic_rejected_without_storage(self):
        """Reject modified diagnostics before writing to storage."""
        message = self.make_signed_message()

        # Modify the metric after the message has been signed.
        message["payload"]["result"]["metrics"]["usage_percent"] = "99"

        status, response = self.post(message)

        self.assertEqual(status, 403)
        self.assertEqual(response["status"], "rejected")
        self.assertEqual(
            response["reason"],
            "Invalid message signature.",
        )

        agent_dir = self.root / "diagnostics" / self.agent_id

        self.assertFalse(
            self.history_lines(agent_dir)
        )
        self.assertFalse(
            (agent_dir / "latest" / "cpu.json").exists()
        )

    def test_storage_failure_returns_http_500(self):
        """Do not acknowledge a diagnostic when persistence fails."""
        message = self.make_signed_message()

        with patch.object(
            self.storage,
            "store",
            side_effect=OSError("Simulated disk write failure"),
        ):
            status, response = self.post(message)

        self.assertEqual(status, 500)
        self.assertEqual(response["status"], "error")
        self.assertEqual(
            response["reason"],
            "Diagnostic storage failed.",
        )

        agent_dir = self.root / "diagnostics" / self.agent_id

        self.assertFalse(
            self.history_lines(agent_dir)
        )
        self.assertFalse(
            (agent_dir / "latest" / "cpu.json").exists()
        )

    def test_duplicate_diagnostic_http_delivery(self):
        """Accept repeated delivery without duplicating diagnostic history."""
        message = self.make_signed_message()

        first_status, first_response = self.post(message)
        second_status, second_response = self.post(message)

        self.assertEqual(first_status, 200)
        self.assertEqual(second_status, 200)

        self.assertEqual(first_response["status"], "accepted")
        self.assertEqual(second_response["status"], "accepted")

        agent_dir = self.root / "diagnostics" / self.agent_id
        latest_path = agent_dir / "latest" / "cpu.json"

        history = [
            json.loads(line)
            for line in self.history_lines(agent_dir)
        ]

        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["message_id"], message["message_id"])

        latest = json.loads(latest_path.read_text(encoding="utf-8"))
        self.assertEqual(latest["message_id"], message["message_id"])

    def test_http_retry_repairs_partial_storage_failure(self):
        """Retry a signed diagnostic after the latest snapshot write fails."""
        message = self.make_signed_message()

        original_write_latest = self.storage._write_latest
        attempts = 0

        def fail_first_latest_write(*args, **kwargs):
            nonlocal attempts
            attempts += 1

            if attempts == 1:
                raise OSError("Simulated latest snapshot write failure")

            return original_write_latest(*args, **kwargs)

        with patch.object(
            self.storage,
            "_write_latest",
            side_effect=fail_first_latest_write,
        ):
            first_status, first_response = self.post(message)

            agent_dir = self.root / "diagnostics" / self.agent_id
            latest_path = agent_dir / "latest" / "cpu.json"

            # History was committed, but the latest snapshot failed.
            self.assertEqual(first_status, 500)
            self.assertEqual(first_response["status"], "error")
            self.assertTrue(self.history_lines(agent_dir))
            self.assertFalse(latest_path.exists())

            # Retry the identical authenticated message.
            second_status, second_response = self.post(message)

        self.assertEqual(second_status, 200)
        self.assertEqual(second_response["status"], "accepted")

        self.assertTrue(latest_path.is_file())

        history = [
            json.loads(line)
            for line in self.history_lines(agent_dir)
        ]

        latest = json.loads(
            latest_path.read_text(encoding="utf-8")
        )

        self.assertEqual(len(history), 1)
        self.assertEqual(
            history[0]["message_id"],
            message["message_id"],
        )
        self.assertEqual(
            latest["message_id"],
            message["message_id"],
        )
        self.assertEqual(attempts, 2)

if __name__ == "__main__":
    unittest.main()
