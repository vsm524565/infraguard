#!/usr/bin/env bash

# InfraGuard — INFRAGUARD_TIME_SYNC=existing keeps the host's own time
# service (finding 5). timedatectl, systemctl and the chrony bootstrap
# are simulated; the real installer functions and clock module are used.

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

load_installer_functions() {
    local name

    for name in "$@"; do
        eval "$(sed -n "/^${name}() {/,/^}/p" "$ROOT/installer/install.sh")"
        declare -F "$name" > /dev/null || { echo "missing: $name"; exit 1; }
    done
}

load_installer_functions resolve_time_sync_mode verify_existing_time_sync \
    bootstrap_time_sync remove_time_sync_runtime install_time_sync_runtime \
    configure_runtime

log_info() { printf '%s\n' "$1" >> "$WORK/install.log"; }
log_error() { printf '%s\n' "$1" >> "$WORK/install.log"; }
chown() { :; }
normalize_master_endpoint() { printf '%s\n' "$1"; }

# Simulated host.
TIMEDATECTL_OUTPUT=$'NTP=yes\nNTPSynchronized=yes'
ACTIVE_SERVICE="systemd-timesyncd"

timedatectl() {
    [[ "$1" == "show" ]] || return 1
    printf '%s\n' "$TIMEDATECTL_OUTPUT"
}

systemctl() {
    case "$1" in
        is-active) [[ "${@: -1}" == "$ACTIVE_SERVICE" ]] ;;
        daemon-reload) echo reload >> "$WORK/systemctl.log" ;;
        *) return 0 ;;
    esac
}

initialize_time_sync() { echo called >> "$WORK/chrony-bootstrap"; }

AGENT_CONFIG_DIR="$WORK/etc"
AGENT_USER="infraguard"
AGENT_GROUP="infraguard"
mkdir -p "$AGENT_CONFIG_DIR"

reset() {
    rm -f "$WORK/install.log" "$WORK/chrony-bootstrap" "$WORK/systemctl.log"
    : > "$WORK/install.log"
    printf 'AGENT_ID=x\n' > "$AGENT_CONFIG_DIR/agent.conf"
    AGENT_TIME_SYNC_MODE=""
}

echo "=== TIME SYNC MODE ==="

# 1 — Mode resolution: default, option, saved, override, invalid.
reset
resolve_time_sync_mode
[[ "$AGENT_TIME_SYNC_MODE" == "chrony" ]] &&
    pass "No option and nothing saved: chrony" ||
    fail "No option and nothing saved: chrony"

reset
AGENT_TIME_SYNC_MODE="existing"
resolve_time_sync_mode
[[ "$AGENT_TIME_SYNC_MODE" == "existing" ]] &&
    pass "INFRAGUARD_TIME_SYNC=existing is used" ||
    fail "INFRAGUARD_TIME_SYNC=existing is used"

reset
printf 'TIME_SYNC_MODE=existing\n' >> "$AGENT_CONFIG_DIR/agent.conf"
resolve_time_sync_mode
[[ "$AGENT_TIME_SYNC_MODE" == "existing" ]] &&
    pass "Upgrade without the option keeps the saved mode (existing)" ||
    fail "Upgrade without the option keeps the saved mode (existing)"

reset
printf 'TIME_SYNC_MODE=existing\n' >> "$AGENT_CONFIG_DIR/agent.conf"
AGENT_TIME_SYNC_MODE="chrony"
resolve_time_sync_mode
[[ "$AGENT_TIME_SYNC_MODE" == "chrony" ]] &&
    pass "The option overrides the saved mode" ||
    fail "The option overrides the saved mode"

for bad in ntp 'existing;id' 'Existing' ' existing'; do
    reset
    AGENT_TIME_SYNC_MODE="$bad"

    if ! resolve_time_sync_mode && grep -q 'must be chrony or existing' "$WORK/install.log"; then
        pass "Rejected INFRAGUARD_TIME_SYNC='$bad'"
    else
        fail "Rejected INFRAGUARD_TIME_SYNC='$bad'"
    fi
