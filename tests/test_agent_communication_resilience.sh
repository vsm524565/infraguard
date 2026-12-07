
#!/usr/bin/env bash

# InfraGuard Agent Communication Resilience
# Isolated functional tests; no VM or network access required.

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

passed=0
failed=0

# Connection policy for these tests (transport/http.sh): plain HTTP to the
# mock Master is allowed explicitly (ALLOW_PLAIN_HTTP=yes), as on a lab Agent.
TLS_POLICY_DIR="$(mktemp -d)"
trap 'rm -rf -- "$TLS_POLICY_DIR"' EXIT
printf 'ALLOW_PLAIN_HTTP=yes\n' > "$TLS_POLICY_DIR/master-tls.conf"
chmod 0750 "$TLS_POLICY_DIR"
chmod 0640 "$TLS_POLICY_DIR/master-tls.conf"
source "$ROOT/transport/http.sh"
# The transport fixes its trust paths when sourced; point them at this
# test-owned policy (owner = the test user, trust root = its directory).
AGENT_TLS_POLICY_FILE="$TLS_POLICY_DIR/master-tls.conf"
AGENT_TLS_TRUSTED_UID="$(id -u)"
AGENT_TLS_TRUST_ROOT="$TLS_POLICY_DIR"

# Load one real function without executing a script's main().
load_function() {
    local file="$1"
    local name="$2"
    local definition

    definition="$(
        sed -n "/^${name}() {/,/^}/p" "$ROOT/$file"
    )"

    [[ -n "$definition" ]] || return 1
    eval "$definition"
    declare -F "$name" >/dev/null
}

run_test() {
    local description="$1"
    local function="$2"

    if ( "$function" ); then
        echo "PASS: $description"
        ((passed += 1))
    else
        echo "FAIL: $description"
        ((failed += 1))
    fi
}

# Shared mock functions.
log_runtime() { :; }
format_message_json() { printf '{"test":true}\n'; }

test_transport_failure() {
    local rc

    load_function transport/http.sh send_message_http || return 1
    load_function transport/http.sh is_http_delivery_failure || return 1

    curl() {
        [[ " $* " == *" --connect-timeout 5 "* ]] || return 99
        [[ " $* " == *" --max-time 15 "* ]] || return 99
        return 7
    }

    if send_message_http "http://mock" '{}'; then
        return 1
    else
        rc=$?
    fi

    [[ "$rc" -eq 7 ]] &&
    is_http_delivery_failure "$rc"
}

test_http_rejection() {
    load_function transport/http.sh is_http_delivery_failure || return 1
    is_http_delivery_failure 22
}

test_unexpected_transport_failure() {
    load_function transport/http.sh is_http_delivery_failure || return 1

    if is_http_delivery_failure 99; then
        return 1
    fi
    return 0
}

test_heartbeat_delivery_failure() {
    local rc

    load_function agent/send_heartbeat.sh send_agent_heartbeat || return 1
    load_function transport/http.sh is_http_delivery_failure || return 1

    create_agent_heartbeat() { return 0; }
    send_message_http() { return 7; }

    if send_agent_heartbeat "http://mock"; then
        return 1
    else
        rc=$?
    fi

    [[ "$rc" -eq 75 ]]
}

test_heartbeat_signing_failure() {
    local rc

    load_function agent/send_heartbeat.sh send_agent_heartbeat || return 1

    create_agent_heartbeat() { return 1; }
    send_message_http() { return 0; }

    if send_agent_heartbeat "http://mock"; then
        return 1
    else
        rc=$?
    fi

    [[ "$rc" -ne 75 && "$rc" -ne 0 ]]
}

test_diagnostic_delivery_accounting() {
    load_function agent/diagnostic.sh consume_diagnostic_result || return 1
    load_function agent/diagnostic.sh note_diagnostic_failure || return 1

    AGENT_DIAGNOSTIC_DELIVERY_FAILURES=0
    AGENT_DIAGNOSTIC_ENDPOINT="http://mock"
    PENDING_WAITING=0

    declare -A RESULT_METADATA=(
        [component]="cpu"
        [status]="OK"
    )

    create_agent_diagnostic_message() { return 0; }
    send_agent_diagnostic() { return 75; }
    # Unchanged status: nothing kept, only the failure counted.
    note_status() { return 1; }
    keep_pending() { return 1; }

    consume_diagnostic_result || return 1

    [[ "$AGENT_DIAGNOSTIC_DELIVERY_FAILURES" -eq 1 ]]
}

