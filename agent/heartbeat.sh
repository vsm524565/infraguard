#!/bin/bash

# InfraGuard
# Agent Heartbeat

create_agent_heartbeat() {

    local timestamp

    timestamp="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

    create_heartbeat_message \
        "$AGENT_RUNTIME_ID" \
        "$AGENT_RUNTIME_HOSTNAME" \
        "$AGENT_RUNTIME_VERSION" \
        "$timestamp"
}
