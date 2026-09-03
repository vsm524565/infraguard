#!/bin/bash

check_memory() {

    MEM_TOTAL=$(free -m | awk '/Mem:/ {print $2}')
    MEM_USED=$(free -m | awk '/Mem:/ {print $3}')

    MEM_USAGE=$(awk "BEGIN {printf \"%.1f\", ($MEM_USED / $MEM_TOTAL) * 100}")

    MEM_INT=${MEM_USAGE%.*}

    if (( MEM_INT < MEMORY_WARNING )); then
        MEM_STATUS="OK"
    elif (( MEM_INT < MEMORY_CRITICAL )); then
        MEM_STATUS="WARNING"
    else
        MEM_STATUS="CRITICAL"
    fi

    echo "Memory Total : ${MEM_TOTAL} MB"
    echo "Memory Used  : ${MEM_USED} MB"
    echo "Memory Usage : ${MEM_USAGE}%"
    echo "Memory Status: ${MEM_STATUS}"
}
