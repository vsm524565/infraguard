#!/bin/bash

# InfraGuard
# Log Formatter

log_result() {

    local component="${RESULT_METADATA["component"]}"
    local timestamp="${RESULT_METADATA["timestamp"]}"
    local status="${RESULT_METADATA["status"]}"
    local log_file="$SCRIPT_DIR/logs/${component}.log"

    mkdir -p "$SCRIPT_DIR/logs"

    {
        echo "[$timestamp]"
        echo "Component : $component"
        echo "Status    : $status"

        for metric in "${!RESULT_METRICS[@]}"; do
            echo "$metric : ${RESULT_METRICS[$metric]}"
        done

        echo
    } >> "$log_file"
}
