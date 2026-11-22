#!/usr/bin/env bash

# InfraGuard Master — alerting installation (Master 0.4.0).
# Part 1 runs the real infraguard_alerts.py against an isolated state
# directory. Part 2 tests the installer's alerting steps with mocks. No
# real service, timer, configuration or Telegram is touched.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ALERTS="$ROOT/master/infraguard_alerts.py"
INSTALLER="$ROOT/master-installer/install.sh"

WORK_DIR="$(mktemp -d)"
trap 'rm -rf -- "$WORK_DIR"' EXIT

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

# ---------------------------------------------------------------------
# Part 1: infraguard_alerts.py
# ---------------------------------------------------------------------
STATE="$WORK_DIR/state"
mkdir -p "$STATE/registry"

run_alerts() {
    INFRAGUARD_MASTER_STATE_DIR="$STATE" \
    INFRAGUARD_MASTER_CONFIG_FILE="$WORK_DIR/master.conf" \
    INFRAGUARD_MASTER_BIND_ADDRESS="127.0.0.1" \
    INFRAGUARD_MASTER_PORT="9" \
    INFRAGUARD_ALERTING_CONFIG_FILE="$WORK_DIR/alerting.conf" \
        python3 "$ALERTS" "$@"
}

echo "=== ALERTING COMMAND ==="

# 1 — A run without alerting.conf records state and sends nothing.
if run_alerts run > "$WORK_DIR/run.out" 2>&1 &&
   [[ -f "$STATE/alerts/cursor.json" && -f "$STATE/alerts/state.json" ]] &&
   grep -q "Alerting started: 0 open problem" "$WORK_DIR/run.out"; then
    pass "First run without a channel: state created, nothing sent"
else
    fail "First run without a channel: state created, nothing sent"
    cat "$WORK_DIR/run.out"
fi

# 2 — A broken alerting.conf does not stop the run; it is reported.
printf 'ALERT_CHANNELS=telegram\nALERT_TELEGRAM_TOKEN=nope\n' > "$WORK_DIR/alerting.conf"

if run_alerts run > "$WORK_DIR/run.out" 2>&1 &&
   grep -q "alerting.conf: ALERT_TELEGRAM_TOKEN" "$WORK_DIR/run.out" &&
   ! grep -q "nope" "$WORK_DIR/run.out"; then
    pass "Invalid settings reported without their value; the run continues"
else
    fail "Invalid settings reported without their value; the run continues"
    cat "$WORK_DIR/run.out"
fi
rm -f "$WORK_DIR/alerting.conf"

# 3 — setup and test need root; a wrong command shows the usage.
if (( EUID != 0 )); then
    set +e
    run_alerts setup > /dev/null 2>&1; setup_rc=$?
    run_alerts test > /dev/null 2>&1; test_rc=$?
    run_alerts nonsense > /dev/null 2>&1; usage_rc=$?
    set -e

    [[ "$setup_rc:$test_rc:$usage_rc" == "2:2:2" ]] &&
        pass "setup and test refuse to run without root; unknown command shows usage" ||
        fail "setup and test refuse to run without root ($setup_rc:$test_rc:$usage_rc)"
fi

# 4 — Nothing listens on the receiver port used here (9), so after two
#     runs the receiver check has opened an incident; status lists it.
if run_alerts status > "$WORK_DIR/status.out" 2>&1 &&
   grep -q "^CRITICAL master/receiver  Master receiver not responding" "$WORK_DIR/status.out" &&
   grep -q "(not sent yet)" "$WORK_DIR/status.out"; then
    pass "Receiver not answering twice: incident open, listed by status, not sent without a channel"
else
    fail "Receiver not answering twice: incident open, listed by status, not sent without a channel"
    cat "$WORK_DIR/status.out"
fi

# ---------------------------------------------------------------------
# Part 2: installer steps
# ---------------------------------------------------------------------
eval "$(
    for function in \
        create_default_alerting_config \
        install_alerting_units \
        enable_alerts_timer \
        stop_alerts_timer \
        restore_alerts_timer_state \
        offer_alert_setup \
        log_service_journal
    do
        definition="$(sed -n "/^${function}() {/,/^}/p" "$INSTALLER")"

        if [[ -z "$definition" ]]; then
            echo "echo 'FAIL: ${function}() not found' >&2; exit 1"
        fi

        printf '%s\n' "$definition"
    done
)"

INSTALL_LOG="$WORK_DIR/install.log"
SYSTEMCTL_LOG="$WORK_DIR/systemctl.log"
MASTER_CONFIG_DIR="$WORK_DIR/etc"
MASTER_GROUP="infraguard-master"
MASTER_INSTALL_DIR="$WORK_DIR/lib"
MASTER_ALERTS_SERVICE_UNIT="$WORK_DIR/systemd/infraguard-alerts.service"
MASTER_ALERTS_TIMER_UNIT="$WORK_DIR/systemd/infraguard-alerts.timer"
MASTER_ALERTS_COMMAND="$WORK_DIR/sbin/infraguard-alerts"
mkdir -p "$MASTER_CONFIG_DIR" "$WORK_DIR/systemd" "$WORK_DIR/sbin"

