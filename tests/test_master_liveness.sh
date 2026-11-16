#!/bin/bash

set -o errexit
set -o nounset
set -o pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

source "$PROJECT_ROOT/master/liveness.sh"

PASS_COUNT=0
FAIL_COUNT=0

assert_status() {
    local description="$1"
    local expected="$2"
    local actual="$3"

    if [[ "$actual" == "$expected" ]]; then
        printf 'PASS: %s\n' "$description"
        PASS_COUNT=$((PASS_COUNT + 1))
    else
        printf 'FAIL: %s — expected=%s actual=%s\n' \
            "$description" "$expected" "$actual"
        FAIL_COUNT=$((FAIL_COUNT + 1))
    fi
}

LAST_SEEN="2026-09-19T08:50:59Z"
BASE_TIME="$(date -u -d "$LAST_SEEN" +%s)"

assert_status \
    "exactly 120 seconds is online" \
    "online" \
    "$(evaluate_agent_liveness "$LAST_SEEN" "$((BASE_TIME + 120))")"

assert_status \
    "121 seconds is stale" \
    "stale" \
    "$(evaluate_agent_liveness "$LAST_SEEN" "$((BASE_TIME + 121))")"

assert_status \
    "exactly 300 seconds is stale" \
    "stale" \
    "$(evaluate_agent_liveness "$LAST_SEEN" "$((BASE_TIME + 300))")"

assert_status \
    "301 seconds is offline" \
    "offline" \
    "$(evaluate_agent_liveness "$LAST_SEEN" "$((BASE_TIME + 301))")"

assert_status \
    "future heartbeat timestamp is unknown" \
    "unknown" \
    "$(evaluate_agent_liveness "$LAST_SEEN" "$((BASE_TIME - 1))")"

assert_status \
    "invalid reference timestamp is unknown" \
    "unknown" \
    "$(evaluate_agent_liveness "$LAST_SEEN" "invalid")"

assert_status \
    "invalid last_seen timestamp is unknown" \
    "unknown" \
    "$(evaluate_agent_liveness "not-a-timestamp" "$BASE_TIME")"

printf '\nResults: %d passed, %d failed\n' "$PASS_COUNT" "$FAIL_COUNT"

if (( FAIL_COUNT > 0 )); then
    exit 1
fi
