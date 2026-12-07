#!/usr/bin/env bash

# InfraGuard TLS provisioning in the installers (agent-tls):
# installer/install.sh configure_transport_trust and
# master-installer/install.sh configure_receiver_tls, master_firewall_ports.
# Real functions on temporary paths; ownership changes are stubbed
# (no root), modes are checked. Generated test keys only.

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf -- "$WORK"' EXIT

passed=0
failed=0
pass() { echo "PASS: $1"; passed=$((passed + 1)); }
fail() { echo "FAIL: $1"; failed=$((failed + 1)); }
check() { if [[ "$2" == "$3" ]]; then pass "$1"; else fail "$1 (expected '$2', got '$3')"; fi; }

load() {  # load FILE NAME...
    local file="$1" name definition
    shift
    for name in "$@"; do
        definition="$(sed -n "/^${name}() {/,/^}/p" "$ROOT/$file")"
        [[ -n "$definition" ]] || { echo "missing $name in $file" >&2; exit 1; }
        eval "$definition"
    done
}

log_info() { printf '%s\n' "$1" >> "$WORK/install.log"; }
log_error() { printf 'ERROR %s\n' "$1" >> "$WORK/install.log"; }
chown() { :; }
install() {  # drop owner/group options; keep -d and -m
    local args=()
    while (( $# )); do
        case "$1" in -o|-g) shift 2 ;; *) args+=("$1"); shift ;; esac
    done
    command install "${args[@]}"
}
mode() { stat -c '%a' -- "$1" 2>/dev/null || echo absent; }

cd "$WORK" || exit 1
o() { openssl "$@" >/dev/null 2>&1 || { echo "openssl $1 failed" >&2; exit 1; }; }
o req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=master -keyout m.key -out m.crt -addext subjectAltName=DNS:master.lab,IP:192.0.2.10
o req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=other -keyout other.key -out other.crt -addext subjectAltName=DNS:other
o req -x509 -newkey rsa:2048 -nodes -subj /CN=old -not_before 20200101000000Z -not_after 20200102000000Z -keyout old.key -out old.crt -addext subjectAltName=DNS:old
o req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=nosan -keyout nosan.key -out nosan.crt
cat m.crt m.key > with-key.pem
cat m.crt m.crt m.crt m.crt m.crt > five.pem
printf 'not a certificate\n' > junk.pem
ln -s m.crt link.crt
PIN="$(openssl x509 -in m.crt -noout -pubkey | openssl pkey -pubin -outform der | openssl dgst -sha256 -binary | base64)"

echo "=== AGENT: configure_transport_trust ==="

load installer/install.sh configure_transport_trust validate_master_ca_source write_trust_file
AGENT_GROUP=infraguard
AGENT_CONFIG_DIR="$WORK/agent-etc"
AGENT_TLS_DIR="$AGENT_CONFIG_DIR/tls"
AGENT_TLS_POLICY="$AGENT_TLS_DIR/master-tls.conf"
AGENT_TLS_CA="$AGENT_TLS_DIR/master-ca.pem"

agent_run() {  # agent_run ENDPOINT WAS_PRESENT [VAR=VALUE...] -> rc
    local endpoint="$1"
    AGENT_SOFTWARE_WAS_PRESENT="$2"
    shift 2
    MASTER_CA_SOURCE="" MASTER_PIN_OPTION="" ALLOW_PLAIN_HTTP_OPTION=""
    local assignment
    for assignment in "$@"; do eval "$assignment"; done
    mkdir -p "$AGENT_CONFIG_DIR"
    printf 'MASTER_ENDPOINT=%s\n' "$endpoint" > "$AGENT_CONFIG_DIR/agent.conf"
    : > "$WORK/install.log"
    configure_transport_trust > /dev/null 2>&1
}
fresh_agent() { rm -rf -- "$AGENT_CONFIG_DIR"; }
policy() { tr '\n' ' ' < "$AGENT_TLS_POLICY" 2>/dev/null | sed 's/ $//'; }
HTTP=http://192.0.2.10:8080/api/v1/messages
HTTPS=https://master.lab:8444/api/v1/messages

