#!/usr/bin/env bash

# InfraGuard Agent — runtime logging and clean shutdown.
# Real runtime and transport functions; curl, heartbeats and diagnostics
# are simulated. No network, VM or systemd access is needed.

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

# Load real functions without running a script's main().
load_functions() {
    local file="$1"
    shift

    local name
    local definition

    for name in "$@"; do
        definition="$(sed -n "/^${name}() {/,/^}/p" "$ROOT/$file")"

        if [[ -z "$definition" ]]; then
            echo "FAIL: ${name}() not found in $file" >&2
            exit 1
        fi

        eval "$definition"
    done
}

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

load_functions agent/runtime.sh \
    log_level_rank \
    log_runtime \
    record_delivery_failure \
    record_delivery_success \
    report_diagnostic_delivery \
    handle_shutdown \
    wait_for_next_cycle \
    advance_schedule \
    run_runtime

# A simulated monotonic clock: only a stubbed wait moves it forward.
monotonic_seconds() { MONOTONIC_NOW="$FAKE_NOW"; }

reset_state() {
    RUNNING=true
    SLEEP_PID=""
    AGENT_LOG_LEVEL="INFO"
    DELIVERY_STATE="ok"
    DELIVERY_FAILED_SINCE=0
    DELIVERY_FAILED_COUNT=0
    DELIVERY_LAST_REMINDER=0
    DELIVERY_REMINDER_INTERVAL=600
    AGENT_RUNTIME_INTERVAL=1
    AGENT_DIAGNOSTIC_INTERVAL=1
    FAKE_NOW=1000
    TRANSPORT_LAST_ERROR=""
}

echo "=== AGENT TRANSPORT OUTPUT ==="

# 1 — Success prints nothing (no Master reply in the journal).
curl() { printf '200'; return 0; }

if out="$(send_message_http "http://mock" '{}' 2>&1)" && [[ -z "$out" ]]; then
    pass "Successful delivery prints nothing"
else
    fail "Successful delivery prints nothing"
fi

# 2 — Connectivity failure is summarised in one line, without printing.
curl() {
    printf 'curl: (7) Failed to connect to 192.168.56.105 port 8080 after 0 ms: Could not connect to server\n000'
    return 7
}

out="$(send_message_http "http://mock" '{}' 2>&1; printf '|%s' "$TRANSPORT_LAST_ERROR")"

if [[ "$out" == "|Connectivity failure (curl exit=7): Failed to connect to 192.168.56.105 port 8080 after 0 ms: Could not connect to server" ]]; then
    pass "Connectivity failure recorded, nothing printed"
else
    fail "Connectivity failure recorded, nothing printed ($out)"
fi

# 3 — HTTP rejection keeps the status code.
curl() {
    printf 'curl: (22) The requested URL returned error: 403\n403'
    return 22
}

send_message_http "http://mock" '{}' >/dev/null 2>&1

if [[ "$TRANSPORT_LAST_ERROR" == "Rejected by Master (HTTP 403)" ]]; then
    pass "HTTP rejection recorded with status code"
else
    fail "HTTP rejection recorded with status code ($TRANSPORT_LAST_ERROR)"
fi

unset -f curl

echo
echo "=== AGENT RUNTIME LOGGING ==="

# 4 — Timestamps are UTC with a Z suffix.
reset_state

