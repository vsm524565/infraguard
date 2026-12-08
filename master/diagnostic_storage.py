"""Persistent diagnostic storage for authenticated InfraGuard Agents.

Layout per Agent, under <state_dir>/diagnostics/<agent_id>/:

    latest/<component>.json      newest result of each component
    history/YYYY-MM-DDTHH.jsonl  every result, one file per UTC hour,
                                 kept for `history_hours` (default 24)
    changes/YYYY-MM-DD.jsonl     results whose status differs from the
                                 previous one, or whose item states
                                 differ (services: one state per
                                 monitored service), kept for
                                 `change_days` (default 7). The first
                                 result of a component is recorded when
                                 it is not OK.
    sequence                     highest message sequence stored, for
                                 Agents that number their diagnostics
                                 (protocol 2, Agent 0.3.11 and later)

Files are bucketed and expired by the Master's clock, not the Agent's
timestamp, so a wrong Agent clock cannot keep data forever or have it
deleted early. A change record goes to the newest day file when the
Master clock is behind it (stepped back across midnight), so the change
files, read in name order, always give the order records arrived in: the
alerting engine relies on it. Each message is appended with one write; old files are
deleted only when a new hour or day file is started.
"""

import calendar
import json
import os
import tempfile
import time
import uuid
from pathlib import Path


ALLOWED_COMPONENTS = {
    "cpu",
    "memory",
    "disk",
    "processes",
    "services",
    "network",
    "connectivity",
    "ports",
    "clock",
}

# Components that report several items, each in a metric with this
# prefix (services: service_cron = RUNNING). Alerting keeps one incident
# per item, so a change of any item is recorded even when the
# component's overall status stays the same (Master 0.4.0).
ITEM_PREFIXES = {
    "services": "service_",
    "applications": "app_",
}

HISTORY_FILE_FORMAT = "%Y-%m-%dT%H"
CHANGE_FILE_FORMAT = "%Y-%m-%d"


class SequenceRejected(ValueError):
    """The message sequence is not newer than one already stored."""


