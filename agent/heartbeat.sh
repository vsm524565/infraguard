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
        "$timestamp"

    canonical_message="$(
        canonicalize_heartbeat \
            "$MESSAGE_ID" \
            "$MESSAGE_AGENT_ID" \
            "$MESSAGE_TIMESTAMP" \
            "$AGENT_RUNTIME_HOSTNAME" \
            "$AGENT_RUNTIME_VERSION"
    )"

    signature="$(sign_message "$canonical_message")"

    MESSAGE_SIGNATURE="$signature"
}
