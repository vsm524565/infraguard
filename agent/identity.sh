#!/bin/bash

# InfraGuard
# Agent Identity

AGENT_VERSION="0.3.0"

AGENT_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# Development-time state location.
# Production will eventually use /etc/infraguard.
AGENT_STATE_DIR="${INFRAGUARD_STATE_DIR:-$AGENT_SCRIPT_DIR/state}"
AGENT_CONFIG_FILE="$AGENT_STATE_DIR/agent.conf"

get_agent_id() {

    if [[ ! -f "$AGENT_CONFIG_FILE" ]]; then

        mkdir -p "$AGENT_STATE_DIR"

        if command -v uuidgen >/dev/null 2>&1; then
            AGENT_ID=$(uuidgen)
        else
            AGENT_ID=$(cat /proc/sys/kernel/random/uuid)
        fi

        printf 'AGENT_ID=%s\n' "$AGENT_ID" > "$AGENT_CONFIG_FILE"

        chmod 600 "$AGENT_CONFIG_FILE"
    fi

    # Load only the agent identity configuration.
    source "$AGENT_CONFIG_FILE"

    echo "$AGENT_ID"
}

get_agent_hostname() {
    hostname
}

get_agent_version() {
    echo "$AGENT_VERSION"
}
initialize_agent_identity() {

    AGENT_RUNTIME_ID="$(get_agent_id)"
    AGENT_RUNTIME_HOSTNAME="$(get_agent_hostname)"
    AGENT_RUNTIME_VERSION="$(get_agent_version)"
}
