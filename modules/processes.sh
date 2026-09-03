#!/bin/bash

check_processes() {

    CPU_CORES=$(nproc)

    read -r LOAD_1 LOAD_5 LOAD_15 _ < /proc/loadavg

    LOAD_PER_CPU=$(awk "BEGIN {printf \"%.2f\", $LOAD_1 / $CPU_CORES}")

    PROCESS_STATS=$(ps -eo stat --no-headers | awk '
    BEGIN {
        total=0
        running=0
        zombie=0
    }
    {
        total++

        if ($1 ~ /^R/)
            running++

        if ($1 ~ /^Z/)
            zombie++
    }
    END {
        print total, running, zombie
    }')

    read -r TOTAL_PROCESSES RUNNING_PROCESSES ZOMBIE_PROCESSES <<< "$PROCESS_STATS"

    if (( ZOMBIE_PROCESSES >= ZOMBIE_WARNING )); then
        PROCESS_STATUS="WARNING"
    else
        PROCESS_STATUS="OK"
    fi
    echo "CPU Cores         : ${CPU_CORES}"
    echo "Load Average      : ${LOAD_1}, ${LOAD_5}, ${LOAD_15}"
    echo "Load per CPU      : ${LOAD_PER_CPU}"
    echo "Total Processes   : ${TOTAL_PROCESSES}"
    echo "Running Processes : ${RUNNING_PROCESSES}"
    echo "Zombie Processes  : ${ZOMBIE_PROCESSES}"
    echo "Process Status    : ${PROCESS_STATUS}"
}
