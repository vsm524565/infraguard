#!/bin/bash

# InfraGuard
# Master Agent Liveness

set -o errexit
set -o nounset
set -o pipefail

ONLINE_THRESHOLD=120
STALE_THRESHOLD=300


timestamp_to_epoch() {

    local timestamp="$1"

    date -u -d "$timestamp" +%s 2>/dev/null
}


evaluate_agent_liveness() {

    local last_seen="$1"
    local reference_time="${2:-$(date +%s)}"

    local last_seen_epoch

    if ! last_seen_epoch="$(timestamp_to_epoch "$last_seen")"; then
        echo "unknown"
        return 0
    fi

    if ! [[ "$reference_time" =~ ^[0-9]+$ ]]; then
        echo "unknown"
        return 0
    fi

    local age=$((reference_time - last_seen_epoch))

    if (( age < 0 )); then
        echo "unknown"
    elif (( age <= ONLINE_THRESHOLD )); then
        echo "online"
    elif (( age <= STALE_THRESHOLD )); then
        echo "stale"
    else
        echo "offline"
    fi
}
