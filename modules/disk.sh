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

    echo "Disk Total     : ${DISK_TOTAL}"
    echo "Disk Used      : ${DISK_USED}"
    echo "Disk Available : ${DISK_AVAILABLE}"
    echo "Disk Usage     : ${DISK_USAGE}%"
    echo "Disk Status    : ${DISK_STATUS}"
}
