#!/bin/bash

check_disk() {

    DISK_TOTAL=$(df -h / | awk 'NR==2 {print $2}')
    DISK_USED=$(df -h / | awk 'NR==2 {print $3}')
    DISK_AVAILABLE=$(df -h / | awk 'NR==2 {print $4}')
    DISK_USAGE=$(df / | awk 'NR==2 {print $5}' | tr -d '%')

    if (( DISK_USAGE < DISK_WARNING )); then
        DISK_STATUS="OK"
    elif (( DISK_USAGE < DISK_CRITICAL )); then
        DISK_STATUS="WARNING"
    else
        DISK_STATUS="CRITICAL"
    fi

    create_result \
        "disk" \
        "$RUN_TIMESTAMP" \
        "$DISK_STATUS"

    set_result_metric "total" "$DISK_TOTAL"
    set_result_metric "used" "$DISK_USED"
    set_result_metric "available" "$DISK_AVAILABLE"
    set_result_metric "usage_percent" "$DISK_USAGE"
    
    
}
