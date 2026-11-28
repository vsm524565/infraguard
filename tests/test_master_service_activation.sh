#!/usr/bin/env bash

# InfraGuard Master installer — service activation and SELinux labeling.
# systemctl, journalctl, sleep and the SELinux tools are simulated;
# no system service or file label is changed.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALLER="$ROOT/master-installer/install.sh"

# Load selected production functions without invoking main().
eval "$(
    for function in \
        service_property \
        log_service_journal \
        verify_master_service_stable \
        selinux_is_enabled \
        ensure_semanage \
        apply_selinux_labels

    do
        definition="$(sed -n "/^${function}() {/,/^}/p" "$INSTALLER")"

        if [[ -z "$definition" ]]; then
            echo "echo 'FAIL: ${function}() not found' >&2; exit 1"
        fi

        printf '%s\n' "$definition"
    done
)"

WORK_DIR="$(mktemp -d)"
trap 'rm -rf -- "$WORK_DIR"' EXIT

INSTALL_LOG="$WORK_DIR/install.log"
MASTER_INSTALL_DIR="$WORK_DIR/infraguard-master"
MASTER_LIVENESS_SERVICE_UNIT="$WORK_DIR/infraguard-fleet-liveness.service"
MASTER_LIVENESS_TIMER_UNIT="$WORK_DIR/infraguard-fleet-liveness.timer"
LIVENESS_SELINUX_ENTRYPOINT_PATTERN='/usr/local/lib/infraguard-master/master/fleet_liveness\.sh'
MASTER_ALERTS_SERVICE_UNIT="$WORK_DIR/infraguard-alerts.service"
MASTER_ALERTS_TIMER_UNIT="$WORK_DIR/infraguard-alerts.timer"
MASTER_ALERTS_COMMAND="$WORK_DIR/infraguard-alerts"
MASTER_OPERATOR_SERVICE_UNIT="$WORK_DIR/infraguard-operator.service"
MASTER_OPERATOR_COMMAND="$WORK_DIR/infraguard-operator"
# Written only for a custom state directory (acknowledge slice).
MASTER_OPERATOR_STATE_DROPIN="$WORK_DIR/infraguard-operator.service.d/state-paths.conf"
PACKAGE_MANAGER="dnf"
TIME_SYNC_INSTALL_DIR="$WORK_DIR/infraguard-time-sync"
MASTER_TIME_SYNC_UNIT="$WORK_DIR/infraguard-time-sync.service"
MASTER_SYSTEMD_UNIT="$WORK_DIR/infraguard-master.service"

passed=0
failed=0

log_info() { :; }
log_error() { printf '%s\n' "$1" >> "$INSTALL_LOG"; }

pass() {
    echo "PASS: $1"
    passed=$((passed + 1))
}

fail() {
    echo "FAIL: $1"
    failed=$((failed + 1))
}

# ---------------------------------------------------------------------
# Simulated systemd: each property returns a scripted value per poll.
# MOCK_<PROPERTY> holds space-separated values; the last one repeats.
# ---------------------------------------------------------------------
POLL=0

sleep() {
    POLL=$((POLL + 1))
}

mock_value() {
    local -a values
    read -r -a values <<< "$1"

    if (( POLL < ${#values[@]} )); then
        printf '%s\n' "${values[$POLL]}"
    else
        printf '%s\n' "${values[-1]}"
    fi
}

systemctl() {
    local property=""
    local argument

    for argument in "$@"; do
        case "$argument" in
            --property=*) property="${argument#--property=}" ;;
        esac
    done

    case "$property" in
        MainPID) mock_value "$MOCK_MAINPID" ;;
        NRestarts) mock_value "$MOCK_NRESTARTS" ;;
        ActiveState) mock_value "$MOCK_ACTIVE" ;;
        SubState) mock_value "$MOCK_SUB" ;;
        *) return 1 ;;
    esac
}

journalctl() {
    echo "mock journal line"
}

reset_service_mock() {
    POLL=0
    : > "$INSTALL_LOG"
    MASTER_SERVICE_SETTLE_SECONDS=5
    MOCK_MAINPID="100"
    MOCK_NRESTARTS="0"
    MOCK_ACTIVE="active"
    MOCK_SUB="running"
}

echo "=== MASTER SERVICE ACTIVATION ==="

# 1 — A healthy service passes after the full settle window.
reset_service_mock

