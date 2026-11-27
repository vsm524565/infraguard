#!/usr/bin/env bash

# InfraGuard Master — operator API installation (Master 0.4.5).
# Part 1 checks the packaged unit, command and manifest. Part 2 runs the
# real operator API and the packaged command on a temporary socket.
# Part 3 tests the installer's operator steps with mocks. No real
# service, group, socket or system file is touched.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALLER="$ROOT/master-installer/install.sh"
UNIT="$ROOT/packaging/systemd/infraguard-operator.service"
LAUNCHER="$ROOT/packaging/infraguard-operator"
MANIFEST="$ROOT/packaging/manifests/master.files"

WORK_DIR="$(mktemp -d)"
SERVER_PID=""
cleanup() {
    [[ -n "$SERVER_PID" ]] && kill "$SERVER_PID" 2>/dev/null || true
    rm -rf -- "$WORK_DIR"
}
trap cleanup EXIT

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

unit_has() {
    grep -qx -- "$1" "$UNIT"
}

# ---------------------------------------------------------------------
# Part 1: packaged files
# ---------------------------------------------------------------------
echo "=== PACKAGED FILES ==="

# 1 — Runs as the state owner with the operator group as primary group,
#     so the socket it creates belongs to infraguard-operator.
if unit_has 'User=infraguard-master' && unit_has 'Group=infraguard-operator' &&
   ! grep -q '^SupplementaryGroups=' "$UNIT"; then
    pass "Unit: user infraguard-master, primary group infraguard-operator, no extra groups"
else
    fail "Unit: user infraguard-master, primary group infraguard-operator, no extra groups"
fi

# 2 — The socket path agrees everywhere it is written down.
installer_socket="$(sed -n 's/^OPERATOR_SOCKET="${INFRAGUARD_OPERATOR_SOCKET:-\(.*\)}"$/\1/p' "$INSTALLER")"
unit_socket="$(sed -n 's/^Environment=INFRAGUARD_OPERATOR_SOCKET=//p' "$UNIT")"
api_socket="$(python3 -c "import sys; sys.path.insert(0, '$ROOT/master'); import operator_api; print(operator_api.DEFAULT_SOCKET)")"
cli_socket="$(python3 -c "import sys; sys.path.insert(0, '$ROOT/master'); import infraguard_operator; print(infraguard_operator.DEFAULT_SOCKET)")"

