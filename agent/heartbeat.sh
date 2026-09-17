#!/bin/bash

# InfraGuard
# Agent Heartbeat

HEARTBEAT_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HEARTBEAT_SCRIPT_DIR/../protocol/messages.sh"

create_agent_heartbeat() {

    local timestamp

    timestamp="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

    create_heartbeat_message \
        "$AGENT_RUNTIME_ID" \
        "$AGENT_RUNTIME_HOSTNAME" \
        "$AGENT_RUNTIME_VERSION" \
        "$timestamp"
}
