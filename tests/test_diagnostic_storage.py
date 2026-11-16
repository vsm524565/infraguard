
"""Unit tests for InfraGuard Master diagnostic storage."""

import json
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from master.diagnostic_storage import DiagnosticStorage


class DiagnosticStorageTests(unittest.TestCase):
    """Verify diagnostic persistence, isolation and retention."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

        self.storage = DiagnosticStorage(
            self.temp_dir.name,
            max_history_records=3,
        )

        self.agent_a = str(uuid4())
        self.agent_b = str(uuid4())

    def make_message(self, agent_id, component="cpu", value="25"):
        """Build a synthetic diagnostic message for storage testing."""
        return {
            "message_id": str(uuid4()),
            "agent_id": agent_id,
            "timestamp": "2026-11-03T00:00:00Z",
            "payload": {
                "result": {
                    "component": component,
                    "timestamp": "2026-11-03T00:00:00Z",
                    "status": "OK",
                    "metrics": {"usage_percent": value},
                }
            },
        }

    def test_latest_snapshot(self):
        """Verify latest diagnostic snapshots are persisted."""
        message = self.make_message(self.agent_a)

        self.storage.store(self.agent_a, message)

        path = (
            Path(self.temp_dir.name)
            / "diagnostics"
            / self.agent_a
            / "latest"
            / "cpu.json"
        )

        self.assertTrue(path.exists())

        snapshot = json.loads(path.read_text())
        self.assertEqual(snapshot["message_id"], message["message_id"])

    def test_agent_isolation(self):
        """Verify diagnostics from different Agents remain isolated."""
        self.storage.store(
            self.agent_a,
            self.make_message(self.agent_a, value="25"),
        )

        self.storage.store(
            self.agent_b,
            self.make_message(self.agent_b, value="80"),
        )

        root = Path(self.temp_dir.name) / "diagnostics"

        a = json.loads(
            (root / self.agent_a / "latest" / "cpu.json").read_text()
        )

        b = json.loads(
            (root / self.agent_b / "latest" / "cpu.json").read_text()
        )

        self.assertEqual(a["result"]["metrics"]["usage_percent"], "25")
        self.assertEqual(b["result"]["metrics"]["usage_percent"], "80")

    def test_history_retention(self):
        """Verify history respects the configured record limit."""
        for value in range(5):
            self.storage.store(
                self.agent_a,
                self.make_message(self.agent_a, value=str(value)),
            )

        path = (
            Path(self.temp_dir.name)
            / "diagnostics"
            / self.agent_a
            / "history.jsonl"
        )

        records = path.read_text().splitlines()

        self.assertEqual(len(records), 3)
        self.assertEqual(
            json.loads(records[-1])["result"]["metrics"]["usage_percent"],
            "4",
        )

    def test_invalid_component(self):
        """Reject unsupported diagnostic component names."""
        message = self.make_message(
            self.agent_a,
            component="../registry",
        )

        with self.assertRaises(ValueError):
            self.storage.store(self.agent_a, message)
    def test_duplicate_message(self):
        """Verify repeated message IDs do not duplicate history."""
        message = self.make_message(self.agent_a)

        self.storage.store(self.agent_a, message)
        self.storage.store(self.agent_a, message)

        history_path = (
            Path(self.temp_dir.name)
            / "diagnostics"
            / self.agent_a
            / "history.jsonl"
        )

        records = history_path.read_text().splitlines()

        self.assertEqual(len(records), 1)

    def test_retry_repairs_missing_latest_snapshot(self):
        """Verify retry repairs a missing latest snapshot after write failure."""
        from unittest.mock import patch

        message = self.make_message(self.agent_a)

        # Simulate failure after history has been persisted.
        with patch.object(
            self.storage,
            "_write_latest",
            side_effect=OSError("Simulated disk write failure"),
        ):
            with self.assertRaises(OSError):
                self.storage.store(self.agent_a, message)

        agent_dir = (
            Path(self.temp_dir.name)
            / "diagnostics"
            / self.agent_a
        )

        history_path = agent_dir / "history.jsonl"
        latest_path = agent_dir / "latest" / "cpu.json"

        self.assertTrue(history_path.exists())
        self.assertFalse(latest_path.exists())

        # Retry the exact same diagnostic message.
        self.storage.store(self.agent_a, message)

        self.assertTrue(latest_path.exists())

        snapshot = json.loads(latest_path.read_text())
        self.assertEqual(snapshot["message_id"], message["message_id"])

        # Retry must not duplicate the history record.
        self.assertEqual(len(history_path.read_text().splitlines()), 1)
    def test_agent_identity_mismatch(self):
        """Reject messages assigned to a different Agent."""
        message = self.make_message(self.agent_a)

        with self.assertRaisesRegex(ValueError, "Agent identity mismatch"):
            self.storage.store(self.agent_b, message)

        agent_dir = (
            Path(self.temp_dir.name)
            / "diagnostics"
            / self.agent_b
        )

        self.assertFalse(agent_dir.exists())

    def test_retry_repairs_stale_latest_snapshot(self):
        """Verify retry repairs an outdated latest snapshot."""
        from unittest.mock import patch

        first = self.make_message(self.agent_a, value="25")
        second = self.make_message(self.agent_a, value="80")

        self.storage.store(self.agent_a, first)

        # History succeeds, but the latest snapshot update fails.
        with patch.object(
            self.storage,
            "_write_latest",
            side_effect=OSError("Simulated snapshot failure"),
        ):
            with self.assertRaises(OSError):
                self.storage.store(self.agent_a, second)

        agent_dir = (
            Path(self.temp_dir.name)
            / "diagnostics"
            / self.agent_a
        )

        latest_path = agent_dir / "latest" / "cpu.json"
        history_path = agent_dir / "history.jsonl"

        # The previous snapshot is still present.
        latest = json.loads(latest_path.read_text())
        self.assertEqual(latest["message_id"], first["message_id"])

        # Retry the second message.
        self.storage.store(self.agent_a, second)

        latest = json.loads(latest_path.read_text())
        self.assertEqual(latest["message_id"], second["message_id"])

        # The retry must not duplicate history.
        self.assertEqual(len(history_path.read_text().splitlines()), 2)
    def test_older_retry_preserves_newer_snapshot(self):
        """Verify an older retry cannot replace a newer snapshot."""
        first = self.make_message(self.agent_a, value="25")
        second = self.make_message(self.agent_a, value="80")

        self.storage.store(self.agent_a, first)
        self.storage.store(self.agent_a, second)

        # Simulate a delayed retry of the older diagnostic.
        self.storage.store(self.agent_a, first)

        agent_dir = (
            Path(self.temp_dir.name)
            / "diagnostics"
            / self.agent_a
        )

        latest_path = agent_dir / "latest" / "cpu.json"
        history_path = agent_dir / "history.jsonl"

        latest = json.loads(latest_path.read_text())

        self.assertEqual(
            latest["message_id"],
            second["message_id"],
        )

        self.assertEqual(
            latest["result"]["metrics"]["usage_percent"],
            "80",
        )

        self.assertEqual(
            len(history_path.read_text().splitlines()),
            2,
        )
if __name__ == "__main__":
    unittest.main()
