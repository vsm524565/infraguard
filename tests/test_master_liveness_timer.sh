#!/usr/bin/env bash

# InfraGuard Master — scheduled fleet liveness.
# Part 1 runs the real fleet_liveness.sh against an isolated registry.
# Part 2 tests the installer's timer steps with a unit-aware systemctl
# mock. No real service, timer or registry is touched.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LIVENESS="$ROOT/master/fleet_liveness.sh"
INSTALLER="$ROOT/master-installer/install.sh"

WORK_DIR="$(mktemp -d)"
trap 'rm -rf -- "$WORK_DIR"' EXIT

passed=0
failed=0

pass() {
    echo "PASS: $1"
    passed=$((passed + 1))
}

fail() {
    echo "FAIL: $1"
    failed=$((failed + 1))
}

# ---------------------------------------------------------------------
# Part 1: fleet_liveness.sh
# ---------------------------------------------------------------------
STATE="$WORK_DIR/state"
REGISTRY="$STATE/registry"
EVENTS="$STATE/events/agent-status.jsonl"

FRESH_ID="11111111-1111-4111-8111-111111111111"
OLD_ID="22222222-2222-4222-8222-222222222222"
BROKEN_ID="33333333-3333-4333-8333-333333333333"

write_record() {
    local agent_id="$1"
    local last_seen="$2"
    local status="$3"

    printf '{"agent_id": "%s", "last_seen": "%s", "agent_status": "%s"}\n' \
        "$agent_id" "$last_seen" "$status" > "$REGISTRY/$agent_id"
}

record_status() {
    python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["agent_status"])' \
        "$REGISTRY/$1"
}

run_liveness() {
    INFRAGUARD_MASTER_STATE_DIR="$STATE" \
    INFRAGUARD_REGISTRY_LOCK_TIMEOUT="${LOCK_TIMEOUT:-10}" \
        bash "$LIVENESS" "$@"
}

reset_registry() {
    rm -rf -- "$STATE"
    mkdir -p "$REGISTRY"
}

echo "=== FLEET LIVENESS ==="

NOW="$(date -u +%s)"
FRESH_TIME="$(date -u -d "@$((NOW - 10))" '+%Y-%m-%dT%H:%M:%SZ')"
OLD_TIME="$(date -u -d "@$((NOW - 600))" '+%Y-%m-%dT%H:%M:%SZ')"

# 1 — Fresh Agent stays online with no event; old Agent goes offline.
reset_registry
write_record "$FRESH_ID" "$FRESH_TIME" "online"
write_record "$OLD_ID" "$OLD_TIME" "online"

if run_liveness "$NOW" > "$WORK_DIR/out.txt" &&
   [[ "$(record_status "$FRESH_ID")" == "online" ]] &&
   [[ "$(record_status "$OLD_ID")" == "offline" ]] &&
   [[ "$(grep -c . "$EVENTS")" == "1" ]] &&
   grep -q "\"agent_id\":\"$OLD_ID\".*\"new_status\":\"offline\"" "$EVENTS" &&
   [[ "$(cat "$WORK_DIR/out.txt")" == "$OLD_ID: online -> offline" ]]; then
    pass "Statuses evaluated and one transition event recorded"
else
    fail "Statuses evaluated and one transition event recorded"
fi

# 2 — Second run with nothing changed adds no events.
if run_liveness "$NOW" > "$WORK_DIR/out.txt" &&
   [[ "$(grep -c . "$EVENTS")" == "1" ]] &&
   [[ ! -s "$WORK_DIR/out.txt" ]]; then
    pass "Repeat run is idempotent and prints nothing"
else
    fail "Repeat run is idempotent and prints nothing"
fi

# 3 — A temporary file next to the records is ignored.
printf 'partial' > "$REGISTRY/$FRESH_ID.tmp"

if run_liveness "$NOW" > "$WORK_DIR/out.txt" &&
   ! grep -q '\.tmp' "$WORK_DIR/out.txt"; then
    pass "Non-Agent files in the registry are skipped"
else
    fail "Non-Agent files in the registry are skipped"
fi

rm -f -- "$REGISTRY/$FRESH_ID.tmp"

# 4 — One unreadable record fails the run but the others are evaluated.
reset_registry
write_record "$OLD_ID" "$OLD_TIME" "online"
printf 'not json' > "$REGISTRY/$BROKEN_ID"
chmod 000 "$REGISTRY/$BROKEN_ID"

if [[ "$EUID" -eq 0 ]]; then
    echo "SKIP: Unreadable record test needs a non-root user"
elif ! run_liveness "$NOW" > /dev/null 2> "$WORK_DIR/err.txt" &&
     [[ "$(record_status "$OLD_ID")" == "offline" ]] &&
     grep -q "failed for $BROKEN_ID" "$WORK_DIR/err.txt"; then
    pass "Bad record reported without stopping the rest of the fleet"
else
    fail "Bad record reported without stopping the rest of the fleet"
fi

chmod 600 "$REGISTRY/$BROKEN_ID"
rm -f -- "$REGISTRY/$BROKEN_ID"

# 5 — While another writer holds the registry lock, the record is left
#     alone and the run reports the timeout.
reset_registry
write_record "$OLD_ID" "$OLD_TIME" "online"
touch "$STATE/registry.lock"

# Hold the lock the way the receiver does, in a separate process.
flock "$STATE/registry.lock" sleep 5 &
holder=$!
sleep 0.3

if ! LOCK_TIMEOUT=1 run_liveness "$NOW" > /dev/null 2> "$WORK_DIR/err.txt" &&
   [[ "$(record_status "$OLD_ID")" == "online" ]] &&
   grep -q 'Registry lock timeout' "$WORK_DIR/err.txt"; then
    pass "Record untouched while the registry lock is held"
