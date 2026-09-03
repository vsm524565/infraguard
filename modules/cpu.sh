#!/bin/bash

check_cpu() {

    CPU_USAGE=$(top -bn1 | awk '/Cpu\(s\)/ {print 100 - $8}')

    CPU_INT=${CPU_USAGE%.*}

    if (( CPU_INT < CPU_WARNING )); then
        CPU_STATUS="OK"
    elif (( CPU_INT < CPU_CRITICAL )); then
        CPU_STATUS="WARNING"
    else
        CPU_STATUS="CRITICAL"
    fi

    echo "CPU Usage  : ${CPU_USAGE}%"
    echo "CPU Status : ${CPU_STATUS}"
}
