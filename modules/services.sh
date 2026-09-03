#!/bin/bash

check_service() {

    SERVICE="$1"

    # Check whether the service exists
    if ! systemctl cat "$SERVICE" >/dev/null 2>&1; then
        echo "${SERVICE} : NOT INSTALLED"
        return
    fi

    # Get current service state
    CURRENT_SERVICE_STATUS=$(systemctl is-active "$SERVICE" 2>/dev/null || true)

    # Display service state
    case "$CURRENT_SERVICE_STATUS" in
        active)
            echo "${SERVICE} : RUNNING"
            ;;
        inactive)
            echo "${SERVICE} : STOPPED"
            ;;
        failed)
            echo "${SERVICE} : FAILED"
            ;;
        activating)
            echo "${SERVICE} : STARTING"
            ;;
        deactivating)
            echo "${SERVICE} : STOPPING"
            ;;
        *)
            echo "${SERVICE} : UNKNOWN"
            ;;
    esac
}


check_services() {

    for SERVICE in $SERVICES; do
        check_service "$SERVICE"
    done
}


check_failed_services() {

    FAILED_SERVICES=$(systemctl --failed --no-legend | wc -l)

    if (( FAILED_SERVICES == 0 )); then
        SERVICE_STATUS="OK"
    else
        SERVICE_STATUS="CRITICAL"
    fi

    echo "Failed Services : ${FAILED_SERVICES}"
    echo "Service Status  : ${SERVICE_STATUS}"
}