fresh_agent; agent_run "$HTTP" false; rc=$?
check "Fresh install, http:// without opt-in: refused, nothing written" "1 absent" "$rc $(mode "$AGENT_TLS_POLICY")"
fresh_agent; agent_run "$HTTP" false 'ALLOW_PLAIN_HTTP_OPTION=yes'; rc=$?
check "Fresh install, http:// with INFRAGUARD_ALLOW_PLAIN_HTTP=yes" "0 ALLOW_PLAIN_HTTP=yes 640" "$rc $(policy) $(mode "$AGENT_TLS_POLICY")"
fresh_agent; agent_run "$HTTP" true; rc=$?
check "Upgrade of a pre-TLS Agent keeps http:// working (explicit permission written)" "0 ALLOW_PLAIN_HTTP=yes" "$rc $(policy)"
grep -q 'WARNING: Existing plain HTTP Master endpoint kept' "$WORK/install.log" && pass "Upgrade warns about the kept plain HTTP" || fail "Upgrade warning"
agent_run "$HTTP" true; rc=$?
check "Later upgrade without options keeps the permission" "0 ALLOW_PLAIN_HTTP=yes" "$rc $(policy)"
agent_run "$HTTP" true 'ALLOW_PLAIN_HTTP_OPTION=no'; rc=$?
check "Explicit INFRAGUARD_ALLOW_PLAIN_HTTP=no on an http:// endpoint: refused" "1" "$rc"
agent_run "$HTTP" true 'ALLOW_PLAIN_HTTP_OPTION=maybe'; rc=$?
check "Invalid INFRAGUARD_ALLOW_PLAIN_HTTP: refused" "1" "$rc"

fresh_agent; agent_run "$HTTPS" false; rc=$?
check "https:// without a provisioned certificate: refused" "1 absent" "$rc $(mode "$AGENT_TLS_CA")"
fresh_agent; agent_run "$HTTPS" false "MASTER_CA_SOURCE=$WORK/m.crt"; rc=$?
check "https:// with a certificate but no pin: refused (pins are mandatory)" "1 absent" "$rc $(mode "$AGENT_TLS_POLICY")"
fresh_agent; agent_run "$HTTPS" false "MASTER_CA_SOURCE=$WORK/m.crt" "MASTER_PIN_OPTION=$PIN"; rc=$?
check "https:// with the owner's certificate and pin: trust written, plain HTTP off" "0 ALLOW_PLAIN_HTTP=no PIN_SHA256=$PIN 640 640 750" \
    "$rc $(policy) $(mode "$AGENT_TLS_CA") $(mode "$AGENT_TLS_POLICY") $(mode "$AGENT_TLS_DIR")"
cmp -s m.crt "$AGENT_TLS_CA" && pass "Trusted certificate copied byte-identical" || fail "Trusted certificate copy"
fresh_agent; agent_run "$HTTP" true; agent_run "$HTTPS" true "MASTER_CA_SOURCE=$WORK/m.crt" "MASTER_PIN_OPTION=$PIN"; rc=$?
check "Moving an Agent to https:// withdraws the plain HTTP permission" "0 ALLOW_PLAIN_HTTP=no PIN_SHA256=$PIN" "$rc $(policy)"
agent_run "$HTTPS" true; rc=$?
check "Upgrade without options keeps certificate and pin" "0 ALLOW_PLAIN_HTTP=no PIN_SHA256=$PIN 0" "$rc $(policy) $(cmp -s m.crt "$AGENT_TLS_CA"; echo $?)"
agent_run "$HTTPS" true "MASTER_PIN_OPTION=$PIN,$PIN"; rc=$?
check "Two pins (rotation overlap) accepted" "0 PIN_SHA256=$PIN,$PIN" "$rc $(grep PIN "$AGENT_TLS_POLICY")"
agent_run "$HTTPS" true 'MASTER_PIN_OPTION=none'; rc=$?
check "Removing the pins of an https:// endpoint: refused, pins kept" "1 PIN_SHA256=$PIN,$PIN" "$rc $(grep PIN "$AGENT_TLS_POLICY")"
agent_run "$HTTP" true 'ALLOW_PLAIN_HTTP_OPTION=yes' 'MASTER_PIN_OPTION=none'; rc=$?
check "INFRAGUARD_MASTER_PIN_SHA256=none clears pins on an http:// (lab) endpoint" "0 ALLOW_PLAIN_HTTP=yes" "$rc $(policy)"
agent_run "$HTTPS" true "MASTER_PIN_OPTION=$PIN"; rc=$?
check "Back to https:// with a pin" "0 ALLOW_PLAIN_HTTP=no PIN_SHA256=$PIN" "$rc $(policy)"
before="$(policy)"
agent_run "$HTTPS" true 'MASTER_PIN_OPTION=abc'; rc=$?
check "Malformed pin refused, policy unchanged" "1 $before" "$rc $(policy)"
agent_run "$HTTPS" true "MASTER_PIN_OPTION=$PIN,$PIN,$PIN"; rc=$?
check "Three pins refused" "1" "$rc"

