#!/bin/bash

# InfraGuard
# JSON Result Formatter

format_result_json() {

    local component="${RESULT_METADATA["component"]}"
    local timestamp="${RESULT_METADATA["timestamp"]}"
    local status="${RESULT_METADATA["status"]}"

    printf '{'
    printf '"component":%s,' "$(printf '%s' "$component" | json_escape)"
    printf '"timestamp":%s,' "$(printf '%s' "$timestamp" | json_escape)"
    printf '"status":%s,' "$(printf '%s' "$status" | json_escape)"
    printf '"metrics":{'

    local first=true
    local metric

    for metric in "${!RESULT_METRICS[@]}"; do

        if [[ "$first" == "true" ]]; then
            first=false
        else
            printf ','
        fi

        printf '%s:%s' \
            "$(printf '%s' "$metric" | json_escape)" \
            "$(printf '%s' "${RESULT_METRICS[$metric]}" | json_escape)"

    done

    printf '}}\n'
}
