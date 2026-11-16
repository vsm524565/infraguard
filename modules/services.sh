#!/bin/bash

# State of each monitored service (from SERVICES), filled by
# check_services() and added to the services result by
# check_failed_services(). Nothing is printed here: the Agent sends the
# result to the Master, and the CLI shows it through the terminal
# formatter.
declare -A SERVICE_STATES=()


# Print one service's state: RUNNING, STOPPED, FAILED, STARTING,
# STOPPING, UNKNOWN or NOT_INSTALLED.
service_state() {

    local service="$1"
    local current_service_status

    if ! systemctl cat "$service" >/dev/null 2>&1; then
        echo "NOT_INSTALLED"
        return
    fi

    current_service_status=$(systemctl is-active "$service" 2>/dev/null || true)

    case "$current_service_status" in
        active) echo "RUNNING" ;;
        inactive) echo "STOPPED" ;;
        failed) echo "FAILED" ;;
        activating) echo "STARTING" ;;
        deactivating) echo "STOPPING" ;;
        *) echo "UNKNOWN" ;;
    esac
}


check_services() {

    local service

    SERVICE_STATES=()

    for service in $SERVICES; do
        SERVICE_STATES["$service"]="$(service_state "$service")"
    done
}


check_failed_services() {

    local failed_services
    local service

    failed_services=$(systemctl --failed --no-legend | wc -l)

    if (( failed_services == 0 )); then
        SERVICE_STATUS="OK"
    else
        SERVICE_STATUS="CRITICAL"
    fi

    create_result \
        "services" \
        "$RUN_TIMESTAMP" \
        "$SERVICE_STATUS"

    set_result_metric \
        "failed_services" \
        "$failed_services"

    # Monitored service states. They do not change the status yet; that
    # decision belongs to the alerting stage.
    for service in "${!SERVICE_STATES[@]}"; do
        set_result_metric \
            "service_${service}" \
            "${SERVICE_STATES[$service]}"
    done
}