log_info() { printf '%s\n' "$1" >> "$INSTALL_LOG"; }
log_error() { printf '%s\n' "$1" >> "$INSTALL_LOG"; }
journalctl() { echo "mock journal line"; }
CHOWN_LOG="$WORK_DIR/chown.log"
chown() { printf '%s\n' "$*" >> "$CHOWN_LOG"; }
# install(1) without -o/-g, which need root.
install() {
    local args=()
    while (( $# )); do
        case "$1" in
            -o|-g) shift 2 ;;
            *) args+=("$1"); shift ;;
        esac
    done
    command install "${args[@]}"
}

echo
echo "=== ALERTING CONFIGURATION ==="

# 5 — Fresh: created with no channel, private, owned root:infraguard-master.
: > "$CHOWN_LOG"
if create_default_alerting_config &&
   [[ "$(stat -c %a "$MASTER_CONFIG_DIR/alerting.conf")" == "640" ]] &&
   grep -qx 'ALERT_CHANNELS=' "$MASTER_CONFIG_DIR/alerting.conf" &&
   grep -q "^root:infraguard-master " "$CHOWN_LOG" &&
   [[ -z "$(find "$MASTER_CONFIG_DIR" -name '.alerting.conf.*')" ]]; then
    pass "Fresh alerting.conf: no channel, 0640, root:infraguard-master, no temporary file left"
else
    fail "Fresh alerting.conf"
    cat "$INSTALL_LOG"
fi

# 6 — Existing settings (with a token) are kept byte for byte.
printf 'ALERT_CHANNELS=telegram\nALERT_TELEGRAM_TOKEN=kept\n' > "$MASTER_CONFIG_DIR/alerting.conf"
before="$(sha256sum < "$MASTER_CONFIG_DIR/alerting.conf")"

if create_default_alerting_config &&
   [[ "$(sha256sum < "$MASTER_CONFIG_DIR/alerting.conf")" == "$before" ]]; then
    pass "Existing alerting.conf kept on upgrade"
else
    fail "Existing alerting.conf kept on upgrade"
fi

# 7 — A symlink is refused and its target left alone.
rm -f "$MASTER_CONFIG_DIR/alerting.conf"
printf 'target\n' > "$WORK_DIR/target"
ln -s "$WORK_DIR/target" "$MASTER_CONFIG_DIR/alerting.conf"

if ! create_default_alerting_config 2>/dev/null &&
   [[ "$(cat "$WORK_DIR/target")" == "target" ]]; then
    pass "Symlinked alerting.conf refused"
else
    fail "Symlinked alerting.conf refused"
fi
rm -f "$MASTER_CONFIG_DIR/alerting.conf"

echo
echo "=== ALERTING UNITS ==="

# 8 — Missing packaged files stop the installation.
if ! install_alerting_units 2>/dev/null; then
    pass "Missing alerting files refused"
else
    fail "Missing alerting files refused"
fi

# 9 — Units 0644, command 0755.
mkdir -p "$MASTER_INSTALL_DIR/systemd" "$MASTER_INSTALL_DIR/bin"
cp "$ROOT/packaging/systemd/infraguard-alerts.service" "$ROOT/packaging/systemd/infraguard-alerts.timer" \
    "$MASTER_INSTALL_DIR/systemd/"
cp "$ROOT/packaging/infraguard-alerts" "$MASTER_INSTALL_DIR/bin/"

if install_alerting_units &&
   [[ "$(stat -c %a "$MASTER_ALERTS_SERVICE_UNIT")" == "644" ]] &&
   [[ "$(stat -c %a "$MASTER_ALERTS_TIMER_UNIT")" == "644" ]] &&
   [[ "$(stat -c %a "$MASTER_ALERTS_COMMAND")" == "755" ]]; then
    pass "Alerting units installed 0644 and the command 0755"
else
    fail "Alerting units installed 0644 and the command 0755"
fi

# 10 — The unit runs as the service user through python3.
if grep -qx 'User=infraguard-master' "$MASTER_ALERTS_SERVICE_UNIT" &&
   grep -q '^ExecStart=/usr/bin/python3 /usr/local/lib/infraguard-master/master/infraguard_alerts.py run$' \
       "$MASTER_ALERTS_SERVICE_UNIT"; then
    pass "Service runs infraguard_alerts.py run as infraguard-master via python3"
else
    fail "Service runs infraguard_alerts.py run as infraguard-master via python3"
fi

echo
echo "=== ALERTING TIMER ==="

