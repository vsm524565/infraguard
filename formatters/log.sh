#!/bin/bash

# InfraGuard
# Log Formatter

log_cpu_result() {

    mkdir -p "$SCRIPT_DIR/logs"

    {
        echo "[$RUN_TIMESTAMP]"
        echo "CPU Usage  : ${RESULT_METRICS["usage_percent"]}%"
        echo "CPU Status : ${RESULT_METADATA["status"]}"
        echo
    } >> "$SCRIPT_DIR/logs/cpu.log"
}
