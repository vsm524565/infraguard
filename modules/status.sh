#!/bin/bash

calculate_status() {

    OVERALL_STATUS="OK"

    for STATUS in "$@"; do

        if [[ "$STATUS" == "CRITICAL" ]]; then
            OVERALL_STATUS="CRITICAL"
            return
        fi

        if [[ "$STATUS" == "WARNING" ]]; then
            OVERALL_STATUS="WARNING"
        fi

    done
}


print_summary() {

    echo
    echo "----- OVERALL HEALTH -----"

    echo "CPU          : ${CPU_STATUS}"
    echo "Memory       : ${MEM_STATUS}"
    echo "Disk         : ${DISK_STATUS}"
    echo "Processes    : ${PROCESS_STATUS}"
    echo "Services     : ${SERVICE_STATUS}"
    echo "Network      : ${NETWORK_STATUS}"
    echo "Connectivity : ${CONNECTIVITY_STATUS}"

    echo "Overall Status: ${OVERALL_STATUS}"
}


set_exit_code() {

    case "$OVERALL_STATUS" in

        OK)
            return 0
            ;;

        WARNING)
            return 1
            ;;

        CRITICAL)
            return 2
            ;;

        *)
            return 2
            ;;

    esac
}