done

reset
printf 'TIME_SYNC_MODE=bogus\n' >> "$AGENT_CONFIG_DIR/agent.conf"
! resolve_time_sync_mode &&
    pass "A tampered saved mode is rejected" ||
    fail "A tampered saved mode is rejected"

# 2 — existing mode on a synchronised timesyncd host: nothing installed.
reset
AGENT_TIME_SYNC_MODE="existing"
TIMEDATECTL_OUTPUT=$'NTP=yes\nNTPSynchronized=yes'
ACTIVE_SERVICE="systemd-timesyncd"

if bootstrap_time_sync &&
   [[ ! -e "$WORK/chrony-bootstrap" ]] &&
   grep -q 'Keeping the existing time service (systemd-timesyncd, NTP=yes)' "$WORK/install.log"; then
    pass "existing: synchronised timesyncd host is kept; chrony bootstrap not run"
else
    fail "existing: synchronised timesyncd host is kept; chrony bootstrap not run"
    cat "$WORK/install.log"
fi

# 3 — existing mode on an unsynchronised host: the install stops.
reset
AGENT_TIME_SYNC_MODE="existing"
TIMEDATECTL_OUTPUT=$'NTP=yes\nNTPSynchronized=no'

if ! bootstrap_time_sync &&
   [[ ! -e "$WORK/chrony-bootstrap" ]] &&
   grep -q 'not synchronised (NTPSynchronized=no, time service: systemd-timesyncd)' "$WORK/install.log"; then
    pass "existing: unsynchronised clock stops the install with the reason"
else
    fail "existing: unsynchronised clock stops the install with the reason"
    cat "$WORK/install.log"
fi

# 4 — chrony mode: bootstrap runs and the replacement is announced.
reset
TIMEDATECTL_OUTPUT=$'NTP=yes\nNTPSynchronized=yes'

if bootstrap_time_sync &&
   [[ -e "$WORK/chrony-bootstrap" ]] &&
   grep -q 'replaces systemd-timesyncd.*INFRAGUARD_TIME_SYNC=existing' "$WORK/install.log"; then
    pass "chrony: bootstrap runs and says it replaces timesyncd and how to opt out"
else
    fail "chrony: bootstrap runs and says it replaces timesyncd and how to opt out"
    cat "$WORK/install.log"
fi

# 5 — existing mode removes InfraGuard's earlier time-sync unit.
reset
TIME_SYNC_INSTALL_DIR="$WORK/lib/infraguard-time-sync"
TIME_SYNC_SCRIPT_FILE="$TIME_SYNC_INSTALL_DIR/time_sync.sh"
TIME_SYNC_UNIT_FILE="$WORK/systemd/infraguard-time-sync.service"
mkdir -p "$TIME_SYNC_INSTALL_DIR" "$WORK/systemd"
touch "$TIME_SYNC_SCRIPT_FILE" "$TIME_SYNC_UNIT_FILE"
AGENT_TIME_SYNC_MODE="existing"

if install_time_sync_runtime &&
   [[ ! -e "$TIME_SYNC_UNIT_FILE" && ! -e "$TIME_SYNC_INSTALL_DIR" ]] &&
   grep -qx reload "$WORK/systemctl.log" &&
   grep -q 'Removed InfraGuard.s time-sync unit' "$WORK/install.log"; then
    pass "existing: earlier InfraGuard time-sync unit and script removed"
else
    fail "existing: earlier InfraGuard time-sync unit and script removed"
    cat "$WORK/install.log"
fi

reset
AGENT_TIME_SYNC_MODE="existing"

if install_time_sync_runtime && [[ ! -e "$WORK/systemctl.log" ]]; then
    pass "existing: nothing to remove, no daemon-reload"
else
    fail "existing: nothing to remove, no daemon-reload"
fi

reset
mkdir -p "$TIME_SYNC_INSTALL_DIR"
ln -s /etc/passwd "$TIME_SYNC_UNIT_FILE"
AGENT_TIME_SYNC_MODE="existing"

