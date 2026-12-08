#!/usr/bin/env bash

# InfraGuard — monitored service names across distributions (finding 6).
# systemctl is simulated per test; the real services module, formatter,
# configuration file and installer function are used.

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

source "$ROOT/core/results.sh"
source "$ROOT/modules/services.sh"
source "$ROOT/formatters/terminal.sh"

# Units that "exist" on the simulated server, with their state.
declare -A UNITS=()

systemctl() {
    case "$1" in
        cat)
            [[ -n "${UNITS[$2]+set}" ]]
            ;;
        is-active)
            echo "${UNITS[$2]:-inactive}"
            ;;
        --failed)
            # One line per failed unit anywhere on the server.
            [[ -n "${FAILED_UNITS:-}" ]] && printf '%s\n' "$FAILED_UNITS"
            return "${FAILED_QUERY_EXIT:-0}"
            ;;
        *)
            return 1
            ;;
    esac
}

run_services() {
    RUN_TIMESTAMP="2026-11-17T10:00:00Z"
    check_services
    check_failed_services
}

echo "=== SERVICE NAMES ==="

# 1 — The default list (from the real config file).
unset SERVICES TIME_SYNC_MODE
source "$ROOT/config/infraguard.conf"

if [[ "$SERVICES" == "sshd|ssh cron|crond chronyd|chrony" ]]; then
    pass "Default list is SSH, cron and time sync"
else
    fail "Default list is SSH, cron and time sync ($SERVICES)"
fi

# With TIME_SYNC_MODE=existing the host's own time service is unknown
# (Debian lab Agent: systemd-timesyncd, no chrony), so it is left out
# instead of reporting chronyd NOT_INSTALLED, which would keep the
# services status at WARNING for good.
unset SERVICES
TIME_SYNC_MODE=existing source "$ROOT/config/infraguard.conf"

[[ "$SERVICES" == "sshd|ssh cron|crond" ]] &&
    pass "TIME_SYNC_MODE=existing: default list leaves the time service out" ||
    fail "TIME_SYNC_MODE=existing: default list leaves the time service out ($SERVICES)"

SERVICES="nginx"
TIME_SYNC_MODE=existing source "$ROOT/config/infraguard.conf"

[[ "$SERVICES" == "nginx" ]] &&
    pass "TIME_SYNC_MODE=existing: a per-server list still wins" ||
    fail "TIME_SYNC_MODE=existing: a per-server list still wins ($SERVICES)"

unset SERVICES TIME_SYNC_MODE
source "$ROOT/config/infraguard.conf"

# 2 — Debian/Ubuntu names: ssh, cron, chrony.
UNITS=([ssh]=active [cron]=active [chrony]=active)
run_services

if [[ "${RESULT_METRICS[service_sshd]}" == "RUNNING" &&
      "${RESULT_METRICS[service_cron]}" == "RUNNING" &&
      "${RESULT_METRICS[service_chronyd]}" == "RUNNING" ]]; then
    pass "Debian/Ubuntu names found and reported under the first name"
else
    fail "Debian/Ubuntu names found and reported under the first name"
    declare -p RESULT_METRICS
fi

# 3 — RHEL/AlmaLinux names: sshd, crond, chronyd. Same metric names.
UNITS=([sshd]=active [crond]=inactive [chronyd]=active)
run_services

if [[ "${RESULT_METRICS[service_sshd]}" == "RUNNING" &&
      "${RESULT_METRICS[service_cron]}" == "STOPPED" &&
      "${RESULT_METRICS[service_chronyd]}" == "RUNNING" ]]; then
    pass "RHEL names found; a stopped crond is reported as service_cron STOPPED"
else
    fail "RHEL names found; a stopped crond is reported as service_cron STOPPED"
    declare -p RESULT_METRICS
fi

# 4 — No alternative installed.
UNITS=([sshd]=active)
run_services

if [[ "${RESULT_METRICS[service_cron]}" == "NOT_INSTALLED" ]]; then
    pass "Service with no installed alternative is NOT_INSTALLED"
else
    fail "Service with no installed alternative is NOT_INSTALLED"
fi

# 5 — A per-server list from agent.conf (already in the environment)
#     wins over the packaged default.
SERVICES="nginx mysqld|mariadb"
source "$ROOT/config/infraguard.conf"
UNITS=([nginx]=failed [mariadb]=active)
run_services

if [[ "$SERVICES" == "nginx mysqld|mariadb" &&
      "${RESULT_METRICS[service_nginx]}" == "FAILED" &&
      "${RESULT_METRICS[service_mysqld]}" == "RUNNING" &&
      -z "${RESULT_METRICS[service_sshd]+set}" ]]; then
    pass "Per-server SERVICES overrides the default"
else
    fail "Per-server SERVICES overrides the default"
    declare -p RESULT_METRICS
fi

# 6 — Glob characters are not expanded against files on disk.
touch "$WORK/should-not-appear"
SERVICES='* cron'
UNITS=([cron]=active)
( cd "$WORK" && run_services && declare -p RESULT_METRICS ) > "$WORK/glob.txt"

if ! grep -q 'should-not-appear' "$WORK/glob.txt" &&
   grep -qF '["service_*"]="INVALID_NAME"' "$WORK/glob.txt"; then
    pass "Glob characters are not expanded and are reported as INVALID_NAME"
else
    fail "Glob characters are not expanded and are reported as INVALID_NAME"
    cat "$WORK/glob.txt"
fi

