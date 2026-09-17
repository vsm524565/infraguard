#!/bin/bash

# InfraGuard
# Master Message Verification

set -o errexit
set -o nounset
set -o pipefail

MASTER_STATE_DIR="${INFRAGUARD_MASTER_STATE_DIR:-/var/lib/infraguard-master}"
REGISTRY_DIR="$MASTER_STATE_DIR/registry"

verify_message_signature() {

    local agent_id="$1"
    local message="$2"
    local signature="$3"

    local agent_file="$REGISTRY_DIR/$agent_id"

    if [[ ! -f "$agent_file" ]]; then
        echo "ERROR: Agent is not registered." >&2
        return 1
    fi

    local public_key

    public_key="$(
        python3 - "$agent_file" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as file:
    data = json.load(file)

print(data.get("public_key", ""), end="")
PY
    )"

    if [[ -z "$public_key" ]]; then
        echo "ERROR: Agent public key not found." >&2
        return 1
    fi

    local signature_file
    local public_key_file
    local message_file

    signature_file="$(mktemp)"
    public_key_file="$(mktemp)"
    message_file="$(mktemp)"

    trap 'rm -f "$signature_file" "$public_key_file" "$message_file"' RETURN

    printf '%s' "$signature" |
        base64 -d > "$signature_file"

    printf '%s\n' "$public_key" > "$public_key_file"

    printf '%s' "$message" > "$message_file"

    openssl pkeyutl \
        -verify \
        -rawin \
        -pubin \
        -inkey "$public_key_file" \
        -in "$message_file" \
        -sigfile "$signature_file" \
        >/dev/null
}