if [[ -n "$unit_socket" && "$unit_socket" == "$installer_socket" &&
      "$unit_socket" == "$api_socket" && "$unit_socket" == "$cli_socket" &&
      "$unit_socket" == /run/infraguard-operator/* ]] &&
   unit_has 'RuntimeDirectory=infraguard-operator' && unit_has 'RuntimeDirectoryMode=0750'; then
    pass "Socket path the same in unit, installer, API and CLI, inside the 0750 runtime directory"
else
    fail "Socket path: unit=$unit_socket installer=$installer_socket api=$api_socket cli=$cli_socket"
fi

# 3 — Sandboxed for a read-only service.
missing=""
for line in 'ProtectSystem=strict' 'ProtectHome=true' 'PrivateTmp=true' 'PrivateDevices=true' \
            'NoNewPrivileges=true' 'RestrictAddressFamilies=AF_UNIX' 'UMask=0077'; do
    unit_has "$line" || missing+=" $line"
done
if [[ -z "$missing" ]] && ! grep -q '^ReadWritePaths=' "$UNIT"; then
    pass "Unit: read-only file system, Unix sockets only, no write paths"
else
    fail "Unit sandbox missing:$missing"
fi

# 4 — Started through python3 (bin_t on SELinux) from the installed path.
if unit_has 'ExecStart=/usr/bin/python3 /usr/local/lib/infraguard-master/master/operator_api.py' &&
   unit_has 'Restart=on-failure' && unit_has 'WantedBy=multi-user.target'; then
    pass "Unit starts operator_api.py through python3, restarts on failure, enabled at boot"
else
    fail "Unit ExecStart, Restart or WantedBy"
fi

# 5 — Every file the service and the command need is in the package.
missing=""
for entry in 'master/operator_view.py' 'master/operator_api.py' 'master/infraguard_operator.py' \
             'master/receiver.py' \
             'packaging/systemd/infraguard-operator.service -> systemd/infraguard-operator.service' \
             'packaging/infraguard-operator -> bin/infraguard-operator'; do
    grep -Fxq -- "$entry" "$MANIFEST" || missing+=" [$entry]"
done
if [[ -z "$missing" ]]; then
    pass "Manifest ships the API, the CLI, the unit and the command"
else
    fail "Manifest missing:$missing"
fi

# 6 — The command runs the installed CLI and passes its arguments on.
if grep -qx 'exec /usr/bin/python3 /usr/local/lib/infraguard-master/master/infraguard_operator.py "$@"' "$LAUNCHER"; then
    pass "Command runs the installed CLI with its arguments"
else
    fail "Command runs the installed CLI with its arguments"
fi

if command -v systemd-analyze >/dev/null 2>&1; then
    # Only syntax problems count; unknown users or missing paths are
    # expected outside an installed Master.
    verify_out="$(systemd-analyze verify "$UNIT" 2>&1 || true)"
    if ! grep -Eqi 'unknown (key|section)|failed to parse|invalid' <<< "$verify_out"; then
        pass "systemd-analyze finds no syntax problem in the unit"
    else
        fail "systemd-analyze: $verify_out"
    fi
fi

# ---------------------------------------------------------------------
# Part 2: the real API and the packaged command
# ---------------------------------------------------------------------
echo
echo "=== API AND COMMAND ==="

STATE="$(python3 -c "import sys; sys.path.insert(0, '$ROOT/tests'); import operator_fixtures as fx; print(fx.build('$WORK_DIR'))")"
SOCKET="$WORK_DIR/op.sock"
TEST_LAUNCHER="$WORK_DIR/infraguard-operator"
sed "s|/usr/local/lib/infraguard-master/master/|$ROOT/master/|" "$LAUNCHER" > "$TEST_LAUNCHER"
chmod 0755 "$TEST_LAUNCHER"

INFRAGUARD_MASTER_STATE_DIR="$STATE" \
INFRAGUARD_MASTER_CONFIG_FILE="$WORK_DIR/none" \
INFRAGUARD_OPERATOR_SOCKET="$SOCKET" \
    python3 "$ROOT/master/operator_api.py" > "$WORK_DIR/api.log" 2>&1 &
SERVER_PID=$!

for _ in $(seq 50); do
    [[ -S "$SOCKET" ]] && break
    sleep 0.1
done

# 7 — The packaged command answers through the socket, as the
#     installer's check runs it.
if "$TEST_LAUNCHER" --socket "$SOCKET" agents --limit 1 > "$WORK_DIR/agents.out" 2>&1 &&
   grep -q '^HOST' "$WORK_DIR/agents.out"; then
    pass "Packaged command lists the fleet through the API"
else
    fail "Packaged command lists the fleet through the API"
    cat "$WORK_DIR/agents.out" "$WORK_DIR/api.log"
fi

# 8 — JSON and exit status come through the launcher unchanged.
set +e
"$TEST_LAUNCHER" --socket "$SOCKET" agent 44444444-4444-4444-8444-444444444444 --json > "$WORK_DIR/missing.out" 2>/dev/null
missing_rc=$?
"$TEST_LAUNCHER" --socket "$WORK_DIR/none.sock" agents > /dev/null 2>&1
unreachable_rc=$?
set -e
if [[ "$missing_rc" == 1 && "$unreachable_rc" == 3 ]] &&
   python3 -c "import json,sys; assert json.load(open(sys.argv[1]))['error']['code'] == 'not_found'" "$WORK_DIR/missing.out"; then
    pass "Command exit statuses (1 API error, 3 unreachable) and JSON pass through"
else
    fail "Command exit statuses: not found=$missing_rc unreachable=$unreachable_rc"
fi

kill "$SERVER_PID" 2>/dev/null; wait "$SERVER_PID" 2>/dev/null || true
SERVER_PID=""

# ---------------------------------------------------------------------
# Part 3: installer steps
# ---------------------------------------------------------------------
eval "$(
    for function in \
        create_master_account \
        install_operator_units \
        enable_operator_service \
        stop_operator_service \
        restore_operator_service_state \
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
GROUP_LOG="$WORK_DIR/group.log"
MASTER_USER="infraguard-master"
MASTER_GROUP="infraguard-master"
MASTER_STATE_DIR="$WORK_DIR/state"
MASTER_INSTALL_DIR="$WORK_DIR/lib"
MASTER_OPERATOR_SERVICE_UNIT="$WORK_DIR/systemd/infraguard-operator.service"
MASTER_OPERATOR_COMMAND="$WORK_DIR/bin/infraguard-operator"
OPERATOR_SOCKET="$WORK_DIR/run/operator.sock"
OPERATOR_START_SECONDS=3
mkdir -p "$WORK_DIR/systemd" "$WORK_DIR/bin" "$WORK_DIR/run"

log_info() { printf '%s\n' "$1" >> "$INSTALL_LOG"; }
log_error() { printf '%s\n' "$1" >> "$INSTALL_LOG"; }
journalctl() { echo "mock journal line"; }
sleep() { :; }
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
echo "=== OPERATOR GROUP ==="

EXISTING_GROUPS=" infraguard-master "
getent() { [[ "$1" == "group" && "$EXISTING_GROUPS" == *" $2 "* ]]; }
groupadd() { printf 'groupadd %s\n' "$*" >> "$GROUP_LOG"; EXISTING_GROUPS+="${*: -1} "; }
id() { [[ "$1" == "infraguard-master" ]]; }
useradd() { printf 'useradd %s\n' "$*" >> "$GROUP_LOG"; }
# Anything that would change an existing group's membership is recorded.
usermod() { printf 'usermod %s\n' "$*" >> "$GROUP_LOG"; }
gpasswd() { printf 'gpasswd %s\n' "$*" >> "$GROUP_LOG"; }
groupmod() { printf 'groupmod %s\n' "$*" >> "$GROUP_LOG"; }
groupdel() { printf 'groupdel %s\n' "$*" >> "$GROUP_LOG"; }

# 9 — A Master without the group (an upgrade from 0.4.4) gets it, as a
#     system group, and the existing account is left alone.
: > "$GROUP_LOG"
OPERATOR_GROUP="infraguard-operator"
if create_master_account > /dev/null &&
   [[ "$(cat "$GROUP_LOG")" == "groupadd --system infraguard-operator" ]]; then
    pass "Operator group created as a system group; Master account untouched"
else
    fail "Operator group creation: $(cat "$GROUP_LOG")"
fi

# 10 — Run again (every later upgrade): nothing is created, and the
#      existing group's membership is not touched.
: > "$GROUP_LOG"
if create_master_account > /dev/null && [[ ! -s "$GROUP_LOG" ]]; then
    pass "Existing operator group and its membership kept on upgrade"
else
    fail "Existing operator group and its membership kept on upgrade: $(cat "$GROUP_LOG")"
fi

# 11 — A failing groupadd fails the step.
EXISTING_GROUPS=" infraguard-master "
groupadd() { return 9; }
if ! create_master_account > /dev/null 2>&1; then
    pass "groupadd failure stops the installation"
else
    fail "groupadd failure stops the installation"
fi

echo
echo "=== OPERATOR UNIT AND COMMAND ==="

# 12 — Missing packaged files stop the installation.
if ! install_operator_units 2>/dev/null && grep -q "Operator API file not found" "$INSTALL_LOG"; then
    pass "Missing operator files refused"
else
    fail "Missing operator files refused"
fi

# 13 — Unit 0644, command 0755, both byte-identical to the package.
mkdir -p "$MASTER_INSTALL_DIR/systemd" "$MASTER_INSTALL_DIR/bin"
cp "$UNIT" "$MASTER_INSTALL_DIR/systemd/"
cp "$LAUNCHER" "$MASTER_INSTALL_DIR/bin/"
if install_operator_units &&
   [[ "$(stat -c %a "$MASTER_OPERATOR_SERVICE_UNIT")" == "644" ]] &&
   [[ "$(stat -c %a "$MASTER_OPERATOR_COMMAND")" == "755" ]] &&
   cmp -s "$UNIT" "$MASTER_OPERATOR_SERVICE_UNIT" && cmp -s "$LAUNCHER" "$MASTER_OPERATOR_COMMAND"; then
    pass "Unit installed 0644 and the command 0755, unchanged"
else
    fail "Unit installed 0644 and the command 0755, unchanged"
fi

# 14 — A symlink in the package is refused.
rm -f "$MASTER_INSTALL_DIR/bin/infraguard-operator"
ln -s "$LAUNCHER" "$MASTER_INSTALL_DIR/bin/infraguard-operator"
if ! install_operator_units 2>/dev/null; then
    pass "Symlinked packaged command refused"
else
    fail "Symlinked packaged command refused"
fi

echo
echo "=== OPERATOR SERVICE ==="

# The operator group in this test is the current user's group, so a real
# socket made here has the group the installer expects.
OPERATOR_GROUP="$(command id -gn)"

make_socket() {  # make_socket MODE
    rm -f "$OPERATOR_SOCKET"
    python3 -c "
import os, socket, sys
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.bind(sys.argv[1])
os.chmod(sys.argv[1], int(sys.argv[2], 8))
" "$OPERATOR_SOCKET" "$1"
}

systemctl() {
    local action="$1"
    local unit

    printf '%s\n' "$*" >> "$SYSTEMCTL_LOG"
    shift
    [[ "${1:-}" == "--quiet" ]] && shift
    unit="${1:-}"

    case "$action:$unit" in
        is-enabled:infraguard-operator.service) [[ "$SERVICE_ENABLED" == "true" ]] ;;
        is-active:infraguard-operator.service) [[ "$SERVICE_ACTIVE" == "true" ]] ;;
        enable:infraguard-operator.service) SERVICE_ENABLED="true" ;;
        disable:infraguard-operator.service) SERVICE_ENABLED="false" ;;
        start:infraguard-operator.service|restart:infraguard-operator.service)
            SERVICE_ACTIVE="true"
            [[ -n "$SOCKET_MODE" ]] && make_socket "$SOCKET_MODE"
            [[ "$START_FAILS" != "true" ]]
            ;;
        stop:infraguard-operator.service) SERVICE_ACTIVE="false"; rm -f "$OPERATOR_SOCKET" ;;
        *) echo "Unexpected systemctl call: $action $unit" >&2; return 1 ;;
    esac
}

COMMAND_LOG="$WORK_DIR/command.log"
set_command() {  # set_command EXIT_STATUS
    printf '#!/bin/sh\necho "$*" >> %s\nexit %s\n' "$COMMAND_LOG" "$1" > "$MASTER_OPERATOR_COMMAND"
    chmod 0755 "$MASTER_OPERATOR_COMMAND"
}

reset_service_mock() {
    : > "$INSTALL_LOG"
    : > "$SYSTEMCTL_LOG"
    : > "$COMMAND_LOG"
    rm -f "$OPERATOR_SOCKET"
    SERVICE_ENABLED="false"
    SERVICE_ACTIVE="false"
    START_FAILS="false"
    SOCKET_MODE="660"
    set_command 0
}

# 15 — Enable, restart (an upgrade runs the new code), socket 0660 with
#      the operator group, and one answered request through the command.
reset_service_mock
if enable_operator_service > /dev/null &&
   [[ "$SERVICE_ENABLED:$SERVICE_ACTIVE" == "true:true" ]] &&
   grep -Fxq "restart infraguard-operator.service" "$SYSTEMCTL_LOG" &&
   [[ "$(cat "$COMMAND_LOG")" == "--socket $OPERATOR_SOCKET agents --limit 1" ]] &&
   grep -q "Operator API enabled; socket 660 $OPERATOR_GROUP; first request answered." "$INSTALL_LOG"; then
    pass "Operator API enabled, restarted, socket checked, first request answered"
else
    fail "Operator API enabled, restarted, socket checked, first request answered"
    cat "$INSTALL_LOG" "$SYSTEMCTL_LOG" "$COMMAND_LOG"
fi

# 16 — No socket within the wait: the step fails with the journal.
reset_service_mock
SOCKET_MODE=""
if ! enable_operator_service > /dev/null &&
   grep -q "Operator API socket did not appear" "$INSTALL_LOG" &&
   grep -q "mock journal line" "$INSTALL_LOG" && [[ ! -s "$COMMAND_LOG" ]]; then
    pass "Socket that never appears fails the step, with the journal"
else
    fail "Socket that never appears fails the step, with the journal"
fi

# 17 — A socket others could connect to (0666) fails the step.
reset_service_mock
SOCKET_MODE="666"
if ! enable_operator_service > /dev/null &&
   grep -q "unexpected access: 666 $OPERATOR_GROUP (expected 660 $OPERATOR_GROUP)" "$INSTALL_LOG" &&
   [[ ! -s "$COMMAND_LOG" ]]; then
    pass "Socket with the wrong mode fails the step before any request"
else
    fail "Socket with the wrong mode fails the step before any request"
    cat "$INSTALL_LOG"
fi

# 18 — A socket owned by another group fails the step.
reset_service_mock
REAL_GROUP="$OPERATOR_GROUP"
OPERATOR_GROUP="infraguard-operator-not-this-one"
if ! enable_operator_service > /dev/null &&
   grep -q "unexpected access: 660 $REAL_GROUP" "$INSTALL_LOG"; then
    pass "Socket owned by another group fails the step"
else
    fail "Socket owned by another group fails the step"
fi
OPERATOR_GROUP="$REAL_GROUP"

# 19 — The command gets no answer: the step fails with the journal.
reset_service_mock
set_command 3
if ! enable_operator_service > /dev/null &&
   grep -q "The operator command got no answer" "$INSTALL_LOG" &&
   grep -q "mock journal line" "$INSTALL_LOG"; then
    pass "No answer through the command fails the step"
else
    fail "No answer through the command fails the step"
fi

# 20 — systemctl failing to start fails the step.
reset_service_mock
START_FAILS="true"
if ! enable_operator_service > /dev/null 2>&1; then
    pass "Failed start stops the installation"
else
    fail "Failed start stops the installation"
fi

# 21 — Rollback: stop, then restore the state from before the install.
for original in "false:false" "true:true" "true:false"; do
    reset_service_mock
    SERVICE_ENABLED="true"; SERVICE_ACTIVE="true"
    OPERATOR_SERVICE_WAS_ENABLED="${original%:*}"
    OPERATOR_SERVICE_WAS_ACTIVE="${original#*:}"
    SOCKET_MODE=""

    if stop_operator_service && restore_operator_service_state &&
       [[ "$SERVICE_ENABLED:$SERVICE_ACTIVE" == "$original" ]]; then
        pass "Rollback restores the operator API to $original"
    else
        fail "Rollback restores the operator API to $original (got $SERVICE_ENABLED:$SERVICE_ACTIVE)"
    fi
done

OPERATOR_SERVICE_WAS_ENABLED="unknown"
if ! restore_operator_service_state 2>/dev/null; then
    pass "Unknown original operator API state refused"
else
    fail "Unknown original operator API state refused"
fi

echo
echo "=== INSTALLER WIRING ==="

# 22 — The steps are wired into the transaction: recorded before, stopped
#      first and restored last on rollback, backed up, labelled, run last.
# Each body is read into a variable first: "sed | grep -q" fails under
# pipefail when grep stops reading a long body early (SIGPIPE).
body() { sed -n "/^$1() {/,/^}/p" "$INSTALLER"; }
has() {  # has FUNCTION TEXT
    local text
    text="$(body "$1")"
    grep -Fq -- "$2" <<< "$text"
}
wiring_ok="true"
has begin_master_transaction 'OPERATOR_SERVICE_WAS_ENABLED="true"' || wiring_ok="false:record"
has rollback_master_transaction 'stop_operator_service || result=1' || wiring_ok="false:stop"
has rollback_master_transaction 'restore_operator_service_state || result=1' || wiring_ok="false:restore"
has install_systemd_unit 'install_operator_units || return 1' || wiring_ok="false:install"
for function in backup_external_runtime restore_external_runtime apply_selinux_labels; do
    has "$function" '"$MASTER_OPERATOR_SERVICE_UNIT"' &&
        has "$function" '"$MASTER_OPERATOR_COMMAND"' || wiring_ok="false:$function"
done
main_body="$(body main)"
main_steps="$(grep -o 'run_step "[^"]*"' <<< "$main_body" | tail -3 | tr '\n' '|')"
[[ "$main_steps" == 'run_step "Enabling alerting timer"|run_step "Enabling operator API"|run_step "Opening the firewall for Agents"|' ]] ||
    wiring_ok="false:order($main_steps)"

if [[ "$wiring_ok" == "true" ]]; then
    pass "Operator API wired into record, backup, labels, install, rollback and the step order"
else
    fail "Operator API wiring: $wiring_ok"
fi

echo
echo "=== RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"

(( failed == 0 ))