for bad in "https://example.com/ca.pem" "$WORK/link.crt" "$WORK/with-key.pem" "$WORK/old.crt" "$WORK/five.pem" "$WORK/junk.pem" "$WORK/absent.pem"; do
    cp m.crt "$WORK/keep.pem"
    agent_run "$HTTPS" true "MASTER_CA_SOURCE=$bad"; rc=$?
    check "Certificate source refused, existing trust kept: ${bad##*/}" "1 0" "$rc $(cmp -s m.crt "$AGENT_TLS_CA"; echo $?)"
done
grep -q 'PRIVATE KEY-----' "$WORK/install.log" && fail "Key material in the install log" || pass "No key material in the install log"

ln -sf "$WORK/m.crt" "$AGENT_TLS_CA.tmp-link"; rm -f "$AGENT_TLS_CA"; ln -s "$WORK/m.crt" "$AGENT_TLS_CA"
agent_run "$HTTPS" true; rc=$?
check "Existing trust file replaced by a symbolic link: refused" "1" "$rc"
rm -f "$AGENT_TLS_CA" "$AGENT_TLS_CA.tmp-link"

grep -q '"/etc/infraguard-tls/master-tls.conf"' "$ROOT/installer/install.sh" &&
grep -q '"/etc/infraguard-tls/master-ca.pem"' "$ROOT/installer/install.sh" &&
grep -q '^AGENT_TLS_DIR="/etc/infraguard-tls"$' "$ROOT/installer/install.sh" &&
    pass "Trust files are in the Agent upgrade backup (RECOVERY_FILES)" || fail "Trust files in RECOVERY_FILES"
sed -n '/^main() {/,/^}/p' "$ROOT/installer/install.sh" | grep -n 'configure_runtime\|configure_transport_trust\|enable_agent_service' |
    awk -F: '{print $1}' | paste -sd' ' | { read -r a b c; (( a < b && b < c )); } &&
    pass "Trust is provisioned after the runtime configuration and before the service starts" || fail "Step order"

echo "=== MASTER: configure_receiver_tls ==="

load master-installer/install.sh configure_receiver_tls set_master_conf_value install_tls_file master_firewall_ports
MASTER_GROUP=infraguard-master
MASTER_CONFIG_DIR="$WORK/master-etc"
MASTER_TLS_DIR="$MASTER_CONFIG_DIR/tls"
CONF="$MASTER_CONFIG_DIR/master.conf"

master_run() {  # master_run WAS_PRESENT [VAR=VALUE...]
    MASTER_CONFIG_WAS_PRESENT="$1"
    shift
    MASTER_TLS_CERT_SOURCE="" MASTER_TLS_KEY_SOURCE="" MASTER_TLS_PORT_OPTION="" MASTER_PLAIN_HTTP_OPTION=""
    local assignment
    for assignment in "$@"; do eval "$assignment"; done
    : > "$WORK/install.log"
    configure_receiver_tls > /dev/null 2>&1
}
fresh_master() {
    rm -rf -- "$MASTER_CONFIG_DIR"
    mkdir -p "$MASTER_CONFIG_DIR"
    printf 'MASTER_BIND_ADDRESS=0.0.0.0\nMASTER_PORT=8080\nMASTER_STATE_DIR=/var/lib/infraguard-master\n' > "$CONF"
}
conf() { grep -E '^MASTER_(TLS|PLAIN)' "$CONF" | sort | tr '\n' ' ' | sed 's/ $//'; }
ports() { master_firewall_ports | tr '\n' ' ' | sed 's/ $//'; }
TLS_OK=("MASTER_TLS_CERT_SOURCE=$WORK/m.crt" "MASTER_TLS_KEY_SOURCE=$WORK/m.key")

fresh_master; master_run false; rc=$?
check "Fresh Master without TLS or explicit plain HTTP: refused" "1 " "$rc $(conf)"
fresh_master; master_run false 'MASTER_PLAIN_HTTP_OPTION=yes'; rc=$?
check "Fresh Master with INFRAGUARD_MASTER_PLAIN_HTTP=yes" "0 MASTER_PLAIN_HTTP=yes 8080/tcp" "$rc $(conf) $(ports)"
fresh_master; master_run true; rc=$?
check "Upgrade of a pre-TLS Master keeps plain HTTP (explicit setting written)" "0 MASTER_PLAIN_HTTP=yes" "$rc $(conf)"
grep -q 'WARNING: Existing plain HTTP receiver kept' "$WORK/install.log" && pass "Upgrade warns about the kept plain HTTP" || fail "Master upgrade warning"
check "Pre-TLS configuration (no keys at all) still opens MASTER_PORT" "8080/tcp" \
    "$(sed -i '/^MASTER_PLAIN_HTTP=/d' "$CONF"; ports)"

