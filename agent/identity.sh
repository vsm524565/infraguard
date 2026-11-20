#!/bin/bash

# InfraGuard
# Agent Identity

AGENT_VERSION="0.3.12"

AGENT_CONFIG_DIR="${INFRAGUARD_CONFIG_DIR:-/etc/infraguard}"
AGENT_CONFIG_FILE="$AGENT_CONFIG_DIR/agent.conf"

get_agent_id() {

    if [[ ! -f "$AGENT_CONFIG_FILE" ]]; then

        mkdir -p "$AGENT_CONFIG_DIR"

        if command -v uuidgen >/dev/null 2>&1; then
            local new_agent_id
            new_agent_id="$(uuidgen)"
        else
            local new_agent_id
            new_agent_id="$(cat /proc/sys/kernel/random/uuid)"
        fi

        printf 'AGENT_ID=%s\n' "$new_agent_id" > "$AGENT_CONFIG_FILE"

        chmod 600 "$AGENT_CONFIG_FILE"
    fi

    local agent_id

    agent_id="$(
        awk -F= '
            $1 == "AGENT_ID" {
                print $2
                exit
            }
        ' "$AGENT_CONFIG_FILE"
    )"

    if [[ -z "$agent_id" ]]; then
        echo "ERROR: Invalid Agent identity configuration." >&2
        return 1
    fi

    printf '%s\n' "$agent_id"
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
