#!/bin/bash

check_service() {

    local service="$1"
    local current_service_status

    if ! systemctl cat "$service" >/dev/null 2>&1; then
        echo "${service} : NOT INSTALLED"
        return
    fi

    current_service_status=$(systemctl is-active "$service" 2>/dev/null || true)

    case "$current_service_status" in
        active)
            echo "${service} : RUNNING"
            ;;
        inactive)
            echo "${service} : STOPPED"
            ;;
        failed)
            echo "${service} : FAILED"
            ;;
        activating)
            echo "${service} : STARTING"
            ;;
        deactivating)
            echo "${service} : STOPPING"
            ;;
        *)
            echo "${service} : UNKNOWN"
            ;;
    esac
}


check_services() {

    local service

    for service in $SERVICES; do
        check_service "$service"
    done
}


check_failed_services() {

    local failed_services

    failed_services=$(systemctl --failed --no-legend | wc -l)

    if (( failed_services == 0 )); then
        SERVICE_STATUS="OK"
    else
        SERVICE_STATUS="CRITICAL"
    fi

    echo "Failed Services : ${failed_services}"
    echo "Service Status  : ${SERVICE_STATUS}"

    create_result \
        "services" \
        "$RUN_TIMESTAMP" \
        "$SERVICE_STATUS"

    set_result_metric \
        "failed_services" \
        "$failed_services"
}
