#!/usr/bin/env bash

# InfraGuard Master on AlmaLinux / RHEL (Master 0.4.2): missing tools are
# installed, and the Master's port is opened in the host firewall. Tools,
# the package manager, firewalld and ufw are simulated; nothing on this
# machine is installed or changed.

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALLER="$ROOT/master-installer/install.sh"
WORK="$(mktemp -d)"
trap 'rm -rf -- "$WORK"' EXIT

passed=0
failed=0

pass() { echo "PASS: $1"; passed=$((passed + 1)); }
fail() { echo "FAIL: $1"; failed=$((failed + 1)); }

eval "$(
    for function in detect_package_manager check_prerequisites master_firewall_ports \
                    close_opened_firewall_ports open_firewall_ports; do
        definition="$(sed -n "/^${function}() {/,/^}/p" "$INSTALLER")"
        [[ -n "$definition" ]] || echo "echo 'FAIL: ${function}() not found'; exit 1"
        printf '%s\n' "$definition"
    done
)"

LOG="$WORK/install.log"
log_info() { printf 'INFO %s\n' "$1" >> "$LOG"; }
log_error() { printf 'ERROR %s\n' "$1" >> "$LOG"; }

# ---------------------------------------------------------------------
echo "=== MISSING TOOLS ==="

BIN="$WORK/bin"
REQUIRED="id useradd groupadd install tar curl runuser python3 openssl sha256sum grep awk mktemp find getent systemctl flock jq"

make_bin() {
    rm -rf "$BIN"
    mkdir -p "$BIN"

    for tool in $REQUIRED; do
        printf '#!/bin/sh\nexit 0\n' > "$BIN/$tool"
    done

    # dnf "installs" a package by creating its command.
    cat > "$BIN/dnf" <<EOF
#!/bin/sh
echo "\$*" >> "$WORK/dnf.log"
case "\$*" in
    *openssl*) printf '#!/bin/sh\nexit 0\n' > "$BIN/openssl"; $(command -v chmod) +x "$BIN/openssl" ;;
    *tar*) printf '#!/bin/sh\nexit 0\n' > "$BIN/tar"; $(command -v chmod) +x "$BIN/tar" ;;
    *jq*) printf '#!/bin/sh\nexit 0\n' > "$BIN/jq"; $(command -v chmod) +x "$BIN/jq" ;;
