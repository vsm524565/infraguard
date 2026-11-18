
#!/usr/bin/env bash

# InfraGuard Agent resilience integration tests.
# Real message signing and diagnostic pipeline; mocked HTTP delivery.

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf -- "$WORK"' EXIT

chmod 700 "$WORK"

export INFRAGUARD_CONFIG_DIR="$WORK/config"
mkdir -m 700 "$INFRAGUARD_CONFIG_DIR"

AGENT_ID="11111111-2222-4333-8444-555555555555"

printf 'AGENT_ID=%s\n' "$AGENT_ID" \
    > "$INFRAGUARD_CONFIG_DIR/agent.conf"

chmod 600 "$INFRAGUARD_CONFIG_DIR/agent.conf"

openssl genpkey -algorithm Ed25519 \
    -out "$INFRAGUARD_CONFIG_DIR/agent.key" \
    >/dev/null 2>&1 || exit 1

chmod 600 "$INFRAGUARD_CONFIG_DIR/agent.key"

PUBKEY="$WORK/agent.pub"

openssl pkey \
    -in "$INFRAGUARD_CONFIG_DIR/agent.key" \
    -pubout -out "$PUBKEY" \
    >/dev/null 2>&1 || exit 1

source "$ROOT/agent/heartbeat.sh"
source "$ROOT/agent/send_heartbeat.sh"
source "$ROOT/agent/diagnostic.sh"
source "$ROOT/agent/send_diagnostic.sh"

# Sourced modules may enable errexit; tests handle failures explicitly.
set +e

initialize_agent_identity || exit 1

passed=0
failed=0
# The transport runs curl inside $( ... ), a subshell, so the mocked curl
# records each request in a file instead of in shell variables.
COUNTS="$WORK/requests.log"
: > "$COUNTS"

count() {
    local n
    n="$(grep -cx -- "$1" "$COUNTS" 2>/dev/null)"
    echo "${n:-0}"
}
TRANSPORT_MODE="offline"

pass() {
    echo "PASS: $1"
    ((passed += 1))
}

fail() {
    echo "FAIL: $1" >&2
    ((failed += 1))
}

# Verify that the signature matches the real canonical message.
verify_current_signature() {
    local canonical=""
    local metrics_json=""
    local metric
    local name_json
    local value_json
    local count=0

    if [[ "$MESSAGE_TYPE" == "heartbeat" ]]; then
        canonical="$(
            canonicalize_heartbeat \
                "$MESSAGE_ID" \
                "$MESSAGE_AGENT_ID" \
                "$MESSAGE_TIMESTAMP" \
                "$AGENT_RUNTIME_HOSTNAME" \
                "$AGENT_RUNTIME_VERSION"
        )" || return 1

    elif [[ "$MESSAGE_TYPE" == "diagnostic_result" ]]; then
        while IFS= read -r metric; do
            name_json="$(
                printf '%s' "$metric" | json_escape
            )" || return 1

            value_json="$(
                printf '%s' "${RESULT_METRICS[$metric]}" | json_escape
            )" || return 1

            if (( count > 0 )); then
                metrics_json+=","
            fi

            metrics_json+="$name_json:$value_json"
            ((count += 1))
        done < <(
            printf '%s\n' "${!RESULT_METRICS[@]}" |
                LC_ALL=C sort
        )

        canonical="$(
            canonicalize_diagnostic_result \
                "$MESSAGE_ID" \
                "$MESSAGE_AGENT_ID" \
                "$MESSAGE_TIMESTAMP" \
                "${RESULT_METADATA[component]}" \
                "${RESULT_METADATA[timestamp]}" \
                "${RESULT_METADATA[status]}" \
                "$metrics_json"
        )" || return 1
    else
        return 1
    fi

    printf '%s' "$canonical" > "$WORK/canonical" || return 1

    printf '%s' "$MESSAGE_SIGNATURE" |
        base64 -d > "$WORK/signature" || return 1

    openssl pkeyutl \
        -verify \
        -rawin \
        -pubin \
        -inkey "$PUBKEY" \
        -sigfile "$WORK/signature" \
        -in "$WORK/canonical" \
        >/dev/null 2>&1
}

