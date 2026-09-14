#!/bin/bash

# InfraGuard
# Agent Heartbeat Sender

send_agent_heartbeat() {

    local endpoint="$1"

    create_agent_heartbeat

    local message
    message="$(format_message_json)"

    send_message_http \
        "$endpoint" \
        "$message"
}
