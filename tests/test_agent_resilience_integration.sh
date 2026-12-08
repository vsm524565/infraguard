
#!/usr/bin/env bash

# InfraGuard Agent resilience integration tests.
# Real message signing and diagnostic pipeline; mocked HTTP delivery.

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf -- "$WORK"' EXIT

chmod 700 "$WORK"

export INFRAGUARD_CONFIG_DIR="$WORK/config"
export INFRAGUARD_STATE_DIR="$WORK/state"
mkdir -m 700 "$WORK/state"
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

# The test-owned policy enables HTTP only for calls to the mocked Master.
AGENT_TLS_POLICY_FILE="$WORK/master-tls.conf"
AGENT_TLS_TRUSTED_UID="$(id -u)"
AGENT_TLS_TRUST_ROOT="$WORK"
printf 'ALLOW_PLAIN_HTTP=yes\n' > "$AGENT_TLS_POLICY_FILE"
chmod 0640 "$AGENT_TLS_POLICY_FILE"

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

# Verify a sent message the way the Master does: rebuild the canonical
# form from the JSON itself (not from the Agent's variables, which
# belong to the newest message when kept results are resent) and check
# the Ed25519 signature. Prints "<type> <status>" for counting.
verify_sent_message() {
    local payload="$1"
    local summary

    summary="$(
        printf '%s' "$payload" | python3 -c '
import base64, json, sys
m = json.load(sys.stdin)
fields = [m["protocol_version"], m["message_type"], m["message_id"], m["agent_id"], m["timestamp"]]
if m["message_type"] == "heartbeat":
    fields += [m["payload"]["hostname"], m["payload"]["agent_version"]]
    status = "-"
else:
    if m["protocol_version"] == "2":
        fields.append(m["sequence"])
    r = m["payload"]["result"]
    mt = r["metrics"]; metrics = ",".join(json.dumps(str(k)) + ":" + json.dumps(str(mt[k])) for k in sorted(mt))
    fields += [r["component"], r["timestamp"], r["status"], metrics]
    status = r["status"]
open(sys.argv[1], "w").write("|".join(fields))
open(sys.argv[2], "wb").write(base64.b64decode(m["authentication"]["signature"]))
print(m["message_type"], status, m.get("sequence", "-"))
' "$WORK/canonical" "$WORK/signature"
    )" || return 1

    openssl pkeyutl -verify -rawin -pubin -inkey "$PUBKEY" \
        -sigfile "$WORK/signature" -in "$WORK/canonical" >/dev/null 2>&1 || return 1

    printf '%s\n' "$summary"
}

# Replace only external HTTP delivery, not message creation/signing.
curl() {
    local payload=""
    local summary type status sequence

    while (( $# > 0 )); do
        case "$1" in
            --data-binary)
                [[ "$2" == "@-" ]] || return 99
                payload="$(cat)"
                shift 2
                ;;
            *)
                shift
                ;;
        esac
    done

    [[ -n "$payload" ]] || return 99

    summary="$(verify_sent_message "$payload")" || return 99
    read -r type status sequence <<< "$summary"

    printf 'request\n' >> "$COUNTS"

    if [[ "$type" == "heartbeat" ]]; then
        printf 'heartbeat\n' >> "$COUNTS"
    else
        printf 'diagnostic\n' >> "$COUNTS"
        printf '%s\n' "$sequence" >> "$WORK/sequences.log"

        if [[ "$status" == "CRITICAL" ]]; then
            printf 'critical\n' >> "$COUNTS"
        fi
    fi

    if [[ "$TRANSPORT_MODE" == "offline" ]]; then
        printf 'curl: (7) Failed to connect\n000'
        return 7
    fi

    printf '200'
    return 0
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

# Scenario 2: During an outage the first failure keeps the result, and
# the rest of the cycle queues behind it without further attempts. On
# the first cycle every status is new, so all nine are kept.
if run_agent_diagnostic "$ENDPOINT" >/dev/null 2>&1; then
    fail "Offline diagnostics report incomplete delivery"
else
    rc=$?
    kept=("$INFRAGUARD_STATE_DIR"/pending/*.json)
    if (( rc == 75 && $(count diagnostic) == 1 && ${#kept[@]} == 9 &&
          AGENT_DIAGNOSTIC_DELIVERY_FAILURES == 9 )); then
        pass "Outage: one attempt, nine changed results kept, nine failures counted"
    else
        fail "Outage: one attempt, nine changed results kept ($(count diagnostic) attempts, ${#kept[@]} kept)"
    fi
fi

# Scenario 3: A second outage cycle with the same statuses keeps nothing
# new and sends nothing: the kept results still go first.
if ! run_agent_diagnostic "$ENDPOINT" >/dev/null 2>&1 &&
   (( $(count diagnostic) == 2 )); then
    kept=("$INFRAGUARD_STATE_DIR"/pending/*.json)
    if (( ${#kept[@]} == 9 )); then
        pass "Unchanged results during an outage are not kept"
    else
        fail "Unchanged results during an outage are not kept (${#kept[@]} kept)"
    fi
else
    fail "Unchanged results during an outage are not kept"
fi

# Scenario 4: Delivery becomes available without changing identity.
TRANSPORT_MODE="online"

if send_agent_heartbeat "$ENDPOINT" >/dev/null 2>&1 &&
   [[ "$(count heartbeat)" -eq 2 ]]; then
    pass "Authenticated heartbeat succeeds after recovery"
else
    fail "Authenticated heartbeat succeeds after recovery"
fi

# Scenario 5: After recovery the nine kept results go first, then the
# nine new ones; every sequence is higher than the one before.
if run_agent_diagnostic "$ENDPOINT" >/dev/null 2>&1 &&
   [[ "$(count diagnostic)" -eq 20 ]] &&
   [[ -z "$(ls -A "$INFRAGUARD_STATE_DIR/pending")" ]] &&
   (( PENDING_DELIVERED == 9 && $(count critical) == 2 )) &&
   tail -18 "$WORK/sequences.log" | sort -n -c 2>/dev/null &&
   [[ "$(tail -18 "$WORK/sequences.log" | sort -u | wc -l)" == 18 ]]; then
    pass "Recovery: nine kept results delivered first, then nine new, sequences increasing"
else
    fail "Recovery: nine kept results delivered first, then nine new (PENDING_DELIVERED=${PENDING_DELIVERED:-})"
fi

# Scenario 6: Every request was signed and JSON-validated.
if (( $(count request) == 22 )); then
    pass "Twenty-two requests validated and signed"
else
    fail "Twenty-two requests validated and signed ($(count request))"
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
