"""Fleet liveness pass (master/fleet_liveness.py)."""

import calendar
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

MASTER_DIR = Path(__file__).resolve().parents[1] / "master"
sys.path.insert(0, str(MASTER_DIR))

import fleet_liveness  # noqa: E402
import receiver  # noqa: E402

LAST_SEEN = "2026-09-19T08:50:59Z"
BASE = calendar.timegm(time.strptime(LAST_SEEN, "%Y-%m-%dT%H:%M:%SZ"))


class ThresholdTests(unittest.TestCase):
    """Same boundaries as the Bash liveness.sh this replaced."""

    def test_boundaries(self):
        cases = [
            (120, "online"),
            (121, "stale"),
            (300, "stale"),
            (301, "offline"),
            (-1, "unknown"),
        ]
        for offset, expected in cases:
            with self.subTest(offset=offset):
                self.assertEqual(
                    fleet_liveness.liveness_status(LAST_SEEN, BASE + offset),
                    expected,
                )

    def test_unreadable_last_seen_is_unknown(self):
        for value in ("not-a-timestamp", "", None, 1794721819, "1794721819"):
            with self.subTest(value=value):
                self.assertEqual(fleet_liveness.liveness_status(value, BASE), "unknown")


class PassTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.registry = self.root / "registry"
        self.registry.mkdir()

        for name, value in {
            "MASTER_STATE_DIR": str(self.root),
            "REGISTRY_DIR": self.registry,
            "REGISTRY_LOCK_FILE": self.root / "registry.lock",
        }.items():
            patcher = patch.object(receiver, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, agent_id, **fields):
        record = {"agent_id": agent_id, "agent_status": "online", **fields}
        (self.registry / agent_id).write_text(json.dumps(record) + "\n")

    def read(self, agent_id):
        return json.loads((self.registry / agent_id).read_text())

    def test_change_keeps_every_other_field(self):
        agent_id = str(uuid4())
        self.write(agent_id, last_seen=LAST_SEEN, hostname="h", agent_version="0.3.10",
                   public_key="k", last_heartbeat_timestamp=LAST_SEEN)

        self.assertEqual(fleet_liveness.evaluate_fleet(BASE + 600), 0)

        record = self.read(agent_id)
        self.assertEqual(record["agent_status"], "offline")
        for field in ("hostname", "agent_version", "public_key", "last_heartbeat_timestamp"):
            self.assertIn(field, record)
        self.assertEqual(oct((self.registry / agent_id).stat().st_mode & 0o777), "0o600")

    def test_event_goes_through_the_receiver_event_log(self):
        agent_id = str(uuid4())
        self.write(agent_id, last_seen=LAST_SEEN)

        with patch.object(receiver, "rotate_event_log", wraps=receiver.rotate_event_log) as rotate:
            fleet_liveness.evaluate_fleet(BASE + 200)

        rotate.assert_called_once()
        event = json.loads((self.root / "events" / "agent-status.jsonl").read_text())
        self.assertEqual(event["event_type"], "agent_status_changed")
        self.assertEqual((event["previous_status"], event["new_status"]), ("online", "stale"))

    def test_lock_is_taken_per_agent(self):
        for _ in range(3):
            self.write(str(uuid4()), last_seen=LAST_SEEN)

        with patch.object(receiver, "registry_lock", wraps=receiver.registry_lock) as lock:
            fleet_liveness.evaluate_fleet(BASE)

        self.assertEqual(lock.call_count, 3)

    def test_invalid_arguments_and_timeout(self):
        self.assertEqual(fleet_liveness.main(["x", "soon"]), 2)
        self.assertEqual(fleet_liveness.main(["x", "1", "2"]), 2)

        with patch.dict("os.environ", {"INFRAGUARD_REGISTRY_LOCK_TIMEOUT": "ten"}):
            self.assertEqual(fleet_liveness.main(["x"]), 2)


if __name__ == "__main__":
    unittest.main()