else
    fail "Record untouched while the registry lock is held"
fi

kill "$holder" 2>/dev/null || true
wait "$holder" 2>/dev/null || true

# 6 — A missing lock file is created on first use.
reset_registry
write_record "$FRESH_ID" "$FRESH_TIME" "unknown"

if run_liveness "$NOW" > /dev/null &&
   [[ -f "$STATE/registry.lock" ]] &&
   [[ "$(record_status "$FRESH_ID")" == "online" ]]; then
    pass "Lock file created when missing"
else
    fail "Lock file created when missing"
fi

# ---------------------------------------------------------------------
# Part 2: installer timer steps
# ---------------------------------------------------------------------
eval "$(
    for function in \
        enable_liveness_timer \
        stop_liveness_timer \
        restore_liveness_timer_state \
        log_service_journal
    do
        definition="$(sed -n "/^${function}() {/,/^}/p" "$INSTALLER")"

        if [[ -z "$definition" ]]; then
            echo "echo 'FAIL: ${function}() not found' >&2; exit 1"
        fi

        printf '%s\n' "$definition"
    done
)"

INSTALL_LOG="$WORK_DIR/install.log"
SYSTEMCTL_LOG="$WORK_DIR/systemctl.log"

log_info() { :; }
log_error() { printf '%s\n' "$1" >> "$INSTALL_LOG"; }
journalctl() { echo "mock journal line"; }

# Per-unit state: TIMER_* for the timer, RUN_FAILS for the service.
systemctl() {
    local action="$1"
    local quiet="false"
    local unit

    printf '%s\n' "$*" >> "$SYSTEMCTL_LOG"
    shift

    if [[ "${1:-}" == "--quiet" ]]; then
        quiet="true"
        shift
    fi

    unit="${1:-}"

    case "$action:$unit" in
        is-enabled:infraguard-fleet-liveness.timer) [[ "$TIMER_ENABLED" == "true" ]] ;;
        is-active:infraguard-fleet-liveness.timer) [[ "$TIMER_ACTIVE" == "true" ]] ;;
        enable:infraguard-fleet-liveness.timer) TIMER_ENABLED="true" ;;
        disable:infraguard-fleet-liveness.timer) TIMER_ENABLED="false" ;;
        start:infraguard-fleet-liveness.timer|restart:infraguard-fleet-liveness.timer) TIMER_ACTIVE="true" ;;
        stop:infraguard-fleet-liveness.timer) TIMER_ACTIVE="false" ;;
        start:infraguard-fleet-liveness.service) [[ "$RUN_FAILS" != "true" ]] ;;
        *) echo "Unexpected systemctl call: $action $unit" >&2; return 1 ;;
    esac
}

reset_timer_mock() {
    : > "$INSTALL_LOG"
    : > "$SYSTEMCTL_LOG"
    TIMER_ENABLED="false"
    TIMER_ACTIVE="false"
    RUN_FAILS="false"
}

echo
echo "=== FLEET LIVENESS TIMER ==="

# 7 — Enabling turns the timer on and runs one evaluation.
reset_timer_mock

if enable_liveness_timer > /dev/null &&
   [[ "$TIMER_ENABLED:$TIMER_ACTIVE" == "true:true" ]] &&
   grep -Fxq "start infraguard-fleet-liveness.service" "$SYSTEMCTL_LOG"; then
    pass "Timer enabled and first run started"
else
    fail "Timer enabled and first run started"
fi

# 8 — A failing first run fails the step and captures the journal.
reset_timer_mock
RUN_FAILS="true"

if ! enable_liveness_timer > /dev/null &&
   grep -q 'First fleet liveness run failed' "$INSTALL_LOG" &&
   grep -q 'mock journal line' "$INSTALL_LOG"; then
    pass "Failing first run rejected with journal captured"
else
    fail "Failing first run rejected with journal captured"
fi

# 9 — Rollback of a first install leaves the timer off.
reset_timer_mock
LIVENESS_TIMER_WAS_ENABLED="false"
LIVENESS_TIMER_WAS_ACTIVE="false"
TIMER_ENABLED="true"
TIMER_ACTIVE="true"

if stop_liveness_timer &&
   restore_liveness_timer_state &&
   [[ "$TIMER_ENABLED:$TIMER_ACTIVE" == "false:false" ]]; then
    pass "Rollback leaves an originally absent timer off"
else
    fail "Rollback leaves an originally absent timer off"
fi

# 10 — Rollback of an upgrade turns an originally running timer back on.
reset_timer_mock
LIVENESS_TIMER_WAS_ENABLED="true"
LIVENESS_TIMER_WAS_ACTIVE="true"
TIMER_ENABLED="true"
TIMER_ACTIVE="true"

if stop_liveness_timer &&
   [[ "$TIMER_ENABLED:$TIMER_ACTIVE" == "false:false" ]] &&
   restore_liveness_timer_state &&
   [[ "$TIMER_ENABLED:$TIMER_ACTIVE" == "true:true" ]]; then
    pass "Rollback restores an originally running timer"
else
    fail "Rollback restores an originally running timer"
fi

# 11 — Unknown original state refuses to guess.
reset_timer_mock
LIVENESS_TIMER_WAS_ENABLED="unknown"
LIVENESS_TIMER_WAS_ACTIVE="false"

if ! restore_liveness_timer_state; then
    pass "Unknown original timer state rejected"
else
    fail "Unknown original timer state rejected"
fi

echo
echo "=== RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"

if (( failed != 0 )); then
    exit 1
fi

echo "MASTER FLEET LIVENESS TIMER: PASS"
