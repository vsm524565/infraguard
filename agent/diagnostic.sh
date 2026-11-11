#!/bin/bash

# InfraGuard
# Agent Diagnostic Message

DIAGNOSTIC_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Configuration
source "$DIAGNOSTIC_SCRIPT_DIR/../config/infraguard.conf"

# Core
source "$DIAGNOSTIC_SCRIPT_DIR/../core/results.sh"
source "$DIAGNOSTIC_SCRIPT_DIR/../core/diagnostics.sh"

# Protocol
source "$DIAGNOSTIC_SCRIPT_DIR/../protocol/json.sh"
source "$DIAGNOSTIC_SCRIPT_DIR/../protocol/messages.sh"

# Agent identity and signing
source "$DIAGNOSTIC_SCRIPT_DIR/identity.sh"
source "$DIAGNOSTIC_SCRIPT_DIR/signing.sh"

# Diagnostic modules
source "$DIAGNOSTIC_SCRIPT_DIR/../modules/config.sh"
source "$DIAGNOSTIC_SCRIPT_DIR/../modules/cpu.sh"
source "$DIAGNOSTIC_SCRIPT_DIR/../modules/memory.sh"
source "$DIAGNOSTIC_SCRIPT_DIR/../modules/disk.sh"
source "$DIAGNOSTIC_SCRIPT_DIR/../modules/processes.sh"
source "$DIAGNOSTIC_SCRIPT_DIR/../modules/services.sh"
source "$DIAGNOSTIC_SCRIPT_DIR/../modules/network.sh"
source "$DIAGNOSTIC_SCRIPT_DIR/../modules/connectivity.sh"
source "$DIAGNOSTIC_SCRIPT_DIR/../modules/ports.sh"

AGENT_DIAGNOSTIC_ENDPOINT=""

create_agent_diagnostic_message() {
    local timestamp
    timestamp="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

    create_diagnostic_result_message \
        "$AGENT_RUNTIME_ID" \
        "$timestamp"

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

    local canonical_message
    local signature

    canonical_message="$(
        canonicalize_diagnostic_result \
            "$MESSAGE_ID" \
            "$MESSAGE_AGENT_ID" \
            "$MESSAGE_TIMESTAMP" \
            "${RESULT_METADATA["component"]}" \
            "${RESULT_METADATA["timestamp"]}" \
            "${RESULT_METADATA["status"]}" \
            "$metrics_json"
    )"

    signature="$(sign_message "$canonical_message")"
    MESSAGE_SIGNATURE="$signature"
}

consume_diagnostic_result() {
    create_agent_diagnostic_message
    send_agent_diagnostic "$AGENT_DIAGNOSTIC_ENDPOINT"
}

run_agent_diagnostic() {
    local endpoint="$1"

    initialize_agent_identity

    if ! validate_config; then
        echo "ERROR: InfraGuard configuration validation failed." >&2
        return 1
    fi

    AGENT_DIAGNOSTIC_ENDPOINT="$endpoint"

    RUN_TIMESTAMP="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

    run_diagnostics
}
