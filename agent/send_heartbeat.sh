#!/bin/bash

# InfraGuard
# Agent Heartbeat Sender
SEND_HEARTBEAT_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SEND_HEARTBEAT_SCRIPT_DIR/../transport/http.sh"

# Build, sign and deliver an authenticated heartbeat.
send_agent_heartbeat() {

    local endpoint="$1"
    local message
    local rc

    if ! create_agent_heartbeat; then
        echo "ERROR: Heartbeat creation or signing failed." >&2
        return 1
    fi

    message="$(format_message_json)" || return 1

    if send_message_http "$endpoint" "$message"; then
        return 0
    else
        rc=$?
    fi

    if is_http_delivery_failure "$rc"; then
        return 75
    fi

    echo "ERROR: Unexpected heartbeat transport failure: $rc" >&2
    return 1
}