if verify_master_service_stable && (( POLL == 5 )); then
    pass "Stable service accepted after settle window"
else
    fail "Stable service accepted after settle window"
fi

# 2 — Crash loop: systemd restarted the Master (new PID, NRestarts up).
reset_service_mock
MOCK_MAINPID="100 100 0 200"
MOCK_NRESTARTS="0 0 0 1"

if ! verify_master_service_stable &&
   grep -q 'not stable' "$INSTALL_LOG" &&
   grep -q 'mock journal line' "$INSTALL_LOG"; then
    pass "Crash-looping service rejected with journal captured"
else
    fail "Crash-looping service rejected with journal captured"
fi

# 3 — Waiting in auto-restart between crashes.
reset_service_mock
MOCK_ACTIVE="active activating"
MOCK_SUB="running auto-restart"

if ! verify_master_service_stable; then
    pass "Service in auto-restart rejected"
else
    fail "Service in auto-restart rejected"
fi

# 4 — Process exited and the unit failed.
reset_service_mock
MOCK_ACTIVE="active active failed"
MOCK_SUB="running running failed"

if ! verify_master_service_stable; then
    pass "Failed service rejected"
else
    fail "Failed service rejected"
fi

# 5 — No main process right after start.
reset_service_mock
MOCK_MAINPID="0"

if ! verify_master_service_stable && (( POLL == 0 )); then
    pass "Missing main process rejected immediately"
else
    fail "Missing main process rejected immediately"
fi

# 6 — Invalid settle window is refused.
reset_service_mock
MASTER_SERVICE_SETTLE_SECONDS="abc"

if ! verify_master_service_stable; then
    pass "Invalid settle window rejected"
else
    fail "Invalid settle window rejected"
fi

unset -f systemctl journalctl sleep

# ---------------------------------------------------------------------
# Simulated SELinux tools.
# ---------------------------------------------------------------------
SEL_LOG="$WORK_DIR/selinux.log"

selinuxenabled() {
    [[ "$MOCK_SELINUX" == "enabled" ]]
}

semanage() {
    printf 'semanage %s\n' "$*" >> "$SEL_LOG"

    if [[ "$*" == "fcontext --list --locallist" &&
          "$MOCK_RULE_EXISTS" == "true" ]]; then
        printf '%s    all files    system_u:object_r:bin_t:s0\n' \
            "$LIVENESS_SELINUX_ENTRYPOINT_PATTERN"
    fi
}

restorecon() {
    printf 'restorecon %s\n' "$*" >> "$SEL_LOG"
}

# Return the label configured for each checked file.
stat() {
    case "${@: -1}" in
        */receiver.py) printf '%s\n' "$MOCK_RECEIVER_LABEL" ;;
        */fleet_liveness.sh) printf '%s\n' "$MOCK_LIVENESS_LABEL" ;;
        *) return 1 ;;
    esac
}

reset_selinux_mock() {
    : > "$SEL_LOG"
    : > "$INSTALL_LOG"
    MOCK_SELINUX="enabled"
    MOCK_RULE_EXISTS="false"
    MOCK_RECEIVER_LABEL="system_u:object_r:lib_t:s0"
    MOCK_LIVENESS_LABEL="system_u:object_r:bin_t:s0"
    PACKAGE_MANAGER="dnf"
    mkdir -p "$MASTER_INSTALL_DIR/master"
    # chrony mode: the time-sync files are installed.
    mkdir -p "$TIME_SYNC_INSTALL_DIR"
    touch "$MASTER_TIME_SYNC_UNIT"
}

echo
echo "=== MASTER SELINUX LABELING ==="

# 7 — SELinux disabled: nothing is relabeled.
reset_selinux_mock
MOCK_SELINUX="disabled"

if apply_selinux_labels && [[ ! -s "$SEL_LOG" ]]; then
    pass "Labeling skipped when SELinux is disabled"
else
    fail "Labeling skipped when SELinux is disabled"
fi

# 8 — First install adds the liveness rule and relabels every path.
reset_selinux_mock

