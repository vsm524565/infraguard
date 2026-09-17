#!/bin/bash

# InfraGuard
# Agent Heartbeat Sender
SEND_HEARTBEAT_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SEND_HEARTBEAT_SCRIPT_DIR/../transport/http.sh"

send_agent_heartbeat() {

    local endpoint="$1"

    create_agent_heartbeat

    local message
    message="$(format_message_json)"

    send_message_http \
        "$endpoint" \
        "$message"
}