# 7 — The CLI shows each service under its first name, in order.
SERVICES="sshd|ssh cron|crond"
UNITS=([ssh]=active [crond]=failed)
run_services
format_result > "$WORK/cli.txt"

if grep -qE '^sshd +: RUNNING$' "$WORK/cli.txt" &&
   grep -qE '^cron +: FAILED$' "$WORK/cli.txt" &&
   [[ "$(grep -nE '^sshd' "$WORK/cli.txt" | cut -d: -f1)" -lt \
      "$(grep -nE '^cron' "$WORK/cli.txt" | cut -d: -f1)" ]]; then
    pass "CLI lists services under their first name, in configured order"
else
    fail "CLI lists services under their first name, in configured order"
    cat "$WORK/cli.txt"
fi

# 8 — Services status (alerting design D3, Agent 0.3.13).
SERVICES="sshd|ssh cron|crond app"

for case in "active active active /OK" \
            "active inactive active /CRITICAL" \
            "active failed active /CRITICAL" \
            "active active - /WARNING" \
            "active activating active /WARNING" \
            "active deactivating active /WARNING" \
            "active weird active /WARNING" \
            "active inactive - /CRITICAL" \
            "active active active x.service /CRITICAL"; do
    read -r ssh cron app failed_unit <<< "${case%/*}"
    expected="${case##*/}"
    UNITS=([ssh]="$ssh" [cron]="$cron")
    [[ "$app" == "-" ]] || UNITS[app]="$app"
    FAILED_UNITS="${failed_unit:-}"

    run_services

    if [[ "${RESULT_METADATA[status]}" == "$expected" ]]; then
        pass "Status $expected: ssh=$ssh cron=$cron app=$app failed_unit=${failed_unit:-none}"
    else
        fail "Status $expected: ssh=$ssh cron=$cron app=$app failed_unit=${failed_unit:-none} (got ${RESULT_METADATA[status]})"
    fi
done
FAILED_UNITS=""

UNITS=([ssh]=active [cron]=active [app]=active)
FAILED_UNITS="partial.service"
FAILED_QUERY_EXIT=1
run_services
[[ "${RESULT_METADATA[status]}:${RESULT_METRICS[failed_services]}:${RESULT_METRICS[failed_unit_names]:-}" == "WARNING:unavailable:" ]] &&
    pass "Failed systemctl query discards partial output and reports unavailable" ||
    fail "Failed systemctl query discards partial output and reports unavailable"
unset FAILED_QUERY_EXIT FAILED_UNITS

SERVICES='* cron'
UNITS=([cron]=active)
( cd "$WORK" && run_services && echo "${RESULT_METADATA[status]}" ) > "$WORK/invalid.txt"

[[ "$(cat "$WORK/invalid.txt")" == "WARNING" ]] &&
    pass "Status WARNING for an INVALID_NAME entry" ||
    fail "Status WARNING for an INVALID_NAME entry ($(cat "$WORK/invalid.txt"))"

SERVICES=""
UNITS=()
run_services

[[ "${RESULT_METADATA[status]}" == "OK" ]] &&
    pass "Status OK with an empty service list and no failed unit" ||
    fail "Status OK with an empty service list and no failed unit"

# 9 — Installer: INFRAGUARD_SERVICES is validated and written to agent.conf.
eval "$(sed -n '/^configure_runtime() {/,/^}/p' "$ROOT/installer/install.sh")"
log_info() { :; }
log_error() { printf '%s\n' "$1" >> "$WORK/install.err"; }
chown() { :; }
normalize_master_endpoint() { printf '%s\n' "$1"; }

AGENT_CONFIG_DIR="$WORK/etc"
AGENT_USER="infraguard"
AGENT_GROUP="infraguard"
MASTER_ENDPOINT=""
RUNTIME_INTERVAL=""
DIAGNOSTIC_INTERVAL=""
mkdir -p "$AGENT_CONFIG_DIR"
printf 'AGENT_ID=x\nSERVICES="old"\n' > "$AGENT_CONFIG_DIR/agent.conf"

AGENT_SERVICES="sshd|ssh cron|crond nginx"

if configure_runtime &&
   [[ "$(grep -c '^SERVICES=' "$AGENT_CONFIG_DIR/agent.conf")" == "1" ]] &&
   grep -qx 'SERVICES="sshd|ssh cron|crond nginx"' "$AGENT_CONFIG_DIR/agent.conf" &&
   grep -qx 'AGENT_ID=x' "$AGENT_CONFIG_DIR/agent.conf"; then
    pass "Installer replaces the SERVICES line and keeps the rest"
else
    fail "Installer replaces the SERVICES line and keeps the rest"
    cat "$AGENT_CONFIG_DIR/agent.conf"
fi

for bad in 'nginx;rm -rf /' 'a  b' 'cron||crond' '|cron' 'cron|' 'nginx $(id)' 'a"b'; do
    printf 'AGENT_ID=x\n' > "$AGENT_CONFIG_DIR/agent.conf"
    AGENT_SERVICES="$bad"

    if ! configure_runtime && ! grep -q '^SERVICES=' "$AGENT_CONFIG_DIR/agent.conf"; then
        pass "Installer rejects INFRAGUARD_SERVICES=$bad"
    else
        fail "Installer rejects INFRAGUARD_SERVICES=$bad"
    fi
done

echo
echo "=== RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"

if (( failed != 0 )); then
    exit 1
fi

echo "SERVICE NAMES: PASS"
