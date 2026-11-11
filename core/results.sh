#!/bin/bash

# InfraGuard
# Core Result Model

declare -A RESULT_METADATA
declare -A RESULT_METRICS

create_result() {

    local component="$1"
    local timestamp="$2"
    local status="$3"

    RESULT_METADATA["component"]="$component"
    RESULT_METADATA["timestamp"]="$timestamp"
    RESULT_METADATA["status"]="$status"

    RESULT_METRICS=()
}

set_result_metric() {

    local name="$1"
    local value="$2"

    RESULT_METRICS["$name"]="$value"
}
consume_result() {

    format_result
    log_result
    format_result_json
}