if apply_selinux_labels &&
   grep -Fq "semanage fcontext --add --type bin_t $LIVENESS_SELINUX_ENTRYPOINT_PATTERN" "$SEL_LOG" &&
   grep -Fq "restorecon -R -F -- $MASTER_INSTALL_DIR $MASTER_SYSTEMD_UNIT" "$SEL_LOG" &&
   grep -Fq "$MASTER_LIVENESS_TIMER_UNIT" "$SEL_LOG" &&
   grep -Fq "$MASTER_ALERTS_TIMER_UNIT $MASTER_ALERTS_COMMAND $MASTER_OPERATOR_SERVICE_UNIT $MASTER_OPERATOR_COMMAND $TIME_SYNC_INSTALL_DIR $MASTER_TIME_SYNC_UNIT" "$SEL_LOG" &&
   ! grep -Fq "state-paths.conf" "$SEL_LOG"; then
    pass "Liveness rule added and installed files relabeled (no drop-in: none passed)"
else
    fail "Liveness rule added and installed files relabeled"
fi

# 8a — A custom state directory's operator drop-in is relabeled too.
reset_selinux_mock
mkdir -p "$(dirname "$MASTER_OPERATOR_STATE_DROPIN")"
touch "$MASTER_OPERATOR_STATE_DROPIN"

if apply_selinux_labels &&
   grep -Fq "$MASTER_OPERATOR_COMMAND $MASTER_OPERATOR_STATE_DROPIN" "$SEL_LOG"; then
    pass "Operator state-paths drop-in relabeled when present"
else
    fail "Operator state-paths drop-in relabeled when present: $(cat "$SEL_LOG")"
fi
rm -rf -- "$(dirname "$MASTER_OPERATOR_STATE_DROPIN")"

# 8b — TIME_SYNC_MODE=existing: the installer has just removed the
# time-sync files, so they are not passed to restorecon, which fails on a
# missing path (lab, AlmaLinux 10.2: every such upgrade rolled back).
reset_selinux_mock
rm -rf -- "$TIME_SYNC_INSTALL_DIR" "$MASTER_TIME_SYNC_UNIT"

if apply_selinux_labels &&
   grep -Fq "restorecon -R -F -- $MASTER_INSTALL_DIR" "$SEL_LOG" &&
   ! grep -Fq "infraguard-time-sync" "$SEL_LOG"; then
    pass "Removed time-sync files not relabeled (existing time service)"
else
    fail "Removed time-sync files not relabeled (existing time service)"
fi

# 9 — Reinstall modifies the existing rule instead of failing on --add.
reset_selinux_mock
MOCK_RULE_EXISTS="true"

if apply_selinux_labels &&
   grep -Fq "semanage fcontext --modify --type bin_t" "$SEL_LOG" &&
   ! grep -Fq "semanage fcontext --add" "$SEL_LOG"; then
    pass "Existing liveness rule modified on reinstall"
else
    fail "Existing liveness rule modified on reinstall"
fi

# 10 — A /tmp label left on the receiver fails the step.
reset_selinux_mock
MOCK_RECEIVER_LABEL="unconfined_u:object_r:user_tmp_t:s0"

if ! apply_selinux_labels &&
   grep -q 'Temporary SELinux label' "$INSTALL_LOG"; then
    pass "Leftover /tmp label rejected"
else
    fail "Leftover /tmp label rejected"
fi

# 11 — fleet_liveness.sh not bin_t fails the step.
reset_selinux_mock
MOCK_LIVENESS_LABEL="system_u:object_r:lib_t:s0"

if ! apply_selinux_labels &&
   grep -q 'Unexpected SELinux label' "$INSTALL_LOG"; then
    pass "Wrong liveness script label rejected"
else
    fail "Wrong liveness script label rejected"
fi

# 12 — Missing semanage on a non-RPM system fails clearly.
reset_selinux_mock
PACKAGE_MANAGER="apt-get"
unset -f semanage

if ! apply_selinux_labels &&
   grep -q 'semanage is required' "$INSTALL_LOG"; then
    pass "Missing semanage rejected"
else
    fail "Missing semanage rejected"
fi

unset -f selinuxenabled restorecon stat

# 13 — Staging must not copy the /tmp workspace labels ("cp -a").
staging_body="$(sed -n '/^prepare_staging_install() {/,/^}/p' "$INSTALLER")"

if grep -Eq '^[[:space:]]*cp -R -- ' <<< "$staging_body" &&
   ! grep -Eq '^[[:space:]]*cp -a' <<< "$staging_body"; then
    pass "Staging copy does not preserve source SELinux labels"
else
    fail "Staging copy does not preserve source SELinux labels"
fi

echo
echo "=== RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"

if (( failed != 0 )); then
    exit 1
fi

echo "MASTER SERVICE ACTIVATION: PASS"