test_all_diagnostics_during_outage() {
    source "$ROOT/core/diagnostics.sh"

    local category
    local attempts=0

    for category in \
        cpu memory disk processes services \
        failed_services network connectivity listening_ports clock
    do
        eval "check_${category}() { return 0; }"
    done

    consume_diagnostic_result() {
        ((attempts += 1))
        return 0
    }

    run_diagnostics || return 1
    [[ "$attempts" -eq 9 ]]
}

test_collector_failure_propagates() {
    local rc
    local attempts=0
    local category

    source "$ROOT/core/diagnostics.sh"

    for category in \
        cpu memory disk processes services \
        failed_services network connectivity listening_ports clock
    do
        eval "check_${category}() { return 0; }"
    done

    check_disk() { return 9; }

    consume_diagnostic_result() {
        ((attempts += 1))
        return 0
    }

    if run_diagnostics; then
        return 1
    else
        rc=$?
    fi

    [[ "$rc" -eq 9 && "$attempts" -eq 2 ]]
}

# A simulated monotonic clock: only the stubbed wait moves it forward.
use_fake_clock() {
    load_function agent/runtime.sh advance_schedule || return 1
    FAKE_NOW=1000
    monotonic_seconds() { MONOTONIC_NOW="$FAKE_NOW"; }
}

test_runtime_continues() {
    load_function agent/runtime.sh run_runtime || return 1
    use_fake_clock || return 1

    RUNNING=true
    AGENT_RUNTIME_INTERVAL=1
    AGENT_DIAGNOSTIC_INTERVAL=1

    local heartbeats=0
    local diagnostics=0

    run_heartbeat() {
        ((heartbeats += 1))
        if (( heartbeats == 1 )); then
            return 75
        fi
        return 0
    }

    run_scheduled_diagnostics() {
        ((diagnostics += 1))
        if (( diagnostics == 1 )); then
            return 75
        fi
        return 0
    }

    wait_for_next_cycle() {
        FAKE_NOW=$(( FAKE_NOW + $1 ))
        if (( heartbeats >= 3 )); then
            RUNNING=false
        fi
        return 0
    }

    record_delivery_failure() { :; }
    record_delivery_success() { :; }
    report_diagnostic_delivery() { :; }

    run_runtime || return 1

    [[ "$heartbeats" -eq 3 &&
       "$diagnostics" -eq 3 ]]
}

test_runtime_stops_on_internal_failure() {
    load_function agent/runtime.sh run_runtime || return 1
    use_fake_clock || return 1

    RUNNING=true
    AGENT_RUNTIME_INTERVAL=1
    AGENT_DIAGNOSTIC_INTERVAL=1

    local rc
    local heartbeats=0

    run_heartbeat() {
        ((heartbeats += 1))
        return 1
    }

    run_scheduled_diagnostics() {
        return 0
    }

    wait_for_next_cycle() { return 0; }
    record_delivery_failure() { :; }
    record_delivery_success() { :; }

    if run_runtime; then
        return 1
    else
        rc=$?
    fi

    [[ "$rc" -eq 1 && "$heartbeats" -eq 1 ]]
}

echo "=== AGENT COMMUNICATION RESILIENCE ==="

run_test "Curl failure preserved with timeouts" test_transport_failure
run_test "HTTP rejection classified" test_http_rejection
run_test "Unknown transport error not classified as recoverable" test_unexpected_transport_failure
run_test "Heartbeat delivery maps to recoverable status" test_heartbeat_delivery_failure
run_test "Heartbeat signing failure remains fatal" test_heartbeat_signing_failure
run_test "Diagnostic delivery failure counted" test_diagnostic_delivery_accounting
run_test "All nine diagnostics attempted during outage" test_all_diagnostics_during_outage
run_test "Collector failure propagates" test_collector_failure_propagates
run_test "Runtime continues after recoverable failures" test_runtime_continues
run_test "Runtime stops on internal failure" test_runtime_stops_on_internal_failure

echo
echo "=== RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"

if (( failed != 0 )); then
    exit 1
fi

echo "AGENT COMMUNICATION RESILIENCE: PASS"
