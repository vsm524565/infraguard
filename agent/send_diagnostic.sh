#!/bin/bash

# InfraGuard
# Agent Diagnostic Sender

SEND_DIAGNOSTIC_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

source "$SEND_DIAGNOSTIC_SCRIPT_DIR/../transport/http.sh"
source "$SEND_DIAGNOSTIC_SCRIPT_DIR/diagnostic.sh"

send_agent_diagnostic() {
    local endpoint="$1"
    local message

    # Send the diagnostic message already created and signed
    # by the diagnostic pipeline.
    message="$(format_message_json)"

    send_message_http \
        "$endpoint" \
        "$message"
}
