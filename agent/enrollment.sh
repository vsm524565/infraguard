#!/bin/bash

# InfraGuard
# Agent Enrollment

set -o errexit
set -o nounset
set -o pipefail

ENROLLMENT_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

source "$ENROLLMENT_SCRIPT_DIR/identity.sh"
source "$ENROLLMENT_SCRIPT_DIR/../protocol/messages.sh"
source "$ENROLLMENT_SCRIPT_DIR/../transport/http.sh"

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

# The enrollment URL on the same origin as the configured message
# endpoint (scheme, host and port unchanged, so the same TLS policy
# applies): .../api/v1/messages -> .../api/v1/enroll.
enrollment_endpoint_from_master_endpoint() {
    local endpoint="$1"

    [[ "$endpoint" =~ ^(https?://[^/?#]+)/api/v1/messages$ ]] || {
        echo "ERROR: Unsupported Master endpoint for enrollment." >&2
        return 1
    }

    printf '%s/api/v1/enroll\n' "${BASH_REMATCH[1]}"
}

# Send an enrollment request through the shared transport (same
# connection policy as every other Agent message). The token reaches
# curl only inside the request body on standard input.
send_agent_enrollment_request() {

    local endpoint="$1"
    local enrollment_token="$2"
    local timestamp="$3"
    local enroll_endpoint
    local message

    enroll_endpoint="$(enrollment_endpoint_from_master_endpoint "$endpoint")" || return 1
    message="$(format_agent_enrollment_request "$enrollment_token" "$timestamp")" || return 1

    send_message_http "$enroll_endpoint" "$message"
}
