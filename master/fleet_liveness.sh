#!/bin/bash

# InfraGuard
# Master Fleet Liveness
#
# Marks each registered Agent online, stale or offline from the age of
# its last heartbeat, and records an event when the status changes.
# Run every 30 seconds by infraguard-fleet-liveness.timer; it can also
# be run by hand.

set -o errexit
set -o nounset
set -o pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

source "$SCRIPT_DIR/registry.sh"
source "$SCRIPT_DIR/events.sh"
source "$SCRIPT_DIR/liveness.sh"

MASTER_STATE_DIR="${INFRAGUARD_MASTER_STATE_DIR:-${MASTER_STATE_DIR:-/var/lib/infraguard-master}}"
REGISTRY_DIR="$MASTER_STATE_DIR/registry"

# Shared with master/receiver.py (fcntl.flock on the same file).
REGISTRY_LOCK_FILE="$MASTER_STATE_DIR/registry.lock"
REGISTRY_LOCK_TIMEOUT="${INFRAGUARD_REGISTRY_LOCK_TIMEOUT:-10}"

# Read, evaluate and update one Agent. The caller holds the registry lock.
evaluate_agent() {

    local agent_id="$1"
    local agent_file="$2"
    local reference_time="$3"

    local read_agent_state
    local last_seen
    local previous_status
    local status
    local transition_timestamp

    read_agent_state="$(
        python3 - "$agent_file" <<'PY'
import json
import sys

try:
    with open(sys.argv[1], encoding="utf-8") as file:
        data = json.load(file)

    print(data.get("last_seen", ""))
    print(data.get("agent_status", "unknown"))

except (OSError, json.JSONDecodeError):
    print("")
    print("unknown")
PY
    )" || return 1

    last_seen="$(printf '%s\n' "$read_agent_state" | sed -n '1p')"
    previous_status="$(printf '%s\n' "$read_agent_state" | sed -n '2p')"

    status="$(evaluate_agent_liveness "$last_seen" "$reference_time")" ||
        return 1

    # Nothing changed: leave the record and the journal alone. With the
    # timer running every 30 s, printing every Agent on every run would
    # add thousands of identical lines a day.
    if [[ "$status" == "$previous_status" ]]; then
        return 0
    fi

    transition_timestamp="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

    record_agent_status_transition \
        "$agent_id" \
        "$previous_status" \
        "$status" \
        "$transition_timestamp" || return 1

    update_agent_status "$agent_id" "$status" || return 1

    printf '%s: %s -> %s\n' "$agent_id" "$previous_status" "$status"
}

evaluate_registered_agents() {

    local reference_time="${1:-$(date +%s)}"
    local agent_file
    local agent_id
    local failures=0

    if [[ ! -d "$REGISTRY_DIR" ]]; then
        return 0
    fi

    # Read access is enough for flock, so a lock file created by root
    # during a manual run still works for the service user.
    if [[ ! -e "$REGISTRY_LOCK_FILE" ]]; then
        touch -- "$REGISTRY_LOCK_FILE"
    fi

    for agent_file in "$REGISTRY_DIR"/*; do

        [[ -f "$agent_file" ]] || continue

        agent_id="$(basename "$agent_file")"

        # Skip anything that is not an Agent record, such as the
        # temporary file the receiver writes before replacing a record.
        validate_agent_id "$agent_id" || continue

        # The receiver rewrites the same record when a heartbeat arrives.
        # Holding the lock from read to write stops a heartbeat landing in
        # between and being overwritten with an old status.
        {
            if ! flock --wait "$REGISTRY_LOCK_TIMEOUT" 9; then
                echo "ERROR: Registry lock timeout; skipped $agent_id" >&2
                failures=$((failures + 1))
                continue
            fi

            # One bad record must not stop the rest of the fleet.
            if ! evaluate_agent "$agent_id" "$agent_file" "$reference_time"; then
                echo "ERROR: Liveness evaluation failed for $agent_id" >&2
                failures=$((failures + 1))
            fi
        } 9< "$REGISTRY_LOCK_FILE"
    done

    # Non-zero exit marks the systemd run as failed, so it shows in
    # "systemctl status" and the journal.
    (( failures == 0 ))
}

# Run fleet evaluation when executed directly.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    evaluate_registered_agents "$@"
fi
