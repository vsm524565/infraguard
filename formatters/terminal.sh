#!/bin/bash

# InfraGuard
# Terminal Formatter

format_result() {

    local component="${RESULT_METADATA["component"]}"
    local status="${RESULT_METADATA["status"]}"

    echo "Component : $component"

    for metric in "${!RESULT_METRICS[@]}"; do
        echo "$metric : ${RESULT_METRICS[$metric]}"
    done

    echo "Status    : $status"
}