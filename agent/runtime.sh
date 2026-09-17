#!/bin/bash

# InfraGuard
# Agent Runtime

set -o errexit
set -o nounset
set -o pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

source "$SCRIPT_DIR/identity.sh"
source "$SCRIPT_DIR/heartbeat.sh"
source "$SCRIPT_DIR/send_heartbeat.sh"

AGENT_RUNTIME_INTERVAL="${INFRAGUARD_RUNTIME_INTERVAL:-60}"
INFRAGUARD_MASTER_ENDPOINT="${INFRAGUARD_MASTER_ENDPOINT:-}"

RUNNING=true


log_runtime() {
    local level="$1"
    local message="$2"

    printf '[%s] [%s] %s\n' \
        "$(date '+%Y-%m-%d %H:%M:%S')" \
        "$level" \
        "$message"
}


handle_shutdown() {

    log_runtime "INFO" "Shutdown signal received."

    RUNNING=false
}


initialize_runtime() {

    initialize_agent_identity

    if [[ -z "$INFRAGUARD_MASTER_ENDPOINT" ]]; then
        log_runtime "ERROR" "Master endpoint is not configured."
        return 1
    fi

    log_runtime "INFO" "InfraGuard Agent runtime starting."
    log_runtime "INFO" "Agent ID: $AGENT_RUNTIME_ID"
    log_runtime "INFO" "Hostname: $AGENT_RUNTIME_HOSTNAME"
    log_runtime "INFO" "Version: $AGENT_RUNTIME_VERSION"
    log_runtime "INFO" "Heartbeat interval: ${AGENT_RUNTIME_INTERVAL}s"
    log_runtime "INFO" "Master endpoint: $INFRAGUARD_MASTER_ENDPOINT"
}

run_heartbeat() {

    log_runtime "INFO" "Sending heartbeat."

    send_agent_heartbeat "$INFRAGUARD_MASTER_ENDPOINT"
}

run_runtime() {

    while [[ "$RUNNING" == "true" ]]; do

        run_heartbeat

        if [[ "$RUNNING" != "true" ]]; then
            break
        fi

        sleep "$AGENT_RUNTIME_INTERVAL"

    done
}


main() {

    trap handle_shutdown SIGTERM SIGINT

    initialize_runtime

    run_runtime

    log_runtime "INFO" "InfraGuard Agent runtime stopped."
}


main "$@"