esac
EOF
    chmod +x "$BIN"/*
    : > "$WORK/dnf.log"
}

run_prerequisites() {
    (PATH="$BIN"; MASTER_FIREWALL="${1:-auto}"; check_prerequisites) > "$WORK/prereq.out" 2>&1
}

# 1 — Minimal AlmaLinux without openssl and tar: both installed.
make_bin
rm -f "$BIN/openssl" "$BIN/tar"

if run_prerequisites && [[ -x "$BIN/openssl" && -x "$BIN/tar" ]] &&
   grep -q "install -y -q openssl" "$WORK/dnf.log" &&
   grep -q "Prerequisites: OK" "$WORK/prereq.out"; then
    pass "Missing openssl and tar installed with dnf"
else
    fail "Missing openssl and tar installed with dnf"
    cat "$WORK/prereq.out" "$WORK/dnf.log"
fi

# 1b — jq (domain monitoring backend) missing: installed with dnf.
make_bin
rm -f "$BIN/jq"

if run_prerequisites && [[ -x "$BIN/jq" ]] &&
   grep -q "install -y -q jq" "$WORK/dnf.log" &&
   grep -q "Prerequisites: OK" "$WORK/prereq.out"; then
    pass "Missing jq installed with dnf"
else
    fail "Missing jq installed with dnf"
    cat "$WORK/prereq.out" "$WORK/dnf.log"
fi

# 2 — A missing tool the installer cannot install stops it.
make_bin
rm -f "$BIN/getent"

if ! run_prerequisites && grep -q "Required command not found: getent" "$WORK/prereq.out"; then
    pass "Missing getent stops the installation"
else
    fail "Missing getent stops the installation"
fi

# 3 — A package that does not provide the command stops it.
make_bin
rm -f "$BIN/flock"

if ! run_prerequisites && grep -q "flock still not found after installing util-linux" "$WORK/prereq.out"; then
    pass "A package that does not bring its command stops the installation"
else
    fail "A package that does not bring its command stops the installation"
fi

# 4 — An invalid INFRAGUARD_FIREWALL value is refused.
make_bin
if ! run_prerequisites "sometimes" && grep -q "INFRAGUARD_FIREWALL must be auto or no" "$WORK/prereq.out"; then
    pass "INFRAGUARD_FIREWALL=sometimes refused"
else
    fail "INFRAGUARD_FIREWALL=sometimes refused"
fi

# ---------------------------------------------------------------------
echo
echo "=== FIREWALL ==="

MASTER_CONFIG_DIR="$WORK/etc"
MASTER_GROUP="infraguard-master"
FIREWALL_RECORD="$MASTER_CONFIG_DIR/firewall-ports"
mkdir -p "$MASTER_CONFIG_DIR"
chown() { :; }

# Simulated firewalld: RUNTIME / PERMANENT hold the open ports; FAIL_ON
# makes one action fail; FIREWALLD=off means not running.
firewall-cmd() {
    local permanent=false
    printf '%s\n' "$*" >> "$WORK/fw.log"
    [[ "$1" == "--state" ]] && { [[ "$FIREWALLD" == "on" ]]; return; }
    [[ "$1" == "--permanent" ]] && { permanent=true; shift; }
    local action="${1%%=*}" port="${1#*=}" var=RUNTIME
    $permanent && var=PERMANENT
    [[ "$FAIL_ON" == "$var$action" ]] && return 1

    case "$action" in
        --query-port) [[ " ${!var} " == *" $port "* ]] ;;
        --add-port) printf -v "$var" '%s %s' "${!var}" "$port" ;;
        --remove-port) printf -v "$var" '%s' "${!var// $port/}" ;;
    esac
}

ufw() {
    printf '%s\n' "$*" >> "$WORK/fw.log"
    case "$1" in
        status) echo "Status: $UFW"; [[ -n "$UFW_RULES" ]] && printf '%s\n' "$UFW_RULES"; return 0 ;;
        allow) UFW_RULES+=$'\n'"$2                   ALLOW       Anywhere" ;;
        delete) UFW_RULES="" ;;
    esac
}

reset_fw() {
    FIREWALLD="on"; RUNTIME=""; PERMANENT=""; FAIL_ON=""
    UFW="inactive"; UFW_RULES=""
    MASTER_FIREWALL="auto"; FIREWALL_OPENED=()
    rm -f "$FIREWALL_RECORD" "$WORK/fw.log"
    printf 'MASTER_PORT=8080\n' > "$MASTER_CONFIG_DIR/master.conf"
}

# 5 — firewalld running, port closed: opened live and saved, recorded.
reset_fw
if open_firewall_ports > "$WORK/fw.out" &&
   [[ " $RUNTIME " == *" 8080/tcp "* && " $PERMANENT " == *" 8080/tcp "* ]] &&
   [[ "$(cat "$FIREWALL_RECORD")" == $'firewalld-runtime 8080/tcp\nfirewalld-permanent 8080/tcp' ]] &&
   [[ "$(stat -c %a "$FIREWALL_RECORD")" == "640" ]] &&
   ! grep -q -- "--reload" "$WORK/fw.log"; then
    pass "firewalld: 8080/tcp opened live and saved, recorded, no reload"
else
    fail "firewalld: 8080/tcp opened live and saved, recorded, no reload"
    cat "$WORK/fw.log" "$FIREWALL_RECORD" 2>/dev/null
fi

# 6 — Already open: nothing added, nothing recorded.
reset_fw
RUNTIME=" 8080/tcp"; PERMANENT=" 8080/tcp"
if open_firewall_ports | grep -q "already allows" && [[ ! -e "$FIREWALL_RECORD" ]]; then
    pass "Port already open: nothing changed or recorded"
else
    fail "Port already open: nothing changed or recorded"
fi

# 7 — Open live only: only the saved rule is added and recorded.
reset_fw
RUNTIME=" 8080/tcp"
if open_firewall_ports > /dev/null && [[ "$(cat "$FIREWALL_RECORD")" == "firewalld-permanent 8080/tcp" ]]; then
    pass "Only the missing half (saved rule) added"
else
    fail "Only the missing half (saved rule) added"
fi

# 8 — Saving fails: the live rule this run added is removed again; an
#     existing rule is never touched.
reset_fw
FAIL_ON="PERMANENT--add-port"
if ! open_firewall_ports > /dev/null 2>&1 &&
   [[ " $RUNTIME " != *" 8080/tcp "* ]] && [[ ! -e "$FIREWALL_RECORD" ]] &&
   grep -q "firewalld refused to save 8080/tcp" "$LOG"; then
    pass "Failure part-way: what this run opened is closed again"
else
    fail "Failure part-way: what this run opened is closed again (runtime: $RUNTIME)"
fi

# 9 — Another MASTER_PORT is the one opened.
reset_fw
printf 'MASTER_PORT=9090\n' > "$MASTER_CONFIG_DIR/master.conf"
if open_firewall_ports > /dev/null && [[ " $PERMANENT " == *" 9090/tcp "* ]]; then
    pass "MASTER_PORT=9090 is the port opened"
else
    fail "MASTER_PORT=9090 is the port opened"
fi

reset_fw
printf 'MASTER_PORT=80;rm\n' > "$MASTER_CONFIG_DIR/master.conf"
if ! open_firewall_ports > /dev/null 2>&1 && [[ -z "$RUNTIME$PERMANENT" ]]; then
    pass "An invalid MASTER_PORT opens nothing and fails"
else
    fail "An invalid MASTER_PORT opens nothing and fails"
fi

# 10 — ufw active (Ubuntu with ufw on).
reset_fw
FIREWALLD="off"; UFW="active"
if open_firewall_ports > /dev/null && grep -qx "allow 8080/tcp" "$WORK/fw.log" &&
   [[ "$(cat "$FIREWALL_RECORD")" == "ufw 8080/tcp" ]]; then
    pass "ufw active: 8080/tcp allowed and recorded"
else
    fail "ufw active: 8080/tcp allowed and recorded"
fi

# 11 — No firewall running: nothing done, the admin is told.
reset_fw
FIREWALLD="off"
if open_firewall_ports | grep -q "No host firewall" && [[ ! -e "$FIREWALL_RECORD" ]]; then
    pass "No running firewall: nothing done, admin told"
else
    fail "No running firewall: nothing done, admin told"
fi

# 12 — INFRAGUARD_FIREWALL=no: firewall never touched.
reset_fw
MASTER_FIREWALL="no"
if open_firewall_ports | grep -q "allow TCP 8080/tcp" && [[ ! -e "$WORK/fw.log" ]]; then
    pass "INFRAGUARD_FIREWALL=no: firewall untouched, admin told"
else
    fail "INFRAGUARD_FIREWALL=no: firewall untouched, admin told"
fi

echo
echo "=== RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"

(( failed == 0 )) || exit 1
echo "MASTER ALMA SUPPORT: PASS"
