#!/bin/bash

# InfraGuard
# Agent Message Signing

set -o errexit
set -o nounset
set -o pipefail

SIGNING_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

AGENT_CONFIG_DIR="${INFRAGUARD_CONFIG_DIR:-/etc/infraguard}"
AGENT_PRIVATE_KEY="$AGENT_CONFIG_DIR/agent.key"

# Sign a canonical InfraGuard message using the Agent's Ed25519 key.
sign_message() (
    local message="$1"
    local message_file
    local signature_file

    if [[ ! -f "$AGENT_PRIVATE_KEY" ]]; then
        echo "ERROR: Agent private key not found." >&2
        return 1
    fi

    message_file="$(mktemp)" || return 1

    signature_file="$(mktemp)" || {
        rm -f -- "$message_file"
        return 1
    }

    trap 'rm -f -- "$message_file" "$signature_file"' EXIT

    if ! printf '%s' "$message" > "$message_file"; then
        echo "ERROR: Failed to prepare signing input." >&2
        return 1
    fi

    if ! openssl pkeyutl \
        -sign \
        -rawin \
        -inkey "$AGENT_PRIVATE_KEY" \
        -in "$message_file" \
        -out "$signature_file"; then

        echo "ERROR: Ed25519 signing failed." >&2
        return 1
    fi

    if [[ ! -s "$signature_file" ]]; then
        echo "ERROR: Empty signature generated." >&2
        return 1
    fi

    if ! base64 -w 0 "$signature_file"; then
        echo "ERROR: Signature encoding failed." >&2
        return 1
    fi

    printf '\n'
)
