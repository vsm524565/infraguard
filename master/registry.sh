#!/bin/bash

# InfraGuard
# Master Agent Registry

set -o errexit
set -o nounset
set -o pipefail

# INFRAGUARD_MASTER_STATE_DIR wins (tests, manual runs); otherwise use
# MASTER_STATE_DIR from master.conf, as the receiver does.
MASTER_STATE_DIR="${INFRAGUARD_MASTER_STATE_DIR:-${MASTER_STATE_DIR:-/var/lib/infraguard-master}}"
REGISTRY_DIR="$MASTER_STATE_DIR/registry"

initialize_registry() {

    install -d \
        -o infraguard-master \
        -g infraguard-master \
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

update_agent_status() {

    local agent_id="$1"
    local new_status="$2"

    if ! validate_agent_id "$agent_id"; then
        echo "ERROR: Invalid Agent ID." >&2
        return 1
    fi

    case "$new_status" in
        online|stale|offline|unknown)
            ;;
        *)
            echo "ERROR: Invalid Agent status: $new_status" >&2
            return 1
            ;;
    esac

    local agent_file="$REGISTRY_DIR/$agent_id"

    if [[ ! -f "$agent_file" ]]; then
        echo "ERROR: Agent is not registered: $agent_id" >&2
        return 1
    fi

    python3 - \
        "$agent_file" \
        "$new_status" <<'PY'
import json
import os
import sys
import tempfile
import pwd
import grp

agent_file = sys.argv[1]
new_status = sys.argv[2]

with open(agent_file, encoding="utf-8") as file:
    data = json.load(file)

data["agent_status"] = new_status

directory = os.path.dirname(agent_file)

fd, temp_file = tempfile.mkstemp(
    prefix=".registry-",
    dir=directory,
    text=True,
)

try:
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        json.dump(data, file, indent=2)
        file.write("\n")

    # Only root can hand the file to the service account (manual runs
    # with sudo); the service itself already writes as that account.
    if os.geteuid() == 0:
        master_user = pwd.getpwnam("infraguard-master")
        master_group = grp.getgrnam("infraguard-master")
        os.chown(temp_file, master_user.pw_uid, master_group.gr_gid)

    os.chmod(temp_file, 0o600)

    os.replace(temp_file, agent_file)

finally:
    if os.path.exists(temp_file):
        os.unlink(temp_file)
PY
}
