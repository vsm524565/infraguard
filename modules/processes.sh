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

    create_result \
        "processes" \
        "$RUN_TIMESTAMP" \
        "$PROCESS_STATUS"

    set_result_metric "cpu_cores" "$CPU_CORES"
    set_result_metric "load_1" "$LOAD_1"
    set_result_metric "load_5" "$LOAD_5"
    set_result_metric "load_15" "$LOAD_15"
    set_result_metric "load_per_cpu" "$LOAD_PER_CPU"
    set_result_metric "total_processes" "$TOTAL_PROCESSES"
    set_result_metric "running_processes" "$RUNNING_PROCESSES"
    set_result_metric "zombie_processes" "$ZOMBIE_PROCESSES"
}
