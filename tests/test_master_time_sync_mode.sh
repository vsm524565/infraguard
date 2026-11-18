#!/usr/bin/env bash

# InfraGuard — INFRAGUARD_TIME_SYNC=existing for the Master installer:
# the host's own time service is kept and the mode is saved in
# master.conf. timedatectl, systemctl and the chrony bootstrap are
# simulated; the real installer functions are used.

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

for name in resolve_time_sync_mode verify_existing_time_sync bootstrap_time_sync \
            remove_time_sync_runtime install_time_sync_runtime save_time_sync_mode \
            remove_config_version create_default_config; do
    eval "$(sed -n "/^${name}() {/,/^}/p" "$ROOT/master-installer/install.sh")"
    declare -F "$name" > /dev/null || { echo "missing: $name"; exit 1; }
done

log_info() { printf '%s\n' "$1" >> "$WORK/install.log"; }
log_error() { printf '%s\n' "$1" >> "$WORK/install.log"; }
chown() { :; }

TIMEDATECTL_OUTPUT=$'NTP=yes\nNTPSynchronized=yes'
ACTIVE_SERVICE="systemd-timesyncd"

timedatectl() { printf '%s\n' "$TIMEDATECTL_OUTPUT"; }

systemctl() {
    case "$1" in
        is-active) [[ "${@: -1}" == "$ACTIVE_SERVICE" ]] ;;
        daemon-reload) echo reload >> "$WORK/systemctl.log" ;;
        *) return 0 ;;
    esac
}

initialize_time_sync() { echo called >> "$WORK/chrony-bootstrap"; }

MASTER_CONFIG_DIR="$WORK/etc"
MASTER_INSTALL_DIR="/usr/local/lib/infraguard-master"
MASTER_STATE_DIR="/var/lib/infraguard-master"
MASTER_USER="infraguard-master"
MASTER_GROUP="infraguard-master"
MASTER_TIME_SYNC_SCRIPT="$WORK/lib/infraguard-time-sync/time_sync.sh"
MASTER_TIME_SYNC_UNIT="$WORK/systemd/infraguard-time-sync.service"
CONFIG="$MASTER_CONFIG_DIR/master.conf"
mkdir -p "$MASTER_CONFIG_DIR"

reset() {
    rm -f "$WORK/chrony-bootstrap" "$WORK/systemctl.log" "$CONFIG"
    : > "$WORK/install.log"
    MASTER_TIME_SYNC_MODE=""
}

echo "=== MASTER TIME SYNC MODE ==="

# 1 — Resolution: default, saved, override, invalid.
reset
resolve_time_sync_mode
[[ "$MASTER_TIME_SYNC_MODE" == "chrony" ]] &&
    pass "Fresh install defaults to chrony" ||
    fail "Fresh install defaults to chrony"

reset
printf 'MASTER_PORT=8080\nTIME_SYNC_MODE=existing\n' > "$CONFIG"
resolve_time_sync_mode
[[ "$MASTER_TIME_SYNC_MODE" == "existing" ]] &&
    pass "Upgrade without the option keeps the mode saved in master.conf" ||
    fail "Upgrade without the option keeps the mode saved in master.conf"

reset
printf 'TIME_SYNC_MODE=existing\n' > "$CONFIG"
MASTER_TIME_SYNC_MODE="chrony"
resolve_time_sync_mode
[[ "$MASTER_TIME_SYNC_MODE" == "chrony" ]] &&
    pass "The option overrides the saved mode" ||
    fail "The option overrides the saved mode"

for bad in ntp 'existing;id' 'Existing'; do
    reset
    MASTER_TIME_SYNC_MODE="$bad"
    ! resolve_time_sync_mode && grep -q 'must be chrony or existing' "$WORK/install.log" &&
        pass "Rejected INFRAGUARD_TIME_SYNC='$bad'" ||
        fail "Rejected INFRAGUARD_TIME_SYNC='$bad'"
done

# 2 — existing: synchronised host kept; unsynchronised host refused.
reset
MASTER_TIME_SYNC_MODE="existing"

if bootstrap_time_sync && [[ ! -e "$WORK/chrony-bootstrap" ]] &&
   grep -q 'Keeping the existing time service (systemd-timesyncd, NTP=yes)' "$WORK/install.log"; then
    pass "existing: synchronised timesyncd Master kept; chrony bootstrap not run"