# Replace only external HTTP delivery, not message creation/signing.
curl() {
    local payload=""
    local rc=0

    while (( $# > 0 )); do
        case "$1" in
            --data)
                payload="$2"
                shift 2
                ;;
            *)
                shift
                ;;
        esac
    done

    [[ -n "$payload" ]] || return 99

    printf '%s' "$payload" |
        python3 -m json.tool >/dev/null || return 99

    verify_current_signature || return 99

    printf 'request\n' >> "$COUNTS"

    if [[ "$MESSAGE_TYPE" == "heartbeat" ]]; then
        printf 'heartbeat\n' >> "$COUNTS"
    else
        printf 'diagnostic\n' >> "$COUNTS"

        if [[ "${RESULT_METADATA[status]}" == "CRITICAL" ]]; then
            printf 'critical\n' >> "$COUNTS"
        fi
    fi

    if [[ "$TRANSPORT_MODE" == "offline" ]]; then
        return 7
    fi

    printf '{"status":"accepted","authenticated":true}\n'
    return "$rc"
}

# Produce deterministic monitoring results without probing the host.
collect() {
    local component="$1"
    local status="${2:-OK}"

    create_result "$component" "$RUN_TIMESTAMP" "$status"
    set_result_metric "integration_test" "true"
}

check_cpu() { collect cpu; }
check_memory() { collect memory; }
check_disk() { collect disk; }
check_processes() { collect processes; }
check_services() { return 0; }
check_failed_services() { collect services; }
check_network() { collect network WARNING; }
check_connectivity() { collect connectivity CRITICAL; }
check_listening_ports() { collect ports; }
check_clock() { collect clock; }

ENDPOINT="http://mock-master:8080/api/v1/messages"

echo "=== AGENT RESILIENCE INTEGRATION ==="

# Scenario 1: A real signed heartbeat fails delivery.
if send_agent_heartbeat "$ENDPOINT" >/dev/null 2>&1; then
    fail "Offline heartbeat returns recoverable failure"
else
    rc=$?
    if (( rc == 75 && $(count heartbeat) == 1 )); then
        pass "Offline heartbeat signed and classified as recoverable"
    else
        fail "Offline heartbeat signed and classified as recoverable"
    fi
fi

# Scenario 2: All nine signed diagnostics are attempted.
if run_agent_diagnostic "$ENDPOINT" >/dev/null 2>&1; then
    fail "Offline diagnostics report incomplete delivery"
else
    rc=$?
    if (( rc == 75 && $(count diagnostic) == 9 )); then
        pass "Nine signed diagnostics attempted during outage"
    else
        fail "Nine signed diagnostics attempted during outage"
    fi
fi

# Scenario 3: CRITICAL monitoring status is not a fatal error.
if (( $(count critical) == 1 )); then
    pass "CRITICAL connectivity result remains valid"
else
    fail "CRITICAL connectivity result remains valid"
fi

# Scenario 4: Delivery becomes available without changing identity.
TRANSPORT_MODE="online"

if send_agent_heartbeat "$ENDPOINT" >/dev/null 2>&1 &&
   [[ "$(count heartbeat)" -eq 2 ]]; then
    pass "Authenticated heartbeat succeeds after recovery"
else
    fail "Authenticated heartbeat succeeds after recovery"
fi

# Scenario 5: Diagnostics resume successfully.
if run_agent_diagnostic "$ENDPOINT" >/dev/null 2>&1 &&
   [[ "$(count diagnostic)" -eq 18 ]]; then
    pass "All nine diagnostics delivered after recovery"
else
    fail "All nine diagnostics delivered after recovery"
fi

# Scenario 6: Every request was signed and JSON-validated.
if (( $(count request) == 20 )); then
    pass "Twenty requests validated and signed"
else
    fail "Twenty requests validated and signed"
fi

# Scenario 7: Missing private key blocks message transmission.
before="$(count request)"

mv "$INFRAGUARD_CONFIG_DIR/agent.key" \
   "$INFRAGUARD_CONFIG_DIR/agent.key.saved"

if send_agent_heartbeat "$ENDPOINT" >/dev/null 2>&1; then
    fail "Missing private key rejected"
else
    rc=$?
    if (( rc != 0 && rc != 75 && $(count request) == before )); then
        pass "Missing private key rejected before transmission"
    else
        fail "Missing private key rejected before transmission"
    fi
fi

mv "$INFRAGUARD_CONFIG_DIR/agent.key.saved" \
   "$INFRAGUARD_CONFIG_DIR/agent.key"

# Scenario 8: A collector execution failure remains fatal.
check_disk() { return 9; }

before="$(count diagnostic)"

if run_agent_diagnostic "$ENDPOINT" >/dev/null 2>&1; then
    fail "Collector execution failure propagated"
else
    rc=$?
    if (( rc == 9 && $(count diagnostic) == before + 2 )); then
        pass "Collector failure propagated after two categories"
    else
        fail "Collector failure propagated after two categories"
    fi
fi

echo
echo "=== RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"

if (( failed != 0 )); then
    exit 1
fi

echo "AGENT RESILIENCE INTEGRATION: PASS"