if [[ "$(log_runtime INFO "x")" =~ ^\[[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\]\ \[INFO\]\ x$ ]]; then
    pass "Log lines use UTC ISO time with Z"
else
    fail "Log lines use UTC ISO time with Z"
fi

# 5 — DEBUG is hidden at the default level and shown when enabled.
reset_state

if [[ -z "$(log_runtime DEBUG "hidden")" ]] &&
   AGENT_LOG_LEVEL=DEBUG && [[ -n "$(log_runtime DEBUG "shown")" ]]; then
    pass "Log level filters DEBUG lines"
else
    fail "Log level filters DEBUG lines"
fi

# 6 — An outage logs one WARN at the start and one INFO at recovery,
#     however many deliveries fail in between.
reset_state

{
    record_delivery_failure 1 "heartbeat: Connectivity failure"
    record_delivery_failure 8 "cpu: Connectivity failure"
    record_delivery_failure 1 "heartbeat: Connectivity failure"
    record_delivery_success
    record_delivery_success
} > "$WORK/outage.log"

if [[ "$(grep -c . "$WORK/outage.log")" == "2" ]] &&
   grep -q '\[WARN\] Master delivery failing: heartbeat: Connectivity failure' "$WORK/outage.log" &&
   grep -q '\[INFO\] Master delivery restored after [0-9]*s (10 failed deliveries)' "$WORK/outage.log"; then
    pass "Outage logged once at start and once at recovery"
else
    fail "Outage logged once at start and once at recovery"
    cat "$WORK/outage.log"
fi

# 7 — A long outage adds a reminder every DELIVERY_REMINDER_INTERVAL.
reset_state
DELIVERY_REMINDER_INTERVAL=0

{
    record_delivery_failure 1 "first"
    record_delivery_failure 1 "second"
} > "$WORK/reminder.log"

if grep -q 'still failing after [0-9]*s (2 failed deliveries): second' "$WORK/reminder.log"; then
    pass "Long outage logs a periodic reminder"
else
    fail "Long outage logs a periodic reminder"
fi

# 8 — Partly delivered diagnostics warn every cycle without entering the
#     outage state (the Master is reachable).
reset_state
AGENT_DIAGNOSTIC_ATTEMPTS=8
AGENT_DIAGNOSTIC_DELIVERY_FAILURES=1
AGENT_DIAGNOSTIC_FIRST_ERROR="ports: Rejected by Master (HTTP 400)"

out="$(report_diagnostic_delivery)"

if [[ "$out" == *"[WARN] Diagnostics partly delivered: 7/8. First error: ports: Rejected by Master (HTTP 400)."* ]] &&
   [[ "$DELIVERY_STATE" == "ok" ]]; then
    pass "Partial delivery warned without marking an outage"
else
    fail "Partial delivery warned without marking an outage"
fi

# 9 — A full diagnostic outage logs one WARN and no ERROR (finding 12).
reset_state

run_heartbeat() { TRANSPORT_LAST_ERROR="Connectivity failure"; return 75; }

run_scheduled_diagnostics() {
    AGENT_DIAGNOSTIC_ATTEMPTS=8
    AGENT_DIAGNOSTIC_DELIVERY_FAILURES=8
    AGENT_DIAGNOSTIC_FIRST_ERROR="cpu: Connectivity failure"
    return 75
}

cycles=0
wait_for_next_cycle() {
    FAKE_NOW=$((FAKE_NOW + $1))
    cycles=$((cycles + 1))
    (( cycles < 3 )) || RUNNING=false
}

run_runtime > "$WORK/run.log"

if [[ "$(grep -c . "$WORK/run.log")" == "1" ]] &&
   grep -q '\[WARN\] Master delivery failing' "$WORK/run.log" &&
   ! grep -q '\[ERROR\]' "$WORK/run.log"; then
    pass "Three outage cycles produce one WARN and no ERROR"
else
    fail "Three outage cycles produce one WARN and no ERROR"
    cat "$WORK/run.log"
fi

# 10 — A healthy cycle logs one summary line; heartbeats stay quiet.
reset_state

run_heartbeat() { return 0; }
run_scheduled_diagnostics() { AGENT_DIAGNOSTIC_ATTEMPTS=8; return 0; }
wait_for_next_cycle() { RUNNING=false; }

run_runtime > "$WORK/healthy.log"

if [[ "$(grep -c . "$WORK/healthy.log")" == "1" ]] &&
   grep -q '\[INFO\] Diagnostics delivered: 8/8.' "$WORK/healthy.log"; then
    pass "Healthy cycle logs one summary line"
else
    fail "Healthy cycle logs one summary line"
    cat "$WORK/healthy.log"
fi

# 11 — A child killed by the stop signal is a normal stop, not a fault.
reset_state

run_heartbeat() { RUNNING=false; return 143; }

if run_runtime > "$WORK/stop.log" && ! grep -q '\[ERROR\]' "$WORK/stop.log"; then
    pass "Failure during a requested stop exits cleanly"
else
    fail "Failure during a requested stop exits cleanly"
fi

unset -f run_heartbeat run_scheduled_diagnostics wait_for_next_cycle

# Tests 9-11 replaced wait_for_next_cycle; load the real one again.
load_functions agent/runtime.sh wait_for_next_cycle handle_shutdown

# 12 — SIGTERM during the wait between cycles: the Agent stops at once
#      and exits 0 (it used to exit 143, finding 20).
cat > "$WORK/stop_test.sh" <<EOF
set -o errexit -o nounset -o pipefail
$(declare -f log_level_rank log_runtime handle_shutdown wait_for_next_cycle)
RUNNING=true
SLEEP_PID=""
AGENT_LOG_LEVEL=INFO
trap handle_shutdown SIGTERM
wait_for_next_cycle 30
[[ "\$RUNNING" == "false" ]]
EOF

started="$(date +%s)"
bash "$WORK/stop_test.sh" > "$WORK/stop_signal.log" 2>&1 &
pid=$!
sleep 0.5
kill -TERM "$pid"
wait "$pid"
rc=$?
elapsed=$(( $(date +%s) - started ))

if (( rc == 0 && elapsed < 5 )) &&
   grep -q 'Shutdown signal received' "$WORK/stop_signal.log"; then
    pass "SIGTERM between cycles stops at once with exit 0"
else
    fail "SIGTERM between cycles stops at once with exit 0 (rc=$rc, ${elapsed}s)"
fi

echo
echo "=== RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"

if (( failed != 0 )); then
    exit 1
fi

echo "AGENT RUNTIME LOGGING: PASS"
