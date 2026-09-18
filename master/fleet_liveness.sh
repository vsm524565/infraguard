#!/bin/bash

# InfraGuard
# Master Fleet Liveness

set -o errexit
set -o nounset
set -o pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

source "$SCRIPT_DIR/registry.sh"
source "$SCRIPT_DIR/events.sh"
source "$SCRIPT_DIR/liveness.sh"

MASTER_STATE_DIR="${INFRAGUARD_MASTER_STATE_DIR:-/var/lib/infraguard-master}"
REGISTRY_DIR="$MASTER_STATE_DIR/registry"

evaluate_registered_agents() {

    local reference_time="${1:-$(date +%s)}"

    if [[ ! -d "$REGISTRY_DIR" ]]; then
        return 0
    fi

    local agent_file
    local agent_id
    local read_agent_state
    local last_seen
    local previous_status
    local status
    local transition_timestamp

    for agent_file in "$REGISTRY_DIR"/*; do

        [[ -f "$agent_file" ]] || continue

        agent_id="$(basename "$agent_file")"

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
        )"

        last_seen="$(printf '%s\n' "$read_agent_state" | sed -n '1p')"
        previous_status="$(printf '%s\n' "$read_agent_state" | sed -n '2p')"

        status="$(evaluate_agent_liveness "$last_seen" "$reference_time")"

        if [[ "$status" != "$previous_status" ]]; then

            transition_timestamp="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

            record_agent_status_transition \
                "$agent_id" \
                "$previous_status" \
                "$status" \
                "$transition_timestamp"
        fi

        update_agent_status "$agent_id" "$status"

        printf '%s %s\n' "$agent_id" "$status"
    done
}

# Run fleet evaluation when executed directly.
evaluate_registered_agents "$@"
