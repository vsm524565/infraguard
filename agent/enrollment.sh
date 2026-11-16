#!/bin/bash

# InfraGuard
# Agent Enrollment

set -o errexit
set -o nounset
set -o pipefail

ENROLLMENT_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

source "$ENROLLMENT_SCRIPT_DIR/identity.sh"
source "$ENROLLMENT_SCRIPT_DIR/../protocol/messages.sh"

AGENT_CONFIG_DIR="${INFRAGUARD_CONFIG_DIR:-/etc/infraguard}"

AGENT_PUBLIC_KEY="$AGENT_CONFIG_DIR/agent.pub"

create_agent_enrollment_request() {

    local enrollment_token="$1"
    local timestamp="$2"

    initialize_agent_identity

    if [[ ! -f "$AGENT_PUBLIC_KEY" ]]; then
        echo "ERROR: Agent public key not found." >&2
        return 1
    fi

    local public_key

    public_key="$(cat "$AGENT_PUBLIC_KEY")"

    create_enrollment_request_message \
        "$AGENT_RUNTIME_ID" \
        "$AGENT_RUNTIME_HOSTNAME" \
        "$AGENT_RUNTIME_VERSION" \
        "$public_key" \
        "$enrollment_token" \
        "$timestamp"
}

format_agent_enrollment_request() {

    create_agent_enrollment_request "$1" "$2"

    format_message_json
}