else
    fail "existing: synchronised timesyncd Master kept; chrony bootstrap not run"
fi

reset
MASTER_TIME_SYNC_MODE="existing"
TIMEDATECTL_OUTPUT=$'NTP=yes\nNTPSynchronized=no'

if ! bootstrap_time_sync && [[ ! -e "$WORK/chrony-bootstrap" ]] &&
   grep -q 'not synchronised (NTPSynchronized=no' "$WORK/install.log"; then
    pass "existing: unsynchronised clock stops the install with the reason"
else
    fail "existing: unsynchronised clock stops the install with the reason"
fi
TIMEDATECTL_OUTPUT=$'NTP=yes\nNTPSynchronized=yes'

# 3 — chrony: bootstrap runs and the replacement is announced.
reset

if bootstrap_time_sync && [[ -e "$WORK/chrony-bootstrap" ]] &&
   grep -q 'replaces systemd-timesyncd.*INFRAGUARD_TIME_SYNC=existing' "$WORK/install.log"; then
    pass "chrony: bootstrap runs and names the opt-out"
else
    fail "chrony: bootstrap runs and names the opt-out"
fi

# 4 — existing: InfraGuard's earlier unit and script are removed.
reset
mkdir -p "$(dirname "$MASTER_TIME_SYNC_SCRIPT")" "$(dirname "$MASTER_TIME_SYNC_UNIT")"
touch "$MASTER_TIME_SYNC_SCRIPT" "$MASTER_TIME_SYNC_UNIT"
MASTER_TIME_SYNC_MODE="existing"

if install_time_sync_runtime &&
   [[ ! -e "$MASTER_TIME_SYNC_UNIT" && ! -e "$(dirname "$MASTER_TIME_SYNC_SCRIPT")" ]] &&
   grep -qx reload "$WORK/systemctl.log"; then
    pass "existing: earlier InfraGuard time-sync unit and script removed"
else
    fail "existing: earlier InfraGuard time-sync unit and script removed"
fi

# 5 — Mode saved in master.conf: fresh, upgrade, unchanged, not set.
reset
MASTER_TIME_SYNC_MODE="existing"

if create_default_config &&
   [[ "$(cat "$CONFIG")" == $'MASTER_BIND_ADDRESS=0.0.0.0\nMASTER_PORT=8080\nMASTER_STATE_DIR=/var/lib/infraguard-master\nTIME_SYNC_MODE=existing' ]]; then
    pass "Fresh master.conf records TIME_SYNC_MODE"
else
    fail "Fresh master.conf records TIME_SYNC_MODE"
    cat "$CONFIG"
fi

reset
printf 'MASTER_VERSION=0.3.0\nMASTER_BIND_ADDRESS=0.0.0.0\nMASTER_PORT=8080\nTIME_SYNC_MODE=chrony\n' > "$CONFIG"
chmod 0640 "$CONFIG"
MASTER_TIME_SYNC_MODE="existing"

if create_default_config &&
   [[ "$(cat "$CONFIG")" == $'MASTER_BIND_ADDRESS=0.0.0.0\nMASTER_PORT=8080\nTIME_SYNC_MODE=existing' ]] &&
   [[ "$(stat -c %a "$CONFIG")" == "640" ]]; then
    pass "Upgrade replaces the saved mode in place (and still drops MASTER_VERSION)"
else
    fail "Upgrade replaces the saved mode in place (and still drops MASTER_VERSION)"
    cat "$CONFIG"
fi

before="$(stat -c %Y.%i "$CONFIG")"
sleep 1

if create_default_config && [[ "$(stat -c %Y.%i "$CONFIG")" == "$before" ]]; then
    pass "Same mode again: master.conf not rewritten"
else
    fail "Same mode again: master.conf not rewritten"
fi

reset
printf 'MASTER_PORT=8080\n' > "$CONFIG"
MASTER_TIME_SYNC_MODE=""

if create_default_config && [[ "$(cat "$CONFIG")" == "MASTER_PORT=8080" ]]; then
    pass "No mode resolved: master.conf left alone"
else
    fail "No mode resolved: master.conf left alone"
fi

echo
echo "=== RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"

if (( failed != 0 )); then
    exit 1
fi

echo "MASTER TIME SYNC MODE: PASS"
