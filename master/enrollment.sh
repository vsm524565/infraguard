#!/bin/bash

# InfraGuard
# Master Enrollment

set -o errexit
set -o nounset
set -o pipefail

MASTER_ENROLLMENT_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

source "$MASTER_ENROLLMENT_SCRIPT_DIR/registry.sh"

MASTER_STATE_DIR="${INFRAGUARD_MASTER_STATE_DIR:-/var/lib/infraguard-master}"
ENROLLMENT_STATE_DIR="$MASTER_STATE_DIR/enrollment"
ENROLLMENT_TOKEN_FILE="$ENROLLMENT_STATE_DIR/token"

ENROLLMENT_TOKEN_LIFETIME=600
ENROLLMENT_MAX_CLOCK_SKEW=300

initialize_enrollment() {

    install -d \
        -o infraguard-master \
        -g infraguard-master \
        -m 0750 \
        "$ENROLLMENT_STATE_DIR"
}

generate_enrollment_token() {

    initialize_enrollment

    local token
    local created_at
    local expires_at

    token="$(openssl rand -hex 32)"
    created_at="$(date +%s)"
    expires_at=$((created_at + ENROLLMENT_TOKEN_LIFETIME))

    umask 077

    cat > "$ENROLLMENT_TOKEN_FILE" <<EOF_TOKEN
token=$token
created_at=$created_at
expires_at=$expires_at
consumed=false
EOF_TOKEN

    chown infraguard-master:infraguard-master "$ENROLLMENT_TOKEN_FILE"
    chmod 0600 "$ENROLLMENT_TOKEN_FILE"

    printf '%s\n' "$token"
}

read_enrollment_state() {

    if [[ ! -f "$ENROLLMENT_TOKEN_FILE" ]]; then
        echo "ERROR: No enrollment token exists." >&2
        return 1
    fi

    local token
    local created_at
    local expires_at
    local consumed

    token="$(awk -F= '$1 == "token" {print $2; exit}' "$ENROLLMENT_TOKEN_FILE")"
    created_at="$(awk -F= '$1 == "created_at" {print $2; exit}' "$ENROLLMENT_TOKEN_FILE")"
    expires_at="$(awk -F= '$1 == "expires_at" {print $2; exit}' "$ENROLLMENT_TOKEN_FILE")"
    consumed="$(awk -F= '$1 == "consumed" {print $2; exit}' "$ENROLLMENT_TOKEN_FILE")"

    ENROLLMENT_TOKEN="$token"
    ENROLLMENT_CREATED_AT="$created_at"
    ENROLLMENT_EXPIRES_AT="$expires_at"
    ENROLLMENT_CONSUMED="$consumed"
}

validate_enrollment_token() {

    local supplied_token="$1"
    local request_timestamp="$2"

    read_enrollment_state

    if [[ "$ENROLLMENT_CONSUMED" == "true" ]]; then
        echo "ERROR: Enrollment token has already been consumed." >&2
        return 1
    fi

    if [[ "$supplied_token" != "$ENROLLMENT_TOKEN" ]]; then
        echo "ERROR: Invalid enrollment token." >&2
        return 1
    fi

    local current_time
    current_time="$(date +%s)"

    if (( current_time > ENROLLMENT_EXPIRES_AT )); then
        echo "ERROR: Enrollment token has expired." >&2
        return 1
    fi

    if ! [[ "$request_timestamp" =~ ^[0-9]+$ ]]; then
        echo "ERROR: Invalid enrollment timestamp." >&2
        return 1
    fi

    if (( request_timestamp < current_time - ENROLLMENT_MAX_CLOCK_SKEW ||
          request_timestamp > current_time + ENROLLMENT_MAX_CLOCK_SKEW )); then
        echo "ERROR: Enrollment request timestamp is outside allowed clock skew." >&2
        return 1
    fi
}

consume_enrollment_token() {

    read_enrollment_state

    if [[ "$ENROLLMENT_CONSUMED" == "true" ]]; then
        echo "ERROR: Enrollment token has already been consumed." >&2
        return 1
    fi

    sed -i 's/^consumed=false$/consumed=true/' "$ENROLLMENT_TOKEN_FILE"
}
enroll_agent() {

    local agent_id="$1"
    local hostname="$2"
    local agent_version="$3"
    local public_key="$4"
    local enrollment_token="$5"
    local request_timestamp="$6"

    validate_enrollment_token \
        "$enrollment_token" \
        "$request_timestamp"

    if ! validate_agent_id "$agent_id"; then
        echo "ERROR: Invalid Agent ID." >&2
        return 1
    fi

    if find_agent "$agent_id" >/dev/null 2>&1; then
        echo "ERROR: Agent is already enrolled: $agent_id" >&2
        return 1
    fi

    register_agent \
        "$agent_id" \
        "$hostname" \
        "$agent_version" \
        "$public_key" \
        "$request_timestamp" >/dev/null

    consume_enrollment_token

    printf '%s\n' "$agent_id"
}
