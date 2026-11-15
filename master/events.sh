#!/bin/bash

# InfraGuard
# Master Agent Events

set -o errexit
set -o nounset
set -o pipefail

# INFRAGUARD_MASTER_STATE_DIR wins (tests, manual runs); otherwise use
# MASTER_STATE_DIR from master.conf, as the receiver does.
MASTER_STATE_DIR="${INFRAGUARD_MASTER_STATE_DIR:-${MASTER_STATE_DIR:-/var/lib/infraguard-master}}"
EVENTS_DIR="$MASTER_STATE_DIR/events"
STATUS_EVENT_LOG="$EVENTS_DIR/agent-status.jsonl"

initialize_events() {

    if [[ -d "$EVENTS_DIR" ]]; then
        return 0
    fi

    # Only root can create the directory for the service account; the
    # service itself already runs as that account.
    if (( EUID == 0 )); then
        install -d \
            -o infraguard-master \
            -g infraguard-master \
            -m 0750 \
            "$EVENTS_DIR"
    else
        install -d -m 0750 "$EVENTS_DIR"
    fi
}

record_agent_status_transition() {

    local agent_id="$1"
    local previous_status="$2"
    local new_status="$3"
    local timestamp="$4"

    if [[ "$previous_status" == "$new_status" ]]; then
        return 0
    fi

    initialize_events

    python3 - \
        "$STATUS_EVENT_LOG" \
        "$agent_id" \
        "$previous_status" \
        "$new_status" \
        "$timestamp" <<'PY'
import json
import os
import sys
import pwd
import grp

event_log = sys.argv[1]
agent_id = sys.argv[2]
previous_status = sys.argv[3]
new_status = sys.argv[4]
timestamp = sys.argv[5]

event = {
    "event_type": "agent_status_changed",
    "agent_id": agent_id,
    "previous_status": previous_status,
    "new_status": new_status,
    "timestamp": timestamp,
}

with open(event_log, "a", encoding="utf-8") as file:
    json.dump(event, file, separators=(",", ":"))
    file.write("\n")

# Only root can hand the file to the service account (manual runs
# with sudo); the service itself already writes as that account.
if os.geteuid() == 0:
    master_user = pwd.getpwnam("infraguard-master")
    master_group = grp.getgrnam("infraguard-master")
    os.chown(event_log, master_user.pw_uid, master_group.gr_gid)

os.chmod(event_log, 0o640)
PY
}