systemctl() {
    local action="$1"
    local unit

    printf '%s\n' "$*" >> "$SYSTEMCTL_LOG"
    shift
    [[ "${1:-}" == "--quiet" ]] && shift
    unit="${1:-}"

    case "$action:$unit" in
        is-enabled:infraguard-alerts.timer) [[ "$TIMER_ENABLED" == "true" ]] ;;
        is-active:infraguard-alerts.timer) [[ "$TIMER_ACTIVE" == "true" ]] ;;
        enable:infraguard-alerts.timer) TIMER_ENABLED="true" ;;
        disable:infraguard-alerts.timer) TIMER_ENABLED="false" ;;
        start:infraguard-alerts.timer|restart:infraguard-alerts.timer) TIMER_ACTIVE="true" ;;
        stop:infraguard-alerts.timer) TIMER_ACTIVE="false" ;;
        start:infraguard-alerts.service) [[ "$RUN_FAILS" != "true" ]] ;;
        *) echo "Unexpected systemctl call: $action $unit" >&2; return 1 ;;
    esac
}

reset_timer_mock() {
    : > "$INSTALL_LOG"
    : > "$SYSTEMCTL_LOG"
    TIMER_ENABLED="false"
    TIMER_ACTIVE="false"
    RUN_FAILS="false"
}

# 11 — Enabling turns the timer on and runs once.
reset_timer_mock
if enable_alerts_timer > /dev/null &&
   [[ "$TIMER_ENABLED:$TIMER_ACTIVE" == "true:true" ]] &&
   grep -Fxq "start infraguard-alerts.service" "$SYSTEMCTL_LOG"; then
    pass "Alerting timer enabled and first run started"
else
    fail "Alerting timer enabled and first run started"
fi

# 12 — A failing first run fails the step, with the journal captured.
reset_timer_mock
RUN_FAILS="true"
if ! enable_alerts_timer > /dev/null &&
   grep -q "First alerting run failed" "$INSTALL_LOG" &&
   grep -q "mock journal line" "$INSTALL_LOG"; then
    pass "Failing first run stops the installation"
else
    fail "Failing first run stops the installation"
fi

# 13 — Rollback: stop, then restore the state from before the install.
for original in "false:false" "true:true"; do
    reset_timer_mock
    TIMER_ENABLED="true"; TIMER_ACTIVE="true"
    ALERTS_TIMER_WAS_ENABLED="${original%:*}"
    ALERTS_TIMER_WAS_ACTIVE="${original#*:}"

    if stop_alerts_timer && restore_alerts_timer_state &&
       [[ "$TIMER_ENABLED:$TIMER_ACTIVE" == "$original" ]]; then
        pass "Rollback restores the alerting timer to $original"
    else
        fail "Rollback restores the alerting timer to $original (got $TIMER_ENABLED:$TIMER_ACTIVE)"
    fi
done

ALERTS_TIMER_WAS_ENABLED="unknown"
if ! restore_alerts_timer_state 2>/dev/null; then
    pass "Unknown original timer state refused"
else
    fail "Unknown original timer state refused"
fi

echo
echo "=== SETUP OFFER ==="

SETUP_LOG="$WORK_DIR/setup.log"
printf '#!/bin/sh\necho called >> %s\n' "$SETUP_LOG" > "$MASTER_ALERTS_COMMAND"
chmod 0755 "$MASTER_ALERTS_COMMAND"

# 14 — Not a terminal (as here): never asks, prints how to set up later.
printf 'ALERT_CHANNELS=\n' > "$MASTER_CONFIG_DIR/alerting.conf"
output="$(offer_alert_setup < /dev/null)"

if [[ "$output" == *"sudo infraguard-alerts setup"* ]] && [[ ! -e "$SETUP_LOG" ]]; then
    pass "No terminal: setup not started, hint printed"
else
    fail "No terminal: setup not started, hint printed"
fi

# 15 — Already configured (an upgrade): nothing printed, nothing asked.
printf 'ALERT_CHANNELS=telegram\n' > "$MASTER_CONFIG_DIR/alerting.conf"
output="$(offer_alert_setup < /dev/null)"

if [[ -z "$output" && ! -e "$SETUP_LOG" ]]; then
    pass "Configured channel: no question on upgrade"
else
    fail "Configured channel: no question on upgrade ($output)"
fi

# 16 — The offer never fails the installation.
printf 'ALERT_CHANNELS=\n' > "$MASTER_CONFIG_DIR/alerting.conf"
if INFRAGUARD_ALERT_SETUP=no offer_alert_setup > /dev/null < /dev/null; then
    pass "Setup offer always returns success"
else
    fail "Setup offer always returns success"
fi

echo
echo "=== RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"

if (( failed != 0 )); then
    exit 1
fi

echo "MASTER ALERTING INSTALL: PASS"
