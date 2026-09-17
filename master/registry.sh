#!/bin/bash

# InfraGuard
# Master Agent Registry

set -o errexit
set -o nounset
set -o pipefail

MASTER_STATE_DIR="${INFRAGUARD_MASTER_STATE_DIR:-/var/lib/infraguard-master}"
REGISTRY_DIR="$MASTER_STATE_DIR/registry"

initialize_registry() {

    install -d \
        -o infragard-master \
        -g infragard-master \
        -m 0750 \
        "$REGISTRY_DIR"
}

validate_agent_id() {

    local agent_id="$1"

    [[ "$agent_id" =~ ^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-5][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$ ]]
}

register_agent() {

    local agent_id="$1"
    local hostname="$2"
    local agent_version="$3"
    local public_key="$4"
    local created_at="$5"

    if ! validate_agent_id "$agent_id"; then
        echo "ERROR: Invalid Agent ID." >&2
        return 1
    fi

    local agent_file="$REGISTRY_DIR/$agent_id"

    if [[ -e "$agent_file" ]]; then
        echo "ERROR: Agent is already registered: $agent_id" >&2
        return 1
    fi

    initialize_registry

    python3 - \
        "$agent_file" \
        "$agent_id" \
        "$hostname" \
        "$agent_version" \
        "$public_key" \
        "$created_at" <<'PY'
import json
import os
import sys

agent_file = sys.argv[1]
agent_id = sys.argv[2]
hostname = sys.argv[3]
agent_version = sys.argv[4]
public_key = sys.argv[5]
created_at = sys.argv[6]

registry_data = {
    "agent_id": agent_id,
    "hostname": hostname,
    "agent_version": agent_version,
    "public_key": public_key,
    "enrollment_status": "enrolled",
    "agent_status": "unknown",
    "created_at": created_at,
    "last_seen": created_at,
}

with open(agent_file, "w", encoding="utf-8") as file:
    json.dump(registry_data, file, indent=2)
    file.write("\n")

os.chown(agent_file, os.getuid(), os.getgid())
os.chmod(agent_file, 0o600)
PY

    printf '%s\n' "$agent_file"
}

find_agent() {

    local agent_id="$1"

    if ! validate_agent_id "$agent_id"; then
        return 1
    fi

    local agent_file="$REGISTRY_DIR/$agent_id"

    [[ -f "$agent_file" ]] || return 1

    cat "$agent_file"
}
