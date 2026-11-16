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


# Create and sign a diagnostic message from the current result.
create_agent_diagnostic_message() {
    local timestamp
    local metrics_json=""
    local metric
    local metric_name_json
    local metric_value_json
    local metrics_count
    local current=0
    local canonical_message
    local signature

    timestamp="$(date -u '+%Y-%m-%dT%H:%M:%SZ')" || return 1

    create_diagnostic_result_message \
        "$AGENT_RUNTIME_ID" \
        "$timestamp" || return 1

    metrics_count=${#RESULT_METRICS[@]}

    if (( metrics_count > 0 )); then
        while IFS= read -r metric; do
            ((current += 1))

            metric_name_json="$(
                printf '%s' "$metric" | json_escape
            )" || return 1

            metric_value_json="$(
                printf '%s' "${RESULT_METRICS[$metric]}" | json_escape
            )" || return 1

            metrics_json+="$metric_name_json:$metric_value_json"

            if (( current < metrics_count )); then
                metrics_json+=","
            fi
        done < <(
            printf '%s\n' "${!RESULT_METRICS[@]}" |
                LC_ALL=C sort
        )
    fi

    canonical_message="$(
        canonicalize_diagnostic_result \
            "$MESSAGE_ID" \
            "$MESSAGE_AGENT_ID" \
            "$MESSAGE_TIMESTAMP" \
            "${RESULT_METADATA["component"]}" \
            "${RESULT_METADATA["timestamp"]}" \
            "${RESULT_METADATA["status"]}" \
            "$metrics_json"
    )" || return 1

    signature="$(sign_message "$canonical_message")" || return 1

    if [[ -z "$signature" ]]; then
        echo "ERROR: Diagnostic signature is empty." >&2
        return 1
    fi

    MESSAGE_SIGNATURE="$signature"

    return 0
}


# Preserve delivery failures without interrupting other diagnostics.
consume_diagnostic_result() {

    local rc

    create_agent_diagnostic_message || return 1

    AGENT_DIAGNOSTIC_ATTEMPTS=$((${AGENT_DIAGNOSTIC_ATTEMPTS:-0} + 1))

    if send_agent_diagnostic "$AGENT_DIAGNOSTIC_ENDPOINT"; then
        return 0
    else
        rc=$?
    fi

    if (( rc == 75 )); then
        # Keep only the first error of the cycle; the runtime logs a
        # single summary instead of one line per failed component.
        if (( AGENT_DIAGNOSTIC_DELIVERY_FAILURES == 0 )); then
            AGENT_DIAGNOSTIC_FIRST_ERROR="${RESULT_METADATA["component"]}: ${TRANSPORT_LAST_ERROR:-unknown error}"
        fi

        AGENT_DIAGNOSTIC_DELIVERY_FAILURES=$((AGENT_DIAGNOSTIC_DELIVERY_FAILURES + 1))

        return 0
    fi

    return "$rc"
}

run_agent_diagnostic() {
    local endpoint="$1"

    initialize_agent_identity || return 1

    if ! validate_config; then
        echo "ERROR: InfraGuard configuration validation failed." >&2
        return 1
    fi
    # Per-cycle delivery accounting, read by agent/runtime.sh.
    AGENT_DIAGNOSTIC_ATTEMPTS=0
    AGENT_DIAGNOSTIC_DELIVERY_FAILURES=0
    AGENT_DIAGNOSTIC_FIRST_ERROR=""
    AGENT_DIAGNOSTIC_ENDPOINT="$endpoint"

    RUN_TIMESTAMP="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

    run_diagnostics || return $?

    if (( AGENT_DIAGNOSTIC_DELIVERY_FAILURES > 0 )); then
        return 75
    fi

    return 0
}
