#!/bin/bash

# InfraGuard
# Master Fleet Liveness

set -o errexit
set -o nounset
set -o pipefail

REGISTRY_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$REGISTRY_SCRIPT_DIR/registry.sh"

MASTER_STATE_DIR="${INFRAGUARD_MASTER_STATE_DIR:-/var/lib/infraguard-master}"
REGISTRY_DIR="$MASTER_STATE_DIR/registry"

LIVENESS_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$LIVENESS_SCRIPT_DIR/liveness.sh"


evaluate_registered_agents() {

    local reference_time="${1:-$(date +%s)}"

    if [[ ! -d "$REGISTRY_DIR" ]]; then
        return 0
    fi

    local agent_file
    local agent_id
    local last_seen
    local status

    for agent_file in "$REGISTRY_DIR"/*; do

        [[ -f "$agent_file" ]] || continue

        agent_id="$(basename "$agent_file")"

        last_seen="$(
            python3 - "$agent_file" <<'PY'
import json
import sys

try:
    with open(sys.argv[1], encoding="utf-8") as file:
        data = json.load(file)

    print(data.get("last_seen", ""))

except (OSError, json.JSONDecodeError):
    print("")
PY
        )"

        status="$(evaluate_agent_liveness "$last_seen" "$reference_time")"

        update_agent_status "$agent_id" "$status"

        printf '%s %s\n' "$agent_id" "$status"
    done
}

# Run fleet evaluation when executed directly.
evaluate_registered_agents "$@"
