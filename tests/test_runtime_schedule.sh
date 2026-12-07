#!/usr/bin/env bash

# InfraGuard — Agent cycles keep to their schedule (finding 13).
# The real runtime loop runs against a simulated monotonic clock: only
# the simulated work and the stubbed sleep move it forward, so a test
# hour runs in milliseconds.

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf -- "$WORK"' EXIT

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

load_functions() {
    local name

    for name in "$@"; do
        eval "$(sed -n "/^${name}() {/,/^}/p" "$ROOT/agent/runtime.sh")"
        declare -F "$name" > /dev/null || { echo "missing: $name"; exit 1; }
    done
}

load_functions log_level_rank log_runtime monotonic_seconds advance_schedule \
    run_runtime initialize_runtime

# Connection policy for these tests (transport/http.sh): plain HTTP to the
# mock Master is allowed explicitly (ALLOW_PLAIN_HTTP=yes), as on a lab Agent.
TLS_POLICY_DIR="$WORK/tls-policy"
mkdir -p "$TLS_POLICY_DIR"
printf 'ALLOW_PLAIN_HTTP=yes\n' > "$TLS_POLICY_DIR/master-tls.conf"
chmod 0750 "$TLS_POLICY_DIR"
chmod 0640 "$TLS_POLICY_DIR/master-tls.conf"
source "$ROOT/transport/http.sh"
# The transport fixes its trust paths when sourced; point them at this
# test-owned policy (owner = the test user, trust root = its directory).
AGENT_TLS_POLICY_FILE="$TLS_POLICY_DIR/master-tls.conf"
AGENT_TLS_TRUSTED_UID="$(id -u)"
AGENT_TLS_TRUST_ROOT="$TLS_POLICY_DIR"

REAL_MONOTONIC="$(declare -f monotonic_seconds)"

record_delivery_success() { :; }
record_delivery_failure() { :; }
report_diagnostic_delivery() { :; }

# Simulated clock and work.
monotonic_seconds() { MONOTONIC_NOW="$FAKE_NOW"; }

HEARTBEAT_WORK=0
DIAGNOSTIC_WORK=0
STOP_AT=0

run_heartbeat() {
    echo "$FAKE_NOW" >> "$WORK/heartbeats"
    FAKE_NOW=$(( FAKE_NOW + HEARTBEAT_WORK ))
}

run_scheduled_diagnostics() {
    echo "$FAKE_NOW" >> "$WORK/diagnostics"
    FAKE_NOW=$(( FAKE_NOW + DIAGNOSTIC_WORK ))
    AGENT_DIAGNOSTIC_ATTEMPTS=9
}

wait_for_next_cycle() {
    echo "$1" >> "$WORK/waits"
    FAKE_NOW=$(( FAKE_NOW + $1 ))
    (( FAKE_NOW < STOP_AT )) || RUNNING=false
}

run_for() {
    rm -f "$WORK/heartbeats" "$WORK/diagnostics" "$WORK/waits"
    RUNNING=true
    AGENT_LOG_LEVEL="INFO"
    FAKE_NOW=1000
    STOP_AT=$(( 1000 + $1 ))
    run_runtime > "$WORK/run.log"
}

# Differences between consecutive start times, as one sorted unique list.
gaps() {
    awk 'NR > 1 { print $1 - prev } { prev = $1 }' "$1" | sort -nu | tr '\n' ' '
}

echo "=== RUNTIME SCHEDULE ==="

# 1 — Defaults (60 s / 300 s) with realistic work times: no drift.
#     The run stops when the clock reaches 4600, so that slot is not run.
AGENT_RUNTIME_INTERVAL=60
AGENT_DIAGNOSTIC_INTERVAL=300
HEARTBEAT_WORK=1
DIAGNOSTIC_WORK=3
run_for 3600

if [[ "$(gaps "$WORK/heartbeats")" == "60 " &&
      "$(wc -l < "$WORK/heartbeats")" -eq 60 &&
      "$(head -1 "$WORK/heartbeats")" == "1000" &&
      "$(tail -1 "$WORK/heartbeats")" == "4540" ]]; then
    pass "Heartbeats every 60 s for an hour, work time not added (60 at 1000..4540)"
else
    fail "Heartbeats every 60 s for an hour, work time not added"
    echo "  gaps: $(gaps "$WORK/heartbeats") count: $(wc -l < "$WORK/heartbeats")"
fi

if [[ "$(gaps "$WORK/diagnostics")" == "300 " &&
      "$(wc -l < "$WORK/diagnostics")" -eq 12 ]]; then
    pass "Diagnostics every 300 s exactly (12 in an hour)"
else
    fail "Diagnostics every 300 s exactly (12 in an hour)"
    echo "  gaps: $(gaps "$WORK/diagnostics") count: $(wc -l < "$WORK/diagnostics")"
fi

if ! grep -q 'running late' "$WORK/run.log" &&
   [[ "$(grep -c . "$WORK/run.log")" -eq 12 ]]; then
    pass "On schedule: one summary line per diagnostic cycle, no warnings"
else
    fail "On schedule: one summary line per diagnostic cycle, no warnings"
    cat "$WORK/run.log"
fi

# 2 — Test intervals (30 s / 60 s): the 63 s gap from the lab is gone.
AGENT_RUNTIME_INTERVAL=30
AGENT_DIAGNOSTIC_INTERVAL=60
HEARTBEAT_WORK=1
DIAGNOSTIC_WORK=2
run_for 600

if [[ "$(gaps "$WORK/heartbeats")" == "30 " &&
      "$(gaps "$WORK/diagnostics")" == "60 " ]]; then
    pass "Test intervals: heartbeats every 30 s, diagnostics every 60 s"
