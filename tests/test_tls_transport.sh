#!/usr/bin/env bash

# InfraGuard Agent → Master transport policy (transport/http.sh) over
# real loopback TLS with generated keys. No network beyond 127.0.0.1,
# no root, no system trust store.

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d)"
PIDS=()
cleanup() {
    local pid
    for pid in "${PIDS[@]}"; do kill "$pid" 2>/dev/null; wait "$pid" 2>/dev/null; done
    rm -rf -- "$WORK"
}
trap cleanup EXIT

passed=0
failed=0
pass() { echo "PASS: $1"; passed=$((passed + 1)); }
fail() { echo "FAIL: $1"; failed=$((failed + 1)); }
check() { if [[ "$2" == "$3" ]]; then pass "$1"; else fail "$1 (expected '$2', got '$3')"; fi; }

PY="$(command -v python3)"
cd "$WORK" || exit 1

# ---------------------------------------------------------------- keys
gen() { openssl "$@" >/dev/null 2>&1 || { echo "openssl $1 failed" >&2; exit 1; }; }
san_ext() { printf 'subjectAltName=%s\nbasicConstraints=CA:FALSE\n' "$1" > "$2"; }

gen req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=test-ca -keyout ca.key -out ca.crt \
    -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign
gen req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=other-ca -keyout other-ca.key -out other-ca.crt \
    -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign

leaf() {  # leaf NAME SAN [x509 date options...]
    local name="$1" san="$2"; shift 2
    gen req -newkey rsa:2048 -nodes -subj "/CN=$name" -keyout "$name.key" -out "$name.csr"
    san_ext "$san" "$name.ext"
    gen x509 -req -in "$name.csr" -CA ca.crt -CAkey ca.key -CAcreateserial -extfile "$name.ext" \
        -out "$name.crt" "$@"
}
leaf good "DNS:localhost,IP:127.0.0.1" -days 2
leaf wronghost "DNS:other.example" -days 2
leaf expired "DNS:localhost,IP:127.0.0.1" -not_before 20200101000000Z -not_after 20200102000000Z
gen req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=localhost -keyout self.key -out self.crt \
    -addext subjectAltName=DNS:localhost,IP:127.0.0.1

pin_of() { openssl x509 -in "$1" -noout -pubkey | openssl pkey -pubin -outform der | openssl dgst -sha256 -binary | base64; }
GOOD_PIN="$(pin_of good.crt)"
OTHER_PIN="$(pin_of wronghost.crt)"
SELF_PIN="$(pin_of self.crt)"
EXPIRED_PIN="$(pin_of expired.crt)"

# ---------------------------------------------------------------- servers
start_server() {  # start_server NAME MODE [CERT KEY] -> sets PORT_<NAME>
    local name="$1"
    shift
    "$PY" -I "$ROOT/tests/tls_test_server.py" "$WORK/$name.port" "$WORK/$name.log" "$@" &
    PIDS+=("$!")
    : > "$WORK/$name.log"
    for _ in $(seq 1 100); do [[ -s "$WORK/$name.port" ]] && break; sleep 0.05; done
    printf -v "PORT_$name" '%s' "$(cat "$WORK/$name.port")"
}
start_server good ok good.crt good.key
start_server wronghost ok wronghost.crt wronghost.key
start_server expired ok expired.crt expired.key
start_server self ok self.crt self.key
start_server plain ok
TLS_TEST_REDIRECT="http://127.0.0.1:$PORT_plain/api/v1/messages" start_server redirect redirect good.crt good.key

