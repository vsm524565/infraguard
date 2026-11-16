#!/bin/bash

# InfraGuard
# Agent Protocol Messages
MESSAGES_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

source "$MESSAGES_SCRIPT_DIR/json.sh"

PROTOCOL_VERSION="1"

create_message() {
    local message_type="$1"
    local agent_id="$2"
    local timestamp="$3"
    local payload="$4"

    MESSAGE_PROTOCOL_VERSION="$PROTOCOL_VERSION"
    MESSAGE_TYPE="$message_type"
    MESSAGE_ID="$(cat /proc/sys/kernel/random/uuid)"
    MESSAGE_AGENT_ID="$agent_id"
    MESSAGE_TIMESTAMP="$timestamp"
    MESSAGE_PAYLOAD="$payload"

    unset MESSAGE_SIGNATURE
}

format_message_json() {
    printf '{\n'
    printf '  "protocol_version": "%s",\n' "$MESSAGE_PROTOCOL_VERSION"
    printf '  "message_type": "%s",\n' "$MESSAGE_TYPE"
    printf '  "message_id": "%s",\n' "$MESSAGE_ID"
    printf '  "agent_id": "%s",\n' "$MESSAGE_AGENT_ID"
    printf '  "timestamp": "%s",\n' "$MESSAGE_TIMESTAMP"
    printf '  "payload": %s' "$MESSAGE_PAYLOAD"

    if [[ -n "${MESSAGE_SIGNATURE:-}" ]]; then
        printf ',\n'
        printf '  "authentication": {\n'
        printf '    "algorithm": "Ed25519",\n'
        printf '    "signature": "%s"\n' "$MESSAGE_SIGNATURE"
        printf '  }'
    fi

    printf '\n'
    printf '}\n'
}

create_heartbeat_message() {

    local agent_id="$1"
    local hostname="$2"
    local agent_version="$3"
    local timestamp="$4"

    local hostname_json
    local agent_version_json

    hostname_json=$(printf '%s' "$hostname" | json_escape)
    agent_version_json=$(printf '%s' "$agent_version" | json_escape)

    local payload

    payload=$(printf \
        '{"hostname":%s,"agent_version":%s}' \
        "$hostname_json" \
        "$agent_version_json")

    create_message \
        "heartbeat" \
        "$agent_id" \
        "$timestamp" \
        "$payload"
}
create_enrollment_request_message() {
    local agent_id="$1"
    local hostname="$2"
    local agent_version="$3"
    local public_key="$4"
    local enrollment_token="$5"
    local timestamp="$6"

    local hostname_json
    local agent_version_json
    local public_key_json
    local enrollment_token_json

    hostname_json=$(printf '%s' "$hostname" | json_escape)
    agent_version_json=$(printf '%s' "$agent_version" | json_escape)
    public_key_json=$(printf '%s' "$public_key" | json_escape)
    enrollment_token_json=$(printf '%s' "$enrollment_token" | json_escape)

    local payload

    payload=$(printf \
        '{"hostname":%s,"agent_version":%s,"public_key":%s,"enrollment_token":%s}' \
        "$hostname_json" \
        "$agent_version_json" \
        "$public_key_json" \
        "$enrollment_token_json")

    create_message \
        "enrollment_request" \
        "$agent_id" \
        "$timestamp" \
        "$payload"
}

create_diagnostic_result_message() {

    local agent_id="$1"
    local timestamp="$2"

    local component="${RESULT_METADATA["component"]}"
    local result_timestamp="${RESULT_METADATA["timestamp"]}"
    local status="${RESULT_METADATA["status"]}"

    local component_json
    local result_timestamp_json
    local status_json

    component_json=$(printf '%s' "$component" | json_escape)
    result_timestamp_json=$(printf '%s' "$result_timestamp" | json_escape)
    status_json=$(printf '%s' "$status" | json_escape)

    local metrics_json=""
    local metric
    local metric_name_json
    local metric_value_json
    local metrics_count=0
    local current=0

    metrics_count=${#RESULT_METRICS[@]}

    while IFS= read -r metric; do

        ((current += 1))

        metric_name_json=$(printf '%s' "$metric" | json_escape)
        metric_value_json=$(printf '%s' "${RESULT_METRICS[$metric]}" | json_escape)

        metrics_json+="$metric_name_json:$metric_value_json"

        if (( current < metrics_count )); then
            metrics_json+=","
        fi
    done < <(printf '%s\n' "${!RESULT_METRICS[@]}" | LC_ALL=C sort)

    local payload

    payload=$(printf \
        '{"result":{"component":%s,"timestamp":%s,"status":%s,"metrics":{%s}}}' \
        "$component_json" \
        "$result_timestamp_json" \
        "$status_json" \
        "$metrics_json")

    create_message \
        "diagnostic_result" \
        "$agent_id" \
        "$timestamp" \
        "$payload"
}

canonicalize_heartbeat() {

    local message_id="$1"
    local agent_id="$2"
    local timestamp="$3"
    local hostname="$4"
    local agent_version="$5"

    printf '%s|%s|%s|%s|%s|%s|%s' \
        "1" \
        "heartbeat" \
        "$message_id" \
        "$agent_id" \
        "$timestamp" \
        "$hostname" \
        "$agent_version"
}

canonicalize_diagnostic_result() {

    local message_id="$1"
    local agent_id="$2"
    local timestamp="$3"
    local result_component="$4"
    local result_timestamp="$5"
    local result_status="$6"
    local metrics_json="$7"

    printf '%s|%s|%s|%s|%s|%s|%s|%s' \
        "1" \
        "diagnostic_result" \
        "$message_id" \
        "$agent_id" \
        "$timestamp" \
        "$result_component" \
        "$result_timestamp" \
        "$result_status"

    printf '|%s' "$metrics_json"
}
