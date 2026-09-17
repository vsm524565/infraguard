#!/bin/bash

# InfraGuard
# Agent Message Signing

set -o errexit
set -o nounset
set -o pipefail

SIGNING_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

AGENT_CONFIG_DIR="${INFRAGUARD_CONFIG_DIR:-/etc/infraguard}"
AGENT_PRIVATE_KEY="$AGENT_CONFIG_DIR/agent.key"

sign_message() {

    local message="$1"

    if [[ ! -f "$AGENT_PRIVATE_KEY" ]]; then
        echo "ERROR: Agent private key not found." >&2
        return 1
    fi

    local message_file
    local signature_file

    message_file="$(mktemp)"
    signature_file="$(mktemp)"

    trap 'rm -f "$message_file" "$signature_file"' RETURN

    printf '%s' "$message" > "$message_file"

    openssl pkeyutl \
        -sign \
        -rawin \
        -inkey "$AGENT_PRIVATE_KEY" \
        -in "$message_file" \
        -out "$signature_file"

    base64 -w 0 "$signature_file"

    printf '\n'
}