if ! install_time_sync_runtime && [[ -L "$TIME_SYNC_UNIT_FILE" ]]; then
    pass "existing: a symlinked unit is refused, not followed"
else
    fail "existing: a symlinked unit is refused, not followed"
fi
rm -f "$TIME_SYNC_UNIT_FILE"

# 6 — The mode is saved once in agent.conf.
reset
printf 'TIME_SYNC_MODE=chrony\n' >> "$AGENT_CONFIG_DIR/agent.conf"
MASTER_ENDPOINT=""
RUNTIME_INTERVAL=""
DIAGNOSTIC_INTERVAL=""
AGENT_SERVICES=""
AGENT_TIME_SYNC_MODE="existing"

if configure_runtime &&
   [[ "$(grep -c '^TIME_SYNC_MODE=' "$AGENT_CONFIG_DIR/agent.conf")" == "1" ]] &&
   grep -qx 'TIME_SYNC_MODE=existing' "$AGENT_CONFIG_DIR/agent.conf" &&
   grep -qx 'AGENT_ID=x' "$AGENT_CONFIG_DIR/agent.conf"; then
    pass "Mode saved once in agent.conf, other settings kept"
else
    fail "Mode saved once in agent.conf, other settings kept"
    cat "$AGENT_CONFIG_DIR/agent.conf"
fi

# 7 — Clock diagnostic per mode.
source "$ROOT/core/results.sh"
RUN_TIMESTAMP="2026-11-18T10:00:00Z"

clock_with() {
    # $1 mode, $2 chronyc works (yes/no)
    TIME_SYNC_MODE="$1"
    CHRONYC_WORKS="$2"
    source "$ROOT/modules/clock.sh"
    check_clock
}

chronyc() {
    [[ "$CHRONYC_WORKS" == "yes" ]] || return 1
    echo "B97DBE7A,10.0.0.5,3,1794924749.6,0.000100000,0,0,0,0,0,0,0,1039.1,Normal"
}

TIMEDATECTL_OUTPUT=$'NTP=yes\nNTPSynchronized=yes'
clock_with existing no
if [[ "${RESULT_METADATA[status]}" == "OK" &&
      "${RESULT_METRICS[synchronized]}" == "yes" &&
      -z "${RESULT_METRICS[offset_seconds]+set}" ]]; then
    pass "existing, no chrony: synchronised from timedatectl (no offset)"
else
    fail "existing, no chrony: synchronised from timedatectl (no offset)"
    declare -p RESULT_METADATA RESULT_METRICS
fi

TIMEDATECTL_OUTPUT=$'NTP=no\nNTPSynchronized=yes'
clock_with existing no
if [[ "${RESULT_METADATA[status]}" == "WARNING" && "${RESULT_METRICS[synchronized]}" == "no" ]]; then
    pass "existing, time service stopped: not synchronised although the kernel flag is still set"
else
    fail "existing, time service stopped: not synchronised although the kernel flag is still set"
fi

TIMEDATECTL_OUTPUT=$'NTP=yes\nNTPSynchronized=yes'
clock_with chrony no
if [[ "${RESULT_METADATA[status]}" == "WARNING" && "${RESULT_METRICS[synchronized]}" == "unknown" ]]; then
    pass "chrony mode, chrony down: unknown, no timedatectl fallback"
else
    fail "chrony mode, chrony down: unknown, no timedatectl fallback"
fi

clock_with existing yes
if [[ "${RESULT_METRICS[synchronized]}" == "yes" &&
      "${RESULT_METRICS[offset_seconds]}" == "0.000100000" &&
      "${RESULT_METRICS[time_source]}" == "10.0.0.5" ]]; then
    pass "existing with chrony running: full chrony details"
else
    fail "existing with chrony running: full chrony details"
fi

echo
echo "=== RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"

if (( failed != 0 )); then
    exit 1
fi

echo "TIME SYNC MODE: PASS"
