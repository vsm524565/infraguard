#!/bin/bash

# InfraGuard
# Agent Protocol Messages
MESSAGES_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

source "$MESSAGES_SCRIPT_DIR/json.sh"

PROTOCOL_VERSION="1"

# Diagnostic results use protocol 2 (Master 0.3.10 and later): a signed,
# increasing per-Agent sequence is the replay protection, so a result
# kept while the Master was unreachable can still be delivered later
# (docs/architecture/delayed-results.md). Heartbeats stay on protocol 1.
DIAGNOSTIC_PROTOCOL_VERSION="2"

create_message() {
    local message_type="$1"
    local agent_id="$2"
    local timestamp="$3"
    local payload="$4"

    MESSAGE_PROTOCOL_VERSION="$PROTOCOL_VERSION"
    MESSAGE_TYPE="$message_type"
    # Kernel-generated UUID, read with a builtin (no cat process).
    read -r MESSAGE_ID < /proc/sys/kernel/random/uuid
    MESSAGE_AGENT_ID="$agent_id"
    MESSAGE_TIMESTAMP="$timestamp"
    MESSAGE_PAYLOAD="$payload"

    unset MESSAGE_SIGNATURE MESSAGE_SEQUENCE
}

format_message_json() {
    printf '{\n'
    printf '  "protocol_version": "%s",\n' "$MESSAGE_PROTOCOL_VERSION"
    printf '  "message_type": "%s",\n' "$MESSAGE_TYPE"
    printf '  "message_id": "%s",\n' "$MESSAGE_ID"
    printf '  "agent_id": "%s",\n' "$MESSAGE_AGENT_ID"
    printf '  "timestamp": "%s",\n' "$MESSAGE_TIMESTAMP"

    if [[ -n "${MESSAGE_SEQUENCE:-}" ]]; then
        printf '  "sequence": "%s",\n' "$MESSAGE_SEQUENCE"
    fi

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

    json_quote "$hostname" || return 1
    hostname_json="$JSON_QUOTED"
    json_quote "$agent_version" || return 1
    agent_version_json="$JSON_QUOTED"

    local payload

    printf -v payload \
        '{"hostname":%s,"agent_version":%s}' \
        "$hostname_json" \
        "$agent_version_json"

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

    json_quote "$hostname" || return 1
    hostname_json="$JSON_QUOTED"
    json_quote "$agent_version" || return 1
    agent_version_json="$JSON_QUOTED"
    json_quote "$public_key" || return 1
    public_key_json="$JSON_QUOTED"
    json_quote "$enrollment_token" || return 1
    enrollment_token_json="$JSON_QUOTED"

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

# Build the metrics object body ("name":"value",...) of the current
# result into MESSAGE_METRICS_JSON, keys in byte order (LC_ALL=C).
# The same string goes into the payload and into the signed canonical
# message, so it is built once and reused (agent/diagnostic.sh).
build_metrics_json() {

    local metric
    local name_json
    local -a names=()

    MESSAGE_METRICS_JSON=""

    if (( ${#RESULT_METRICS[@]} == 0 )); then
        return 0
    fi

    mapfile -t names < <(printf '%s\n' "${!RESULT_METRICS[@]}" | LC_ALL=C sort)

    for metric in "${names[@]}"; do
        json_quote "$metric" || return 1
        name_json="$JSON_QUOTED"
        json_quote "${RESULT_METRICS[$metric]}" || return 1

        if [[ -n "$MESSAGE_METRICS_JSON" ]]; then
            MESSAGE_METRICS_JSON+=","
        fi

        MESSAGE_METRICS_JSON+="$name_json:$JSON_QUOTED"
    done
}

create_diagnostic_result_message() {

    local agent_id="$1"
    local timestamp="$2"
    local sequence="$3"

    local component_json
    local result_timestamp_json
    local status_json
    local payload

    json_quote "${RESULT_METADATA["component"]}" || return 1
    component_json="$JSON_QUOTED"
    json_quote "${RESULT_METADATA["timestamp"]}" || return 1
    result_timestamp_json="$JSON_QUOTED"
    json_quote "${RESULT_METADATA["status"]}" || return 1
    status_json="$JSON_QUOTED"

    build_metrics_json || return 1

    printf -v payload \
        '{"result":{"component":%s,"timestamp":%s,"status":%s,"metrics":{%s}}}' \
        "$component_json" \
        "$result_timestamp_json" \
        "$status_json" \
        "$MESSAGE_METRICS_JSON"

    create_message \
        "diagnostic_result" \
        "$agent_id" \
        "$timestamp" \
        "$payload"

    MESSAGE_PROTOCOL_VERSION="$DIAGNOSTIC_PROTOCOL_VERSION"
    MESSAGE_SEQUENCE="$sequence"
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
    local sequence="$4"
    local result_component="$5"
    local result_timestamp="$6"
    local result_status="$7"
    local metrics_json="$8"

    printf '%s|%s|%s|%s|%s|%s|%s|%s|%s' \
        "$DIAGNOSTIC_PROTOCOL_VERSION" \
        "diagnostic_result" \
        "$message_id" \
        "$agent_id" \
        "$timestamp" \
        "$sequence" \
        "$result_component" \
        "$result_timestamp" \
        "$result_status"

    printf '|%s' "$metrics_json"
}
