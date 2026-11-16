#!/bin/bash

# InfraGuard
# Master Agent Events

set -o errexit
set -o nounset
set -o pipefail

MASTER_STATE_DIR="${INFRAGUARD_MASTER_STATE_DIR:-/var/lib/infraguard-master}"
EVENTS_DIR="$MASTER_STATE_DIR/events"
STATUS_EVENT_LOG="$EVENTS_DIR/agent-status.jsonl"

initialize_events() {

    install -d \
        -o infraguard-master \
        -g infraguard-master \
        -m 0750 \
        "$EVENTS_DIR"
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

master_user = pwd.getpwnam("infraguard-master")
master_group = grp.getgrnam("infraguard-master")

os.chown(
    event_log,
    master_user.pw_uid,
    master_group.gr_gid,
)

os.chmod(event_log, 0o640)
PY
}
