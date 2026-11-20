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

# Results kept while the Master is unreachable
source "$DIAGNOSTIC_SCRIPT_DIR/../transport/http.sh"
source "$DIAGNOSTIC_SCRIPT_DIR/pending.sh"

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
source "$DIAGNOSTIC_SCRIPT_DIR/../modules/clock.sh"

AGENT_DIAGNOSTIC_ENDPOINT=""


# Create and sign a diagnostic message from the current result.
create_agent_diagnostic_message() {
    local timestamp
    local canonical_message
    local signature

    timestamp="$(date -u '+%Y-%m-%dT%H:%M:%SZ')" || return 1
    next_sequence

    # Builds the payload and MESSAGE_METRICS_JSON, which the signature
    # below reuses instead of serialising the metrics a second time.
    create_diagnostic_result_message \
        "$AGENT_RUNTIME_ID" \
        "$timestamp" \
        "$MESSAGE_SEQUENCE_NEXT" || return 1

    canonical_message="$(
        canonicalize_diagnostic_result \
            "$MESSAGE_ID" \
            "$MESSAGE_AGENT_ID" \
            "$MESSAGE_TIMESTAMP" \
            "$MESSAGE_SEQUENCE" \
            "${RESULT_METADATA["component"]}" \
            "${RESULT_METADATA["timestamp"]}" \
            "${RESULT_METADATA["status"]}" \
            "$MESSAGE_METRICS_JSON"
    )" || return 1

    signature="$(sign_message "$canonical_message")" || return 1

    if [[ -z "$signature" ]]; then
        echo "ERROR: Diagnostic signature is empty." >&2
        return 1
    fi

    MESSAGE_SIGNATURE="$signature"

    return 0
}


# Note one delivery failure; keep only the first error of the cycle, as
# the runtime logs a single summary instead of one line per component.
note_diagnostic_failure() {
    if (( AGENT_DIAGNOSTIC_DELIVERY_FAILURES == 0 )); then
        AGENT_DIAGNOSTIC_FIRST_ERROR="${RESULT_METADATA["component"]}: $1"
    fi

    AGENT_DIAGNOSTIC_DELIVERY_FAILURES=$((AGENT_DIAGNOSTIC_DELIVERY_FAILURES + 1))
}


# Preserve delivery failures without interrupting other diagnostics.
# A result that changes its component's status is kept for later if the
# Master cannot take it now (agent/pending.sh).
consume_diagnostic_result() {

    local rc
    local changed=false

    create_agent_diagnostic_message || return 1

    AGENT_DIAGNOSTIC_ATTEMPTS=$((${AGENT_DIAGNOSTIC_ATTEMPTS:-0} + 1))

    if note_status "${RESULT_METADATA["component"]}" "${RESULT_METADATA["status"]}"; then
        changed=true
    fi

    # Older results are still waiting: the Master was unreachable at the
    # start of the cycle. Sending this one now would put it ahead of
    # them, and the Master only accepts increasing sequences.
    if (( ${PENDING_WAITING:-0} > 0 )); then
        [[ "$changed" == "true" ]] && keep_pending "$(format_message_json)"
        note_diagnostic_failure "${PENDING_SEND_ERROR:-Master unreachable}"
        return 0
    fi

    if send_agent_diagnostic "$AGENT_DIAGNOSTIC_ENDPOINT"; then
        return 0
    else
        rc=$?
    fi

    if (( rc == 75 )) && [[ "$changed" == "true" ]] && is_master_unreachable; then
        keep_pending "$(format_message_json)"
    fi

    if (( rc == 75 )); then
        note_diagnostic_failure "${TRANSPORT_LAST_ERROR:-unknown error}"
        return 0
    fi

    return "$rc"
}

run_agent_diagnostic() {
    local endpoint="$1"
    local rc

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

    # Results kept during an outage go first, oldest first.
    load_pending_state
    reset_pending_counters
    PENDING_SEND_ERROR=""

    if ! send_pending "$endpoint"; then
        PENDING_SEND_ERROR="${TRANSPORT_LAST_ERROR:-Master unreachable}"
    fi

    RUN_TIMESTAMP="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

    if run_diagnostics; then
        save_last_status
    else
        rc=$?
        save_last_status
        return "$rc"
    fi

    if (( AGENT_DIAGNOSTIC_DELIVERY_FAILURES > 0 )); then
        return 75
    fi

    return 0
}