class DiagnosticStorage:
    """Manage per-Agent diagnostic snapshots, history and state changes."""

    def __init__(self, state_dir, history_hours=24, change_days=7,
                 clock=time.time):
        self.root = Path(state_dir) / "diagnostics"
        self.history_hours = history_hours
        self.change_days = change_days
        self.clock = clock

    def store(self, agent_id, message, sequence=None, delayed=False):
        """Persist an authenticated diagnostic result for one Agent.

        `sequence` is the message's signed sequence number (protocol 2),
        or None for older Agents. A sequence that is not newer than the
        last one stored is a replay and raises SequenceRejected, unless
        it is a retry of a message already stored. `delayed` marks a
        result the Agent kept while the Master was unreachable.

        Returns "stored" or "duplicate".
        """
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

        if component not in ALLOWED_COMPONENTS:
            raise ValueError("Unsupported diagnostic component.")

        now = self.clock()

        agent_dir = self.root / agent_id
        latest_dir = agent_dir / "latest"
        history_dir = agent_dir / "history"

        latest_dir.mkdir(parents=True, exist_ok=True, mode=0o750)
        history_dir.mkdir(exist_ok=True, mode=0o750)

        self._migrate_legacy_history(agent_dir, history_dir, now)

        snapshot = {
            "agent_id": agent_id,
            "message_id": message["message_id"],
            "received_at": message["timestamp"],
            "result": result,
        }

        if delayed:
            snapshot["delivery"] = "delayed"
            snapshot["stored_at"] = self._iso(now)

        latest_path = latest_dir / f"{component}.json"
        sequence_path = agent_dir / "sequence"

        # A retry (the reply to the first attempt was lost) is answered
        # as a duplicate whatever its sequence.
        if self._handle_duplicate(history_dir, latest_path, snapshot, now):
            return "duplicate"

        if sequence is not None and sequence <= self._read_sequence(sequence_path):
            raise SequenceRejected("Replayed or out-of-order diagnostic.")

        previous = self._read_latest(latest_path)

        # Persist history before updating the latest snapshot.
        self._append_history(history_dir, snapshot, now)

        # A late result older than the current snapshot (not expected:
        # the Agent sends kept results before new ones) goes to history
        # only. Its predecessor is unknown, so no change is recorded,
        # and it must not hide the newer result.
        if previous is None or not self._is_older(snapshot, previous):
            self._record_state_change(agent_dir, previous, snapshot, now)

            self._write_latest(latest_path, snapshot)

        # Written last: if this fails, a retry still has a newer sequence
        # and is caught above as a duplicate, so nothing is stored twice.
        if sequence is not None:
            self._write_sequence(sequence_path, sequence)

        return "stored"

    # ------------------------------------------------------------------
    # Duplicates
    # ------------------------------------------------------------------

    def _recent_history_files(self, history_dir, now):
        """Current and previous hour files: the duplicate-check window."""
        names = {
            time.strftime(HISTORY_FILE_FORMAT, time.gmtime(now)),
            time.strftime(HISTORY_FILE_FORMAT, time.gmtime(now - 3600)),
        }
        return [
            history_dir / f"{name}.jsonl"
            for name in sorted(names)
            if (history_dir / f"{name}.jsonl").exists()
        ]

    def _handle_duplicate(self, history_dir, latest_path, snapshot, now):
        """Return True if this message was already stored.

        A retried message is not stored twice. If it is still the newest
        result of its component, the latest snapshot is rewritten, which
        repairs a snapshot that was lost or left stale after the first
        attempt. Only the last one to two hours are checked, which bounds
        the cost; the Agent does not resend older messages.
        """
        message_id = snapshot["message_id"]
        component = snapshot["result"]["component"]
        found = False
        newest_for_component = None

        for path in self._recent_history_files(history_dir, now):
            with path.open(encoding="utf-8") as file:
                for line in file:
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue

                    if record.get("message_id") == message_id:
                        found = True

                    if record.get("result", {}).get("component") == component:
                        newest_for_component = record.get("message_id")

        if not found:
            return False

        if newest_for_component == message_id:
            self._write_latest(latest_path, snapshot)

        return True

    # ------------------------------------------------------------------
    # History (24 hours)
    # ------------------------------------------------------------------

    def _append_history(self, history_dir, snapshot, now):
        """Append one record to the current hour file."""
        name = time.strftime(HISTORY_FILE_FORMAT, time.gmtime(now))
        path = history_dir / f"{name}.jsonl"
        new_file = not path.exists()

        self._append_line(path, snapshot)

        # Expire old hour files once per hour, when a new file starts.
        if new_file:
            self._expire(
                history_dir,
                HISTORY_FILE_FORMAT,
                now - self.history_hours * 3600,
                bucket_seconds=3600,
            )

    def _migrate_legacy_history(self, agent_dir, history_dir, now):
        """Move a pre-0.3.4 history.jsonl into the current hour file.

        It then ages out with the other hour files instead of being left
        behind. Only done once, when the old file is still present.
        """
        legacy = agent_dir / "history.jsonl"

        if not legacy.is_file():
            return

        name = time.strftime(HISTORY_FILE_FORMAT, time.gmtime(now))
        target = history_dir / f"{name}.jsonl"

        if target.exists():
            with legacy.open(encoding="utf-8") as source, \
                    target.open("a", encoding="utf-8") as destination:
                destination.writelines(source)
            legacy.unlink()
        else:
            os.replace(legacy, target)

        os.chmod(target, 0o640)

    # ------------------------------------------------------------------
    # State changes (7 days)
    # ------------------------------------------------------------------

    @staticmethod
    def _failed_unit_check_unavailable(result):
        metrics = result.get("metrics")
        return (result.get("component") == "services" and isinstance(metrics, dict)
                and metrics.get("failed_services") == "unavailable")

    @staticmethod
    def _items(result):
        """Item states of a component that has items, else None."""
        prefix = ITEM_PREFIXES.get(result.get("component"))

        if prefix is None:
            return None

        metrics = result.get("metrics")

        if not isinstance(metrics, dict):
            return {}

        return {
            name[len(prefix):]: value
            for name, value in metrics.items()
            if name.startswith(prefix) and isinstance(value, str)
        }

    def _record_state_change(self, agent_dir, previous, snapshot, now):
        """Append a record when a component's status or item states change.

        `previous` is None for the first result of a component, which is
        recorded only when it is not OK (a new Agent with a problem).
        """
        previous_result = previous.get("result", {}) if previous else {}
        previous_status = previous_result.get("status")
        new_status = snapshot["result"].get("status")

        previous_items = self._items(previous_result) if previous else None
        new_items = self._items(snapshot["result"])

        if previous is None:
            if new_status == "OK":
                return
        elif (previous_status == new_status and previous_items == new_items
              and self._failed_unit_check_unavailable(previous_result)
              == self._failed_unit_check_unavailable(snapshot["result"])):
            return

        changes_dir = agent_dir / "changes"
        changes_dir.mkdir(exist_ok=True, mode=0o750)

        path = changes_dir / f"{self._change_file_name(changes_dir, now)}.jsonl"
        new_file = not path.exists()

        change = {
            "agent_id": snapshot["agent_id"],
            "component": snapshot["result"]["component"],
            "previous_status": previous_status,
            "new_status": new_status,
            "timestamp": snapshot["result"].get("timestamp"),
            "recorded_at": self._iso(now),
            "message_id": snapshot["message_id"],
            "metrics": snapshot["result"].get("metrics", {}),
        }

        if new_items is not None:
            change["previous_items"] = previous_items or {}
            change["new_items"] = new_items

        if snapshot.get("delivery") == "delayed":
            change["delivery"] = "delayed"

        self._append_line(path, change)

        if new_file:
            self._expire(
                changes_dir,
                CHANGE_FILE_FORMAT,
                now - self.change_days * 86400,
                bucket_seconds=86400,
            )

    @staticmethod
    def _change_file_name(changes_dir, now):
        """Today's UTC date by the Master clock, or the newest existing day
        file when the clock is behind it. Never an older file: a record
        appended to one after a later file has records would be read
        before them. Names that are not exactly the format are ignored."""
        name = time.strftime(CHANGE_FILE_FORMAT, time.gmtime(now))

        for path in changes_dir.glob("*.jsonl"):
            stem = path.name[: -len(".jsonl")]
            try:
                exact = time.strftime(CHANGE_FILE_FORMAT, time.strptime(stem, CHANGE_FILE_FORMAT)) == stem
            except ValueError:
                continue
            if exact and stem > name:   # a fixed-width date: text order is date order
                name = stem

        return name

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _append_line(path, record):
        """Append one JSON line with a single write."""
        line = json.dumps(record, separators=(",", ":")) + "\n"
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o640)

        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)

    @staticmethod
    def _expire(directory, name_format, cutoff, bucket_seconds):
        """Delete bucket files whose whole period ended before `cutoff`.

        Names that do not match the format are left alone.
        """
        suffix = ".jsonl"

        for path in directory.iterdir():
            if not path.name.endswith(suffix):
                continue

            try:
                start = time.strptime(path.name[: -len(suffix)], name_format)
            except ValueError:
                continue

            # File names are UTC, so convert with timegm (not mktime,
            # which would apply the local timezone).
            period_end = calendar.timegm(start) + bucket_seconds

            if period_end <= cutoff:
                path.unlink(missing_ok=True)

    @staticmethod
    def _iso(epoch):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))

    @staticmethod
    def _epoch(value):
        try:
            return calendar.timegm(time.strptime(value, "%Y-%m-%dT%H:%M:%SZ"))
        except (TypeError, ValueError):
            return None

    @classmethod
    def _is_older(cls, snapshot, previous):
        """True if `snapshot` was produced before `previous` (Agent time)."""
        new_time = cls._epoch(snapshot.get("received_at"))
        old_time = cls._epoch(previous.get("received_at"))

        return new_time is not None and old_time is not None and new_time < old_time

    @staticmethod
    def _read_sequence(path):
        """Highest stored sequence, or 0 when none has been stored yet."""
        try:
            text = path.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            return 0

        # A damaged file is a Master fault, not a bad message: fail as a
        # storage error (HTTP 500), so the Agent keeps the result.
        if not text.isdigit():
            raise OSError(f"Damaged sequence file: {path}")

        return int(text)

    @staticmethod
    def _write_sequence(path, sequence):
        """Atomically record the highest stored sequence."""
        fd, temp_path = tempfile.mkstemp(prefix=".sequence-", dir=path.parent)

        try:
            with os.fdopen(fd, "w", encoding="ascii") as file:
                file.write(f"{sequence}\n")

            os.chmod(temp_path, 0o640)
            os.replace(temp_path, path)
        finally:
            if os.path.exists(temp_path):
                os.unlink(temp_path)

    @staticmethod
    def _read_latest(path):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    @staticmethod
    def _write_latest(destination, snapshot):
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
