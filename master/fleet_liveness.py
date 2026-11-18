#!/usr/bin/env python3
"""InfraGuard Master: fleet liveness, one pass over the whole registry.

Marks each registered Agent online, stale or offline from the age of its
last heartbeat, and records an event when the status changes. Started by
fleet_liveness.sh, which infraguard-fleet-liveness.timer runs every 30 s.

This replaced a Bash loop that started two or three Python processes and
a date(1) for every Agent on every run: fine for three Agents, about
1,000 process starts every 30 seconds for 400. Now one process handles
the fleet, and the registry lock, event log rotation and record format
come from receiver.py, so there is one implementation of each.

The registry lock is taken per Agent, not for the whole pass, so a
heartbeat waits at most for one record, never for the fleet.
"""

import grp
import json
import os
import pwd
import sys
import tempfile
import time
from pathlib import Path
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parent))

import receiver  # noqa: E402  (shared lock, event log and time helpers)

# Age of the last heartbeat, in seconds.
ONLINE_THRESHOLD = 120
STALE_THRESHOLD = 300

SERVICE_ACCOUNT = "infraguard-master"


def liveness_status(last_seen, reference_time):
    """online, stale, offline, or unknown for an unreadable or future time."""
    last_seen_epoch = receiver.parse_message_timestamp(last_seen)

    if last_seen_epoch is None:
        return "unknown"

    age = reference_time - last_seen_epoch

    if age < 0:
        return "unknown"
    if age <= ONLINE_THRESHOLD:
        return "online"
    if age <= STALE_THRESHOLD:
        return "stale"
    return "offline"


def is_agent_record(path):
    """Agent records are named by their UUID; skip temporary files."""
    try:
        return str(UUID(path.name)) == path.name.lower() and path.is_file()
    except ValueError:
        return False


def give_to_service_account(path):
    """Keep files writable by the receiver when an administrator runs this
    as root. The timer already runs as the service account."""
    if os.geteuid() != 0:
        return

    try:
        uid = pwd.getpwnam(SERVICE_ACCOUNT).pw_uid
        gid = grp.getgrnam(SERVICE_ACCOUNT).gr_gid
    except KeyError:
        return

    os.chown(path, uid, gid)


def write_record(agent_file, data):
    """Replace a registry record atomically (same format as receiver.py)."""
    fd, temp_name = tempfile.mkstemp(prefix=".registry-", dir=agent_file.parent)

    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(json.dumps(data, indent=2) + "\n")

        give_to_service_account(temp_name)
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, agent_file)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def evaluate_agent(agent_file, reference_time):
    """Evaluate one Agent under the registry lock; return the change or None."""
    with receiver.registry_lock():
        data = json.loads(agent_file.read_text(encoding="utf-8"))

        previous = data.get("agent_status", "unknown")
        status = liveness_status(data.get("last_seen", ""), reference_time)

        # Nothing changed: leave the record and the journal alone.
        if status == previous:
            return None

        receiver.append_event({
            "event_type": "agent_status_changed",
            "agent_id": agent_file.name,
            "previous_status": previous,
            "new_status": status,
            "timestamp": receiver.utc_now_iso(),
        })
        events_dir = Path(receiver.MASTER_STATE_DIR) / "events"
        give_to_service_account(events_dir)
        give_to_service_account(events_dir / "agent-status.jsonl")

        data["agent_status"] = status
        write_record(agent_file, data)

        return previous, status


def evaluate_fleet(reference_time):
    """Evaluate every Agent; return the number of Agents that failed."""
    registry = receiver.REGISTRY_DIR
    failures = 0

    if not registry.is_dir():
        return 0

    for agent_file in sorted(registry.iterdir()):
        if not is_agent_record(agent_file):
            continue

        agent_id = agent_file.name

        # One bad record or a busy lock must not stop the rest of the fleet.
        try:
            change = evaluate_agent(agent_file, reference_time)
        except TimeoutError:
            print(f"ERROR: Registry lock timeout; skipped {agent_id}", file=sys.stderr)
            failures += 1
            continue
        except (OSError, ValueError, AttributeError) as error:
            print(f"ERROR: Liveness evaluation failed for {agent_id}: {error}", file=sys.stderr)
            failures += 1
            continue

        if change:
            print(f"{agent_id}: {change[0]} -> {change[1]}")

    return failures


def main(argv):
    if len(argv) > 2 or (len(argv) == 2 and not argv[1].isdigit()):
        print("Usage: fleet_liveness.sh [reference-epoch-seconds]", file=sys.stderr)
        return 2

    reference_time = int(argv[1]) if len(argv) == 2 else int(time.time())

    try:
        receiver.REGISTRY_LOCK_TIMEOUT = float(
            os.environ.get("INFRAGUARD_REGISTRY_LOCK_TIMEOUT", "10")
        )
    except ValueError:
        print("ERROR: INFRAGUARD_REGISTRY_LOCK_TIMEOUT must be a number of seconds.", file=sys.stderr)
        return 2

    if not receiver.REGISTRY_DIR.is_dir():
        return 0

    # Read access is enough for flock, so a lock file created by root
    # during a manual run still works for the service account.
    if not receiver.REGISTRY_LOCK_FILE.exists():
        receiver.REGISTRY_LOCK_FILE.touch(mode=0o640)
        give_to_service_account(receiver.REGISTRY_LOCK_FILE)

    # Non-zero exit marks the systemd run as failed, so it shows in
    # "systemctl status" and the journal.
    return 1 if evaluate_fleet(reference_time) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
