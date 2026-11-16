
"""Persistent diagnostic storage for authenticated InfraGuard Agents."""

import json
import os
import tempfile
from pathlib import Path


class DiagnosticStorage:
    """Manage per-Agent diagnostic snapshots and bounded history."""

    def __init__(self, state_dir, max_history_records=1000):
        self.root = Path(state_dir) / "diagnostics"
        self.max_history_records = max_history_records

    def store(self, agent_id, message):
        """Persist an authenticated diagnostic result for one Agent."""
        import uuid

        try:
            if str(uuid.UUID(agent_id)) != agent_id.lower():
                raise ValueError("Invalid Agent ID.")
        except (ValueError, TypeError, AttributeError):
            raise ValueError("Invalid Agent ID.")
        # Ensure the authenticated Agent matches the stored message identity.
        if message.get("agent_id") != agent_id:
            raise ValueError("Agent identity mismatch.")
        result = message["payload"]["result"]
        component = result["component"]

        allowed_components = {
            "cpu",
            "memory",
            "disk",
            "processes",
            "services",
            "network",
            "connectivity",
            "ports",
        }

        if component not in allowed_components:
            raise ValueError("Unsupported diagnostic component.")

        agent_dir = self.root / agent_id
        latest_dir = agent_dir / "latest"

        latest_dir.mkdir(parents=True, exist_ok=True, mode=0o750)

        snapshot = {
            "agent_id": agent_id,
            "message_id": message["message_id"],
            "received_at": message["timestamp"],
            "result": result,
        }

        history_path = agent_dir / "history.jsonl"
        latest_path = latest_dir / f"{component}.json"

        # Check whether this message was already persisted.
        if history_path.exists():
            with history_path.open(encoding="utf-8") as file:
                records = [json.loads(line) for line in file]

            for record in records:


                    if record["message_id"] == message["message_id"]:
                        # Determine the newest persisted diagnostic
                        # for this component before repairing its snapshot.
                        component_records = [
                            item
                            for item in records
                            if item["result"]["component"] == component
                        ]

                        if component_records:
                            newest = component_records[-1]

                            if newest["message_id"] == message["message_id"]:
                                self._write_latest(latest_path, snapshot)

                        return


        # Persist history before updating the latest snapshot.
        self._append_history(history_path, snapshot)
        self._write_latest(latest_path, snapshot)

    def _write_latest(self, destination, snapshot):
        """Atomically replace the latest component snapshot."""
        fd, temp_path = tempfile.mkstemp(
            prefix=".diagnostic-",
            dir=destination.parent,
            text=True,
        )

        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(snapshot, file, separators=(",", ":"))
                file.write("\n")

            os.chmod(temp_path, 0o640)
            os.replace(temp_path, destination)
        finally:
            if os.path.exists(temp_path):
                os.unlink(temp_path)

    def _append_history(self, destination, snapshot):
        """Append a diagnostic record and enforce the history limit."""
        records = []

        if destination.exists():
            with destination.open(encoding="utf-8") as file:
                records = file.readlines()

        records.append(json.dumps(snapshot, separators=(",", ":")) + "\n")
        records = records[-self.max_history_records:]

        fd, temp_path = tempfile.mkstemp(
            prefix=".history-",
            dir=destination.parent,
            text=True,
        )

        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                file.writelines(records)

            os.chmod(temp_path, 0o640)
            os.replace(temp_path, destination)
        finally:
            if os.path.exists(temp_path):
                os.unlink(temp_path)
