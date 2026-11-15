#!/bin/bash

# InfraGuard
# Agent Diagnostic Sender

SEND_DIAGNOSTIC_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

source "$SEND_DIAGNOSTIC_SCRIPT_DIR/../transport/http.sh"
source "$SEND_DIAGNOSTIC_SCRIPT_DIR/diagnostic.sh"

# Deliver an already-created and signed diagnostic result.
send_agent_diagnostic() {

    local endpoint="$1"
    local message
    local rc

    message="$(format_message_json)" || return 1

    if send_message_http "$endpoint" "$message"; then
        return 0
    else
        rc=$?
    fi

    if is_http_delivery_failure "$rc"; then
        return 75
    fi

    echo "ERROR: Unexpected diagnostic transport failure: $rc" >&2
    return 1
}