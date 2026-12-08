
"""Unit tests for InfraGuard Master diagnostic storage."""

import calendar
import json
import tempfile
import time
import unittest
from pathlib import Path
from uuid import uuid4

from master.diagnostic_storage import DiagnosticStorage


class DiagnosticStorageTests(unittest.TestCase):
    """Verify diagnostic persistence, isolation and retention."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

        # Fixed Master clock: 2026-11-16 13:30:00 UTC.
        self.now = calendar.timegm((2026, 11, 16, 13, 30, 0))
        self.storage = DiagnosticStorage(
            self.temp_dir.name,
            history_hours=24,
            change_days=7,
            clock=lambda: self.now,
        )

        self.agent_a = str(uuid4())
        self.agent_b = str(uuid4())

    def agent_dir(self, agent_id):
        return Path(self.temp_dir.name) / "diagnostics" / agent_id

    def history_lines(self, agent_id):
        """All history records of one Agent, oldest hour file first."""
        lines = []
        for path in sorted((self.agent_dir(agent_id) / "history").glob("*.jsonl")):
            lines.extend(path.read_text().splitlines())
        return lines

    def change_lines(self, agent_id):
        lines = []
        for path in sorted((self.agent_dir(agent_id) / "changes").glob("*.jsonl")):
            lines.extend(path.read_text().splitlines())
        return lines

    def make_message(self, agent_id, component="cpu", value="25", status="OK"):
        """Build a synthetic diagnostic message for storage testing."""
        return {
            "message_id": str(uuid4()),
            "agent_id": agent_id,
            "timestamp": "2026-11-03T00:00:00Z",
            "payload": {
                "result": {
                    "component": component,
                    "timestamp": "2026-11-03T00:00:00Z",
                    "status": status,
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

    def test_failed_unit_check_changes_are_recorded_at_the_same_service_status(self):
        for count in ("0", "unavailable", "unavailable", "0"):
            message = self.make_message(self.agent_a, component="services", status="CRITICAL")
            message["payload"]["result"]["metrics"] = {
                "service_cron": "STOPPED", "failed_services": count,
            }
            self.storage.store(self.agent_a, message)

        self.assertEqual([json.loads(line)["metrics"]["failed_services"]
                          for line in self.change_lines(self.agent_a)], ["0", "unavailable", "0"])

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

    def test_history_is_written_to_the_current_hour_file(self):
        """Each result goes to a UTC hour file named by the Master clock."""
        self.storage.store(self.agent_a, self.make_message(self.agent_a))

        path = self.agent_dir(self.agent_a) / "history" / "2026-11-16T13.jsonl"
        self.assertTrue(path.exists())
        self.assertEqual(len(path.read_text().splitlines()), 1)

    def test_history_older_than_24_hours_is_deleted(self):
        """Hour files whose hour ended 24 h ago are removed."""
        history = self.agent_dir(self.agent_a) / "history"
        history.mkdir(parents=True)
        expired = history / "2026-11-15T13.jsonl"   # ended 14:00 yesterday
        kept = history / "2026-11-15T14.jsonl"      # ends 15:00 yesterday
        other = history / "notes.txt"
        for path in (expired, kept, other):
            path.write_text("{}\n")

        # A new hour file starts at 14:05 and triggers the expiry.
        self.now = calendar.timegm((2026, 11, 16, 14, 5, 0))
        self.storage.store(self.agent_a, self.make_message(self.agent_a))

        self.assertFalse(expired.exists())
        self.assertTrue(kept.exists())
        self.assertTrue(other.exists())
        self.assertTrue((history / "2026-11-16T14.jsonl").exists())

    def test_legacy_history_file_is_moved_into_hour_files(self):
        """A pre-0.3.4 history.jsonl ages out with the hour files."""
        agent_dir = self.agent_dir(self.agent_a)
        agent_dir.mkdir(parents=True)
        legacy_record = json.dumps({"message_id": "old", "result": {"component": "cpu"}})
        (agent_dir / "history.jsonl").write_text(legacy_record + "\n")

        self.storage.store(self.agent_a, self.make_message(self.agent_a))

        self.assertFalse((agent_dir / "history.jsonl").exists())
        self.assertEqual(len(self.history_lines(self.agent_a)), 2)

    def test_status_change_is_recorded(self):
        """Only results whose status changed go to the change log."""
        for status in ("OK", "OK", "WARNING", "WARNING", "OK"):
            self.storage.store(
                self.agent_a,
                self.make_message(self.agent_a, status=status),
            )

        changes = [json.loads(line) for line in self.change_lines(self.agent_a)]

        self.assertEqual(
            [(c["previous_status"], c["new_status"]) for c in changes],
            [("OK", "WARNING"), ("WARNING", "OK")],
        )
        self.assertEqual(changes[0]["component"], "cpu")
        self.assertEqual(changes[0]["recorded_at"], "2026-11-16T13:30:00Z")
        self.assertIn("usage_percent", changes[0]["metrics"])
        self.assertTrue(
            (self.agent_dir(self.agent_a) / "changes" / "2026-11-16.jsonl").exists()
        )

    def test_first_result_is_not_a_change(self):
        self.storage.store(self.agent_a, self.make_message(self.agent_a))
        self.assertEqual(self.change_lines(self.agent_a), [])

    def test_changes_older_than_7_days_are_deleted(self):
        """Day files whose day ended 7 days ago are removed."""
        changes = self.agent_dir(self.agent_a) / "changes"
        changes.mkdir(parents=True)
        expired = changes / "2026-11-08.jsonl"   # ended 9 Nov 00:00
        kept = changes / "2026-11-09.jsonl"      # ends 10 Nov 00:00
        for path in (expired, kept):
            path.write_text("{}\n")

        self.storage.store(self.agent_a, self.make_message(self.agent_a, status="OK"))
        self.storage.store(self.agent_a, self.make_message(self.agent_a, status="CRITICAL"))

        self.assertFalse(expired.exists())
        self.assertTrue(kept.exists())

    def store_status(self, status):
        self.storage.store(self.agent_a, self.make_message(self.agent_a, status=status))

    def day_lines(self, name):
        path = self.agent_dir(self.agent_a) / "changes" / f"{name}.jsonl"
        return [json.loads(line)["new_status"] for line in path.read_text().splitlines()] if path.exists() else []

    def test_changes_after_a_clock_step_back_go_to_the_newest_day_file(self):
        """The files, read in name order, keep the order records arrived in."""
        self.store_status("OK")
        self.store_status("WARNING")                 # 16 Nov
        self.now += 86400
        self.store_status("OK")                      # 17 Nov
        self.now -= 86400 + 60                       # the Master clock steps back to 16 Nov
        self.store_status("CRITICAL")
        self.assertEqual(self.day_lines("2026-11-16"), ["WARNING"])
        self.assertEqual(self.day_lines("2026-11-17"), ["OK", "CRITICAL"])
        self.assertEqual([json.loads(line)["new_status"] for line in self.change_lines(self.agent_a)],
                         ["WARNING", "OK", "CRITICAL"])

    def test_only_exact_day_names_count_as_newer(self):
        changes = self.agent_dir(self.agent_a) / "changes"
        changes.mkdir(parents=True)
        for name in ("2026-12-1.jsonl", "notes.jsonl", "9999-99-99.jsonl", "2026-11-30-x.jsonl"):
            (changes / name).write_text("{}\n")
        self.store_status("OK")
        self.store_status("CRITICAL")
        self.assertEqual(self.day_lines("2026-11-16"), ["CRITICAL"])

    def test_expiry_after_a_clock_step_back(self):
        """A newer-named file is kept and appended to; expiry still runs
        by the clock when the next new day file is started."""
        changes = self.agent_dir(self.agent_a) / "changes"
        changes.mkdir(parents=True)
        newer, old = changes / "2026-11-20.jsonl", changes / "2026-11-08.jsonl"
        for path in (newer, old):
            path.write_text("{}\n")
        self.store_status("OK")
        self.store_status("CRITICAL")                # clock 16 Nov: goes to 20 Nov, no new file
        self.assertEqual(len(newer.read_text().splitlines()), 2)
        self.assertTrue(old.exists())
        self.now = calendar.timegm((2026, 11, 21, 0, 0, 0))
        self.store_status("OK")                      # a new file (21 Nov): expiry runs
        self.assertTrue((changes / "2026-11-21.jsonl").exists())
        self.assertFalse(old.exists())
        self.assertTrue(newer.exists())

    def test_duplicate_in_previous_hour_is_detected(self):
        """A retry across an hour boundary is not stored twice."""
        message = self.make_message(self.agent_a)
        self.now = calendar.timegm((2026, 11, 16, 13, 59, 50))
        self.storage.store(self.agent_a, message)

        self.now = calendar.timegm((2026, 11, 16, 14, 0, 10))
        self.storage.store(self.agent_a, message)

        self.assertEqual(len(self.history_lines(self.agent_a)), 1)

    def test_clock_component_is_stored(self):
        """Agent 0.3.8 sends a clock result; the Master must accept it."""
        self.storage.store(
            self.agent_a,
            self.make_message(self.agent_a, component="clock", status="WARNING"),
        )

        path = self.agent_dir(self.agent_a) / "latest" / "clock.json"
        self.assertEqual(json.loads(path.read_text())["result"]["status"], "WARNING")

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

        self.assertEqual(len(self.history_lines(self.agent_a)), 1)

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

        latest_path = agent_dir / "latest" / "cpu.json"

        self.assertEqual(len(self.history_lines(self.agent_a)), 1)
        self.assertFalse(latest_path.exists())

        # Retry the exact same diagnostic message.
        self.storage.store(self.agent_a, message)

        self.assertTrue(latest_path.exists())

        snapshot = json.loads(latest_path.read_text())
        self.assertEqual(snapshot["message_id"], message["message_id"])

        # Retry must not duplicate the history record.
        self.assertEqual(len(self.history_lines(self.agent_a)), 1)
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

        # The previous snapshot is still present.
        latest = json.loads(latest_path.read_text())
        self.assertEqual(latest["message_id"], first["message_id"])

        # Retry the second message.
        self.storage.store(self.agent_a, second)

        latest = json.loads(latest_path.read_text())
        self.assertEqual(latest["message_id"], second["message_id"])

        # The retry must not duplicate history.
        self.assertEqual(len(self.history_lines(self.agent_a)), 2)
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

        latest = json.loads(latest_path.read_text())

        self.assertEqual(
            latest["message_id"],
            second["message_id"],
        )

        self.assertEqual(
            latest["result"]["metrics"]["usage_percent"],
            "80",
        )

        self.assertEqual(len(self.history_lines(self.agent_a)), 2)
if __name__ == "__main__":
    unittest.main()