else
    fail "Test intervals: heartbeats every 30 s, diagnostics every 60 s"
    echo "  heartbeat gaps: $(gaps "$WORK/heartbeats") diagnostic gaps: $(gaps "$WORK/diagnostics")"
fi

# 3 — A diagnostic cycle longer than the heartbeat interval: missed
#     heartbeat slots are skipped (no burst) and the schedule recovers.
AGENT_RUNTIME_INTERVAL=60
AGENT_DIAGNOSTIC_INTERVAL=300
HEARTBEAT_WORK=1
DIAGNOSTIC_WORK=130
run_for 1200

# After the first slow cycle (1001-1131) the late heartbeat runs once at
# 1131, the 1120 slot is skipped, and the next is back on 1180.
if [[ "$(sed -n 2,3p "$WORK/heartbeats" | tr '\n' ' ')" == "1131 1180 " ]] &&
   [[ "$(awk 'NR > 1 && $1 - prev < 30 { bad = 1 } { prev = $1 } END { print bad + 0 }' "$WORK/heartbeats")" == "0" ]] &&
   [[ "$(gaps "$WORK/diagnostics")" == "300 " ]] &&
   grep -q '\[WARN\] Heartbeat running late; skipped 1 scheduled run(s) (interval 60s).' "$WORK/run.log"; then
    pass "Slow diagnostics: late heartbeat runs once, missed slot skipped, back on schedule"
else
    fail "Slow diagnostics: late heartbeat runs once, missed slot skipped, back on schedule"
    tr '\n' ' ' < "$WORK/heartbeats"; echo; cat "$WORK/run.log"
fi

# 4 — Diagnostics slower than their own interval: skipped, not stacked.
AGENT_RUNTIME_INTERVAL=60
AGENT_DIAGNOSTIC_INTERVAL=60
HEARTBEAT_WORK=0
DIAGNOSTIC_WORK=150
run_for 600

if [[ "$(gaps "$WORK/diagnostics")" == "180 " ]] &&
   grep -q '\[WARN\] Diagnostics running late; skipped 2 scheduled cycle(s) (interval 60s).' "$WORK/run.log"; then
    pass "Diagnostics slower than their interval run at the next free slot, with a warning"
else
    fail "Diagnostics slower than their interval run at the next free slot, with a warning"
    echo "  gaps: $(gaps "$WORK/diagnostics")"; cat "$WORK/run.log"
fi

# 5 — The loop sleeps only when nothing is due (no zero-second sleeps).
if ! grep -qx '0' "$WORK/waits" && ! grep -q -- '-' "$WORK/waits"; then
    pass "No zero or negative sleeps"
else
    fail "No zero or negative sleeps"
fi

# 6 — The schedule never reads the wall clock, so a clock step by chrony
#     (possible since the Agent may start before time sync) cannot move it.
if ! sed -n '/^run_runtime() {/,/^}/p' "$ROOT/agent/runtime.sh" | grep -q 'date'; then
    pass "Scheduling does not use the wall clock"
else
    fail "Scheduling does not use the wall clock"
fi

# 7 — The real monotonic clock: whole seconds from /proc/uptime.
eval "$REAL_MONOTONIC"
printf '12345.67 99999.00\n' > "$WORK/uptime"
AGENT_UPTIME_FILE="$WORK/uptime"

if monotonic_seconds && [[ "$MONOTONIC_NOW" == "12345" ]]; then
    pass "Monotonic clock reads whole seconds from /proc/uptime"
else
    fail "Monotonic clock reads whole seconds from /proc/uptime"
fi

AGENT_UPTIME_FILE="/proc/uptime"
monotonic_seconds
first="$MONOTONIC_NOW"
sleep 1
monotonic_seconds

if [[ "$first" =~ ^[0-9]+$ ]] && (( MONOTONIC_NOW >= first + 1 )); then
    pass "Real /proc/uptime advances"
else
    fail "Real /proc/uptime advances"
fi

# 8 — Start-up refuses intervals the loop cannot use.
report_clock_at_start() { :; }
initialize_agent_identity() { :; }
INFRAGUARD_MASTER_ENDPOINT="http://master:8080"
AGENT_RUNTIME_ID="x"
AGENT_RUNTIME_HOSTNAME="x"
AGENT_RUNTIME_VERSION="x"

for pair in "60s 300" "0 300" "60 -5" "60 " "060 300"; do
    read -r AGENT_RUNTIME_INTERVAL AGENT_DIAGNOSTIC_INTERVAL <<< "$pair"
    AGENT_DIAGNOSTIC_INTERVAL="${AGENT_DIAGNOSTIC_INTERVAL:-}"

    if ! initialize_runtime > "$WORK/init.log" 2>&1 &&
       grep -q '\[ERROR\] RUNTIME_INTERVAL and DIAGNOSTIC_INTERVAL must be whole seconds' "$WORK/init.log"; then
        pass "Start-up refuses intervals '$pair'"
    else
        fail "Start-up refuses intervals '$pair'"
    fi
done

AGENT_RUNTIME_INTERVAL=60
AGENT_DIAGNOSTIC_INTERVAL=300

if initialize_runtime > "$WORK/init.log" 2>&1; then
    pass "Start-up accepts 60 and 300"
else
    fail "Start-up accepts 60 and 300"
    cat "$WORK/init.log"
fi

echo
echo "=== RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"

if (( failed != 0 )); then
    exit 1
fi

echo "RUNTIME SCHEDULE: PASS"