fresh_master; master_run false "${TLS_OK[@]}"; rc=$?
check "Fresh Master with the owner's certificate and key: TLS only" \
    "0 MASTER_PLAIN_HTTP=no MASTER_TLS_CERT_FILE=$MASTER_TLS_DIR/receiver.crt MASTER_TLS_KEY_FILE=$MASTER_TLS_DIR/receiver.key MASTER_TLS_PORT=8444" \
    "$rc $(conf)"
check "Receiver files: certificate 644, key 640, directory 750" "644 640 750" \
    "$(mode "$MASTER_TLS_DIR/receiver.crt") $(mode "$MASTER_TLS_DIR/receiver.key") $(mode "$MASTER_TLS_DIR")"
check "Firewall: only the TLS port when plain HTTP is off" "8444/tcp" "$(ports)"
grep -q 'PRIVATE KEY' "$WORK/install.log" && fail "Key material in the Master install log" || pass "No key material in the Master install log"
master_run true; rc=$?
check "Upgrade without options keeps the TLS configuration" "0 MASTER_PLAIN_HTTP=no MASTER_TLS_CERT_FILE=$MASTER_TLS_DIR/receiver.crt MASTER_TLS_KEY_FILE=$MASTER_TLS_DIR/receiver.key MASTER_TLS_PORT=8444" "$rc $(conf)"

fresh_master; master_run true 'MASTER_PLAIN_HTTP_OPTION=yes' "${TLS_OK[@]}" 'MASTER_TLS_PORT_OPTION=9443'; rc=$?
check "Staged migration: TLS on 9443 and plain HTTP on 8080" "0 9443/tcp 8080/tcp" "$rc $(ports)"
master_run true 'MASTER_PLAIN_HTTP_OPTION=no'; rc=$?
check "Closing the migration listener: plain HTTP off, TLS kept" "0 MASTER_PLAIN_HTTP=no 9443/tcp" "$rc $(grep '^MASTER_PLAIN' "$CONF") $(ports)"
master_run true 'MASTER_PLAIN_HTTP_OPTION=yes' 'MASTER_TLS_PORT_OPTION=8080'; rc=$?
check "TLS port equal to MASTER_PORT while plain HTTP is on: refused" "1" "$rc"

for case in "MASTER_TLS_CERT_SOURCE=$WORK/m.crt|partial" \
            "MASTER_TLS_CERT_SOURCE=$WORK/m.crt MASTER_TLS_KEY_SOURCE=$WORK/other.key|mismatch" \
            "MASTER_TLS_CERT_SOURCE=$WORK/old.crt MASTER_TLS_KEY_SOURCE=$WORK/old.key|expired" \
            "MASTER_TLS_CERT_SOURCE=$WORK/nosan.crt MASTER_TLS_KEY_SOURCE=$WORK/nosan.key|no SAN" \
            "MASTER_TLS_CERT_SOURCE=$WORK/junk.pem MASTER_TLS_KEY_SOURCE=$WORK/m.key|not PEM" \
            "MASTER_TLS_CERT_SOURCE=https://x/cert MASTER_TLS_KEY_SOURCE=$WORK/m.key|URL" \
            "MASTER_TLS_CERT_SOURCE=$WORK/link.crt MASTER_TLS_KEY_SOURCE=$WORK/m.key|symbolic link"; do
    fresh_master
    read -r -a assignments <<< "${case%|*}"
    master_run false 'MASTER_PLAIN_HTTP_OPTION=yes' "${assignments[@]}"; rc=$?
    check "Certificate/key refused (${case#*|}), nothing installed" "1 absent" "$rc $(mode "$MASTER_TLS_DIR/receiver.key")"
done
master_run false 'MASTER_PLAIN_HTTP_OPTION=sometimes'; rc=$?
check "Invalid INFRAGUARD_MASTER_PLAIN_HTTP: refused" "1" "$rc"

for key in master.conf tls/receiver.crt tls/receiver.key; do
    grep -q "\"\$MASTER_CONFIG_DIR/$key\"" "$ROOT/master-installer/install.sh" || { fail "$key not in the Master upgrade backup"; continue; }
done
[[ "$(grep -c '"$MASTER_CONFIG_DIR/tls/receiver.key"' "$ROOT/master-installer/install.sh")" == 2 ]] &&
    pass "master.conf and the receiver pair are in the Master backup and restore lists" || fail "Backup/restore lists"
grep -q '^RestartPreventExitStatus=2$' "$ROOT/packaging/systemd/infraguard-master.service" &&
    pass "Receiver unit does not restart-loop on a refused TLS configuration" || fail "RestartPreventExitStatus"
grep -qx 'master/tls_config.py' "$ROOT/packaging/manifests/master.files" &&
    pass "master/tls_config.py is in the Master package manifest" || fail "Manifest entry"

echo
echo "=== RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"
(( failed == 0 ))