requests() { grep -c . "$WORK/$1.log"; }
reset_logs() { local f; for f in "$WORK"/*.log; do : > "$f"; done; }

# ---------------------------------------------------------------- policy
# The transport fixes its trust paths when sourced (no environment
# override). The test points them at its own tree, owned by the test user,
# with the trust root at $WORK (mode 0700): the same owner/mode/ancestor
# rules as /etc/infraguard-tls under root in production.
chmod 0700 "$WORK"
POLICY_DIR="$WORK/policy"
mkdir -m 0750 "$POLICY_DIR"
use_test_policy() {
    AGENT_TLS_POLICY_FILE="$POLICY_DIR/master-tls.conf"
    AGENT_TLS_TRUSTED_UID="$(id -u)"
    AGENT_TLS_TRUST_ROOT="$WORK"
}

policy() {  # policy "LINES" [CA_FILE|-]
    rm -f -- "$POLICY_DIR/master-tls.conf" "$POLICY_DIR/master-ca.pem"
    chmod 0750 "$POLICY_DIR"
    printf '%s' "$1" > "$POLICY_DIR/master-tls.conf"
    chmod 0640 "$POLICY_DIR/master-tls.conf"
    if [[ "${2:--}" != "-" ]]; then
        cp -- "$2" "$POLICY_DIR/master-ca.pem"
        chmod 0640 "$POLICY_DIR/master-ca.pem"
    fi
}

# shellcheck source=/dev/null
INFRAGUARD_TLS_POLICY_FILE="$WORK/elsewhere.conf" source "$ROOT/transport/http.sh"
check "Environment cannot move the policy (INFRAGUARD_TLS_POLICY_FILE ignored)" \
    "/etc/infraguard-tls/master-tls.conf 0 /" "$AGENT_TLS_POLICY_FILE $AGENT_TLS_TRUSTED_UID $AGENT_TLS_TRUST_ROOT"
use_test_policy

MSG='{"message_type":"heartbeat","payload":{"marker":"tls-body-check"}}'
MSG_SHA="$(printf '%s\n' "$MSG" | sha256sum | cut -c1-64)"

send() {  # send URL -> "rc kept|dropped"
    local rc=0
    send_message_http "$1" "$MSG" || rc=$?
    if is_master_unreachable; then echo "$rc kept"; else echo "$rc dropped"; fi
}
url() { printf 'https://localhost:%s/api/v1/messages' "$1"; }
pinned() { printf 'ALLOW_PLAIN_HTTP=no\nPIN_SHA256=%s\n' "$1"; }

echo "=== TLS TRANSPORT POLICY ==="

# 1 Private CA + host name + pin of the presented certificate's key.
policy "$(pinned "$GOOD_PIN")" ca.crt; reset_logs
check "Trusted CA, matching host name and pin: delivered" "0 dropped 1" "$(send "$(url "$PORT_good")") $(requests good)"
check "Body arrives byte-identical over TLS" "POST /api/v1/messages $MSG_SHA" "$(cat "$WORK/good.log")"
reset_logs
check "IP address endpoint matching an IP subjectAltName: delivered" "0 1" \
    "$(send "https://127.0.0.1:$PORT_good/api/v1/messages" | cut -d' ' -f1) $(requests good)"

# 2 Pins are mandatory.
policy $'ALLOW_PLAIN_HTTP=no\n' ca.crt; reset_logs
check "HTTPS without PIN_SHA256: refused before connecting, kept" "111 kept 0" "$(send "$(url "$PORT_good")") $(requests good)"

# 3 Exact certificate trust: the server's own self-signed certificate.
policy "$(pinned "$SELF_PIN")" self.crt; reset_logs
check "Exact self-signed certificate as trust (with its pin): delivered" "0 1" "$(send "$(url "$PORT_self")" | cut -d' ' -f1) $(requests self)"

# 4 Pin mismatch and rotation overlap.
policy "$(pinned "$OTHER_PIN")" ca.crt; reset_logs
check "Valid CA chain and host name but wrong pin: refused (curl 90), nothing received, kept" "90 kept 0" "$(send "$(url "$PORT_good")") $(requests good)"
policy "$(pinned "$OTHER_PIN,$GOOD_PIN")" ca.crt; reset_logs
check "Rotation overlap: two pins, the second matches: delivered" "0 1" "$(send "$(url "$PORT_good")" | cut -d' ' -f1) $(requests good)"
policy "$(pinned "$GOOD_PIN,$GOOD_PIN,$GOOD_PIN")" ca.crt; reset_logs
check "Three pins: policy refused before connecting" "111 kept 0" "$(send "$(url "$PORT_good")") $(requests good)"
policy "$(pinned not-a-pin)" ca.crt; reset_logs
check "Malformed pin: policy refused before connecting" "111 kept 0" "$(send "$(url "$PORT_good")") $(requests good)"

# 5 A matching pin never overrides certificate verification.
policy "$(pinned "$OTHER_PIN")" ca.crt; reset_logs
out="$(send "$(url "$PORT_wronghost")")"
check "Certificate for another host name (its own pin configured): refused, nothing received, kept" "kept 0" "${out#* } $(requests wronghost)"
check "Wrong host name fails certificate verification (curl 60), not the pin" "60" "${out%% *}"
policy "$(pinned "$EXPIRED_PIN")" ca.crt; reset_logs
out="$(send "$(url "$PORT_expired")")"
check "Expired certificate (its own pin configured): refused, nothing received, kept" "60 kept 0" "$out $(requests expired)"
policy "$(pinned "$GOOD_PIN")" other-ca.crt; reset_logs
out="$(send "$(url "$PORT_good")")"
check "Untrusted issuer with the right pin: refused (curl 60), nothing received" "60 kept 0" "$out $(requests good)"

# 6 Missing trust.
policy "$(pinned "$GOOD_PIN")" -; reset_logs
check "No trusted certificate provisioned: refused before connecting, kept" "111 kept 0" "$(send "$(url "$PORT_good")") $(requests good)"
send_message_http "$(url "$PORT_good")" "$MSG" > /dev/null 2>&1
[[ "$TRANSPORT_LAST_ERROR" == *"no trusted Master certificate"* ]] &&
    pass "Missing trust is named in the error" || fail "Missing trust error: $TRANSPORT_LAST_ERROR"
rm -f -- "$POLICY_DIR/master-tls.conf"; cp ca.crt "$POLICY_DIR/master-ca.pem"; chmod 0640 "$POLICY_DIR/master-ca.pem"; reset_logs
check "Trust file but no policy file (so no pin): HTTPS refused" "111 0" "$(send "$(url "$PORT_good")" | cut -d' ' -f1) $(requests good)"

# 7 HTTP downgrade and redirects.
plain_url="http://127.0.0.1:$PORT_plain/api/v1/messages"
policy "$(pinned "$GOOD_PIN")" ca.crt; reset_logs
check "http:// without explicit opt-in: refused before connecting" "111 kept 0" "$(send "$plain_url") $(requests plain)"
rm -f -- "$POLICY_DIR/master-tls.conf"; reset_logs
check "http:// with no policy file at all: refused" "111 kept 0" "$(send "$plain_url") $(requests plain)"
policy $'ALLOW_PLAIN_HTTP=yes\n' -; reset_logs
check "http:// with ALLOW_PLAIN_HTTP=yes (explicit lab/migration policy): delivered" "0 1" "$(send "$plain_url" | cut -d' ' -f1) $(requests plain)"
policy "$(pinned "$GOOD_PIN")" ca.crt; reset_logs
check "HTTPS answered by a 301 to http://: not followed, not a delivery" "22 dropped 1 0" "$(send "$(url "$PORT_redirect")") $(requests redirect) $(requests plain)"
check "https:// to a plain-HTTP server: TLS fails, nothing accepted" "kept 0" "$(send "https://127.0.0.1:$PORT_plain/api/v1/messages" | cut -d' ' -f2) $(requests plain)"

# 8 Endpoint validation.
for bad in "ftp://127.0.0.1/x" "https://user:pw@localhost:$PORT_good/api/v1/messages" \
           "https://localhost:$PORT_good/api/v1/messages?x=1" "https://localhost:$PORT_good/api/v1/messages#f" \
           "https://local host:$PORT_good/api/v1/messages" $'https://localhost:'"$PORT_good"$'/api\n' "https://" "HTTPS://localhost/x"; do
    reset_logs
    check "Endpoint refused before connecting: $(printf '%q' "$bad")" "111 0" "$(send "$bad" | cut -d' ' -f1) $(requests good)"
done

# 9 Root-controlled trust: owner, mode, links and every ancestor.
policy "$(pinned "$GOOD_PIN")" ca.crt
AGENT_TLS_TRUSTED_UID=0
check "Files owned by an unprivileged user (here: the test user, policy requires root): refused" "111" "$(send "$(url "$PORT_good")" | cut -d' ' -f1)"
use_test_policy
chmod 0660 "$POLICY_DIR/master-tls.conf"; reset_logs
check "Group-writable policy file: refused" "111 0" "$(send "$(url "$PORT_good")" | cut -d' ' -f1) $(requests good)"
policy "$(pinned "$GOOD_PIN")" ca.crt; chmod 0666 "$POLICY_DIR/master-ca.pem"
check "World-writable trust file: refused" "111" "$(send "$(url "$PORT_good")" | cut -d' ' -f1)"
policy "$(pinned "$GOOD_PIN")" ca.crt; chmod 0770 "$POLICY_DIR"
check "Group-writable directory above the trust files: refused" "111" "$(send "$(url "$PORT_good")" | cut -d' ' -f1)"
policy "$(pinned "$GOOD_PIN")" ca.crt; chmod 0777 "$WORK"
check "World-writable ancestor up to the trust root: refused" "111" "$(send "$(url "$PORT_good")" | cut -d' ' -f1)"
chmod 0700 "$WORK"
policy "$(pinned "$GOOD_PIN")" -; ln -s "$WORK/ca.crt" "$POLICY_DIR/master-ca.pem"
check "Trust file as a symbolic link: refused" "111" "$(send "$(url "$PORT_good")" | cut -d' ' -f1)"
policy "$(pinned "$GOOD_PIN")" ca.crt; mv "$POLICY_DIR" "$WORK/real-policy"; ln -s "$WORK/real-policy" "$POLICY_DIR"
check "Trust directory as a symbolic link: refused" "111" "$(send "$(url "$PORT_good")" | cut -d' ' -f1)"
rm -f "$POLICY_DIR"; mv "$WORK/real-policy" "$POLICY_DIR"
policy "$(pinned "$GOOD_PIN")"$'CA_FILE=/etc/ssl/certs/ca-certificates.crt\n' ca.crt
check "Unknown policy key (e.g. another CA path): refused" "111" "$(send "$(url "$PORT_good")" | cut -d' ' -f1)"
policy $'ALLOW_PLAIN_HTTP=maybe\n' ca.crt
check "Invalid ALLOW_PLAIN_HTTP value: refused" "111" "$(send "$plain_url" | cut -d' ' -f1)"

# 10 curl invocation: no ~/.curlrc, no proxy, body on stdin only.
mkdir -p "$WORK/bin" "$WORK/home"
REAL_CURL="$(command -v curl)"
printf '#!/bin/bash\nprintf "%%s\\n" "$@" >> %q\nexec %q "$@"\n' "$WORK/argv.log" "$REAL_CURL" > "$WORK/bin/curl"
chmod +x "$WORK/bin/curl"
printf 'insecure\nproxy = "http://127.0.0.1:9"\n' > "$WORK/home/.curlrc"
policy "$(pinned "$GOOD_PIN")" ca.crt; reset_logs
out="$(HOME="$WORK/home" https_proxy=http://127.0.0.1:9 HTTPS_PROXY=http://127.0.0.1:9 all_proxy=http://127.0.0.1:9 \
       PATH="$WORK/bin:$PATH" send "$(url "$PORT_good")")"
check "Hostile ~/.curlrc and proxy variables are ignored: delivered directly" "0 1" "${out%% *} $(requests good)"
check "-q is curl's first argument" "-q" "$(head -n 1 "$WORK/argv.log")"
check "Message body is not in curl's arguments (stdin only)" "0 1" "$(grep -c 'tls-body-check' "$WORK/argv.log") $(grep -cx -- '--data-binary' "$WORK/argv.log")"
grep -qx -- '--noproxy' "$WORK/argv.log" && grep -qx -- '--pinnedpubkey' "$WORK/argv.log" && grep -qx -- '--tlsv1.2' "$WORK/argv.log" &&
    ! grep -qxE -- '--insecure|-k|--location|-L' "$WORK/argv.log" &&
    pass "curl runs with --noproxy, --pinnedpubkey, --tlsv1.2 and without --insecure or --location" ||
    fail "curl TLS arguments"

# 11 errexit: the policy loader returns success once HTTPS arguments are set.
policy "$(pinned "$GOOD_PIN")" ca.crt
check "load_transport_policy succeeds under set -euo pipefail (9 HTTPS arguments)" "ok 9" \
    "$( set -euo pipefail; load_transport_policy "$(url "$PORT_good")"; echo "ok ${#TRANSPORT_CURL_ARGS[@]}" )"

echo "=== EVERY AGENT PATH USES THE SAME POLICY ==="

# Heartbeat, diagnostic, delayed resend and enrollment, each against a
# wrong pin (must fail, nothing received) and the right one (delivered).
# shellcheck source=/dev/null
source "$ROOT/agent/send_heartbeat.sh"
# shellcheck source=/dev/null
source "$ROOT/agent/send_diagnostic.sh"
export INFRAGUARD_STATE_DIR="$WORK/state"
mkdir -m 0750 "$INFRAGUARD_STATE_DIR"
# shellcheck source=/dev/null
source "$ROOT/agent/pending.sh"
# shellcheck source=/dev/null
source "$ROOT/agent/enrollment.sh"
# The Agent scripts enable errexit for their own use; this test checks
# return codes itself. Sourcing them re-sourced the transport, which
# reset the trust paths to production: point them at the test tree again.
set +o errexit
use_test_policy

# Message building is not under test here: fixed signed-looking bodies.
create_agent_heartbeat() { return 0; }
format_message_json() { printf '%s\n' "$MSG"; }
format_agent_enrollment_request() { printf '{"message_type":"enrollment_request","payload":{"enrollment_token":"%s"}}\n' "$1"; }

endpoint="$(url "$PORT_good")"
path_case() {  # path_case NAME COMMAND...
    local name="$1"; shift
    local rc_wrong rc_right n_wrong n_right
    policy "$(pinned "$OTHER_PIN")" ca.crt; reset_logs
    "$@" > /dev/null 2>&1; rc_wrong=$?; n_wrong="$(requests good)"
    policy "$(pinned "$GOOD_PIN")" ca.crt; reset_logs
    "$@" > /dev/null 2>&1; rc_right=$?; n_right="$(requests good)"
    if (( rc_wrong != 0 && n_wrong == 0 && rc_right == 0 && n_right >= 1 )); then
        pass "$name: wrong pin refused (rc $rc_wrong, 0 received), right pin delivered"
    else
        fail "$name: wrong rc=$rc_wrong n=$n_wrong, right rc=$rc_right n=$n_right"
    fi
}
path_case "Heartbeat" send_agent_heartbeat "$endpoint"
path_case "Diagnostic" send_agent_diagnostic "$endpoint"
pending_resend() { MESSAGE_SEQUENCE=7; keep_pending "$MSG"; send_pending "$endpoint"; }
path_case "Delayed resend (pending)" pending_resend
check "Pending result kept while the pin was wrong, then delivered" "0" "$(find "$INFRAGUARD_STATE_DIR/pending" -type f 2>/dev/null | grep -c .)"
path_case "Enrollment" send_agent_enrollment_request "$endpoint" "test-token-value" 1700000000
check "Enrollment goes to /api/v1/enroll on the same origin" "POST /api/v1/enroll" "$(cut -d' ' -f1,2 "$WORK/good.log" | tail -n 1)"
check "Enrollment URL derived without changing scheme, host or port" "https://m.example:8444/api/v1/enroll" \
    "$(enrollment_endpoint_from_master_endpoint "https://m.example:8444/api/v1/messages")"
policy "$(pinned "$GOOD_PIN")" ca.crt; reset_logs
rc=0; send_agent_enrollment_request "$(url "$PORT_redirect")" "test-token-value" 1700000000 > /dev/null 2>&1 || rc=$?
check "Enrollment answered by a 3xx is not a success" "22 0" "$rc $(requests plain)"

# No other code path in the Agent talks to the Master with its own curl.
others="$(grep -rlE '^[[:space:]]*[^#[:space:]].*(^|[[:space:];&|(])curl([[:space:]]|$)|^[[:space:]]*curl([[:space:]]|$)' \
    "$ROOT/agent" "$ROOT/transport" "$ROOT/protocol" | grep -v '/transport/http.sh$' || true)"
check "No Agent path calls curl outside transport/http.sh" "" "$others"

echo
echo "=== RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"
(( failed == 0 ))
