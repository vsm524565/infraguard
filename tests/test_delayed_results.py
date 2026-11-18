"""Delayed diagnostic results (finding 10): protocol 2 sequence numbers.

A sequenced diagnostic is protected against replay by its signed
sequence, so the Master accepts it up to 24 hours late and marks it
delayed. Runs the real receiver over HTTP with real Ed25519 signatures.
"""

import base64
import json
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

import receiver  # noqa: E402
from diagnostic_storage import DiagnosticStorage  # noqa: E402


def iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


class DelayedResultTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.key_dir = tempfile.TemporaryDirectory()
        cls.private_key = Path(cls.key_dir.name) / "agent.key"
        public_key = Path(cls.key_dir.name) / "agent.pub"

        subprocess.run(["openssl", "genpkey", "-algorithm", "Ed25519",
                        "-out", str(cls.private_key)], check=True, capture_output=True)
        subprocess.run(["openssl", "pkey", "-in", str(cls.private_key), "-pubout",
                        "-out", str(public_key)], check=True, capture_output=True)
        cls.public_key = public_key.read_text()

    @classmethod
    def tearDownClass(cls):
        cls.key_dir.cleanup()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.agent_id = str(uuid4())

        registry = self.root / "registry"
        registry.mkdir()
        (registry / self.agent_id).write_text(json.dumps({
            "agent_id": self.agent_id,
            "public_key": self.public_key,
        }))

        self.storage = DiagnosticStorage(self.root)

        for name, value in {"REGISTRY_DIR": registry,
                            "DIAGNOSTIC_STORAGE": self.storage}.items():
            patcher = patch.object(receiver, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.server = HTTPServer(("127.0.0.1", 0), receiver.InfraGuardHandler)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()

        def stop():
            self.server.shutdown()
            thread.join(timeout=5)
            self.server.server_close()

        self.addCleanup(stop)
        self.agent_dir = self.root / "diagnostics" / self.agent_id

    # ------------------------------------------------------------------

    def sign(self, canonical):
        with tempfile.NamedTemporaryFile(dir=self.root) as source:
            source.write(canonical.encode())
            source.flush()
            signature = subprocess.run(
                ["openssl", "pkeyutl", "-sign", "-rawin",
                 "-inkey", str(self.private_key), "-in", source.name],
                check=True, capture_output=True,
            ).stdout

        return base64.b64encode(signature).decode()

    def message(self, sequence, age=0, status="OK", component="cpu",
                protocol="2", message_type="diagnostic_result"):
        """A signed message produced `age` seconds ago."""
        timestamp = iso(time.time() - age)
        message = {
            "protocol_version": protocol,
            "message_type": message_type,
            "message_id": str(uuid4()),
            "agent_id": self.agent_id,
            "timestamp": timestamp,
            "payload": {"result": {"component": component, "timestamp": timestamp,
                                   "status": status, "metrics": {"usage_percent": "25"}}},
        }

        fields = [protocol, message_type, message["message_id"], self.agent_id, timestamp]

        if protocol == "2":
            message["sequence"] = sequence
            fields.append(str(sequence))

        fields += [component, timestamp, status, '"usage_percent":"25"']
        message["authentication"] = {"algorithm": "Ed25519",
                                     "signature": self.sign("|".join(fields))}
        return message

    def post(self, body):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)

        try:
            connection.request("POST", "/api/v1/messages", body=json.dumps(body),
                               headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def history(self):
        lines = []
        for path in sorted((self.agent_dir / "history").glob("*.jsonl")):
            lines += [json.loads(line) for line in path.read_text().splitlines()]
        return lines

    def changes(self):
        lines = []
        for path in sorted((self.agent_dir / "changes").glob("*.jsonl")):
            lines += [json.loads(line) for line in path.read_text().splitlines()]
        return lines

    def latest(self, component="cpu"):
        return json.loads((self.agent_dir / "latest" / f"{component}.json").read_text())

    def stored_sequence(self):
        return int((self.agent_dir / "sequence").read_text())

    # ------------------------------------------------------------------
    # Sequence

    def test_newer_sequence_accepted_and_recorded(self):
        self.assertEqual(self.post(self.message("1000"))[0], 200)
        self.assertEqual(self.post(self.message("1001"))[0], 200)
        self.assertEqual(self.stored_sequence(), 1001)
        self.assertNotIn("delivery", self.latest())

    def test_equal_or_older_sequence_rejected(self):
        self.assertEqual(self.post(self.message("1000"))[0], 200)

        for sequence in ("1000", "999"):
            with self.subTest(sequence=sequence):
                status, response = self.post(self.message(sequence))
                self.assertEqual(status, 409)
                self.assertEqual(response["status"], "rejected")

        self.assertEqual(len(self.history()), 1)
        self.assertEqual(self.stored_sequence(), 1000)

    def test_retry_of_a_stored_message_is_a_duplicate(self):
        first = self.message("1000")
        self.assertEqual(self.post(first)[0], 200)
        self.assertEqual(self.post(self.message("1001"))[0], 200)

        # The reply to the first attempt was lost; the Agent resends it.
        self.assertEqual(self.post(first)[0], 200)
        self.assertEqual(len(self.history()), 2)

    def test_changed_sequence_breaks_the_signature(self):
        message = self.message("1000")
        message["sequence"] = "999999"

        self.assertEqual(self.post(message)[0], 403)

    def test_protocol_1_message_cannot_be_relabelled_as_2(self):
        message = self.message(None, protocol="1", age=600)
        message["protocol_version"] = "2"
        message["sequence"] = "1000"

        self.assertEqual(self.post(message)[0], 403)

    def test_invalid_sequence_rejected_before_signature(self):
        for value in (None, "", "0", "0123", "12a", " 12", 12,
                      "9" * 20, str(2**63)):
            with self.subTest(value=value):
                message = self.message("1000")
                message["sequence"] = value
                status, response = self.post(message)
                self.assertEqual(status, 400)
                self.assertIn("sequence", response["reason"])

    def test_protocol_2_heartbeat_rejected(self):
        message = self.message("1000", message_type="heartbeat")
        self.assertEqual(self.post(message), (400, {
            "status": "rejected", "reason": "Unsupported protocol version."}))

    def test_protocol_1_unchanged(self):
        self.assertEqual(self.post(self.message("5000"))[0], 200)

        # Older Agents, or an Agent rolled back, keep working.
        self.assertEqual(self.post(self.message(None, protocol="1"))[0], 200)
        self.assertEqual(self.stored_sequence(), 5000)

        # And keep the 5-minute window.
        self.assertEqual(self.post(self.message(None, protocol="1", age=400))[0], 400)

    def test_damaged_sequence_file_is_a_storage_error(self):
        self.assertEqual(self.post(self.message("1000"))[0], 200)
        (self.agent_dir / "sequence").write_text("garbage\n")

        self.assertEqual(self.post(self.message("1001"))[0], 500)

    # ------------------------------------------------------------------
    # Age

    def test_age_window(self):
        cases = [
            ("4 minutes old", 240, 200, False),
            ("2 hours old", 7200, 200, True),
            ("23 h 59 min old", 86340, 200, True),
            ("25 hours old", 90000, 400, None),
            ("6 minutes in the future", -360, 400, None),
        ]

        for sequence, (label, age, expected, delayed) in enumerate(cases, start=1000):
            with self.subTest(label):
                message = self.message(str(sequence), age=age, component="disk")
                self.assertEqual(self.post(message)[0], expected)

                if expected == 200:
                    stored = [h for h in self.history()
                              if h["message_id"] == message["message_id"]][0]
                    self.assertEqual(stored.get("delivery") == "delayed", delayed)

    def test_kept_results_sent_before_new_ones_record_changes(self):
        """Master down for 50 minutes: the disk went CRITICAL and back to
        OK meanwhile. The Agent sends the last result before the outage,
        then the kept ones oldest first, then the new cycle."""
        before = self.message("100", age=3600, status="OK", component="disk")
        self.assertEqual(self.post(before)[0], 200)

        critical = self.message("200", age=2400, status="CRITICAL", component="disk")
        recovered = self.message("300", age=1200, status="OK", component="disk")
        live = self.message("400", age=0, status="OK", component="disk")

        for message in (critical, recovered, live):
            self.assertEqual(self.post(message)[0], 200)

        changes = [(c["previous_status"], c["new_status"], c["timestamp"], c.get("delivery"))
                   for c in self.changes()]
        self.assertEqual(changes, [
            ("OK", "CRITICAL", critical["timestamp"], "delayed"),
            ("CRITICAL", "OK", recovered["timestamp"], "delayed"),
        ])
        self.assertEqual(self.latest("disk")["message_id"], live["message_id"])
        self.assertNotIn("delivery", self.latest("disk"))

    def test_delayed_change_is_labelled_and_keeps_its_time(self):
        before = self.message("100", age=7200, status="OK", component="disk")
        critical = self.message("200", age=3600, status="CRITICAL", component="disk")

        for message in (before, critical):
            self.assertEqual(self.post(message)[0], 200)

        [change] = self.changes()
        self.assertEqual(change["delivery"], "delayed")
        self.assertEqual(change["timestamp"], critical["timestamp"])
        self.assertNotEqual(change["recorded_at"], change["timestamp"])

        latest = self.latest("disk")
        self.assertEqual(latest["delivery"], "delayed")
        self.assertIn("stored_at", latest)

    def test_late_result_older_than_latest_leaves_latest_alone(self):
        live = self.message("100", age=0, status="OK", component="disk")
        self.assertEqual(self.post(live)[0], 200)

        # Higher sequence but produced earlier (Agent clock stepped back).
        late = self.message("200", age=3600, status="CRITICAL", component="disk")
        self.assertEqual(self.post(late)[0], 200)

        self.assertEqual(self.latest("disk")["message_id"], live["message_id"])
        self.assertEqual(self.changes(), [])
        self.assertEqual(len(self.history()), 2)


if __name__ == "__main__":
    unittest.main()
