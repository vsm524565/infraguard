#!/bin/bash

# InfraGuard
# Agent Heartbeat

HEARTBEAT_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HEARTBEAT_SCRIPT_DIR/../protocol/messages.sh"
source "$HEARTBEAT_SCRIPT_DIR/signing.sh"

create_agent_heartbeat() {

    local timestamp
    local canonical_message
    local signature

    timestamp="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
    create_heartbeat_message \
        "$AGENT_RUNTIME_ID" \
        "$AGENT_RUNTIME_HOSTNAME" \
        "$AGENT_RUNTIME_VERSION" \
        "$timestamp" || return 1

    canonical_message="$(
        canonicalize_heartbeat \
            "$MESSAGE_ID" \
            "$MESSAGE_AGENT_ID" \
            "$MESSAGE_TIMESTAMP" \
            "$AGENT_RUNTIME_HOSTNAME" \
            "$AGENT_RUNTIME_VERSION"
    )" || return 1

    signature="$(sign_message "$canonical_message")" || return 1

    [[ -n "$signature" ]] || return 1

    MESSAGE_SIGNATURE="$signature"
}
