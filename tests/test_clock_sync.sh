#!/usr/bin/env bash

# InfraGuard — the Agent and Master start without a time server, and a
# clock that is not synchronised is reported instead (finding 9).
# chronyc is simulated per test; the real clock module, runtime start-up
# check, systemd units and installer time-server option are used.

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
source "$ROOT/modules/clock.sh"

# What the simulated "chronyc -c tracking" prints, and its exit status.
CHRONY_OUTPUT=""
CHRONY_STATUS=0

chronyc() {
    [[ "$*" == "-c tracking" ]] || return 1
    printf '%s\n' "$CHRONY_OUTPUT"
    return "$CHRONY_STATUS"
}

tracking() {
    # offset, source, leap status
    CHRONY_OUTPUT="B97DBE7A,$2,3,1794924749.637373048,$1,0.000016266,0.001740351,-7.511,0.001,0.113,0.143665180,0.007219435,1039.1,$3"
    CHRONY_STATUS=0
}

RUN_TIMESTAMP="2026-11-17T10:00:00Z"

echo "=== CLOCK SYNC ==="

# 1 — Synchronised: OK with offset and source.
tracking "0.000657450" "185.125.190.122" "Normal"
check_clock

if [[ "${RESULT_METADATA[component]}" == "clock" &&
      "${RESULT_METADATA[status]}" == "OK" &&
      "${RESULT_METRICS[synchronized]}" == "yes" &&
      "${RESULT_METRICS[offset_seconds]}" == "0.000657450" &&
      "${RESULT_METRICS[time_source]}" == "185.125.190.122" ]]; then
    pass "Synchronised clock is OK with offset and time source"
else
    fail "Synchronised clock is OK with offset and time source"
    declare -p RESULT_METADATA RESULT_METRICS
fi

# 2 — No usable time source: WARNING, no offset reported.
tracking "0.000000000" "0.0.0.0" "Not synchronised"
check_clock

if [[ "${RESULT_METADATA[status]}" == "WARNING" &&
      "${RESULT_METRICS[synchronized]}" == "no" &&
      -z "${RESULT_METRICS[offset_seconds]+set}" ]]; then
    pass "Unsynchronised clock is WARNING without an offset"
else
    fail "Unsynchronised clock is WARNING without an offset"
    declare -p RESULT_METADATA RESULT_METRICS
fi

# 3 — chrony not running: WARNING, state unknown.
CHRONY_OUTPUT="506 Cannot talk to daemon"
CHRONY_STATUS=1
check_clock

if [[ "${RESULT_METADATA[status]}" == "WARNING" &&
      "${RESULT_METRICS[synchronized]}" == "unknown" ]]; then
    pass "Unreachable chrony is WARNING with state unknown"
else
    fail "Unreachable chrony is WARNING with state unknown"
    declare -p RESULT_METADATA RESULT_METRICS
fi

# 4 — Unexpected output: unknown, never a false OK.
CHRONY_OUTPUT="something,else"
CHRONY_STATUS=0
check_clock

if [[ "${RESULT_METADATA[status]}" == "WARNING" &&
      "${RESULT_METRICS[synchronized]}" == "unknown" ]]; then
    pass "Unexpected chrony output is reported as unknown"
else
    fail "Unexpected chrony output is reported as unknown"
fi

# 5 — Large offset in either direction is CRITICAL; just under is OK.
tracking "-75.500000000" "10.0.0.5" "Normal"
check_clock
behind="${RESULT_METADATA[status]}"

tracking "61.000000000" "10.0.0.5" "Normal"
check_clock
ahead="${RESULT_METADATA[status]}"

tracking "59.999999999" "10.0.0.5" "Normal"
check_clock
under="${RESULT_METADATA[status]}"

if [[ "$behind" == "CRITICAL" && "$ahead" == "CRITICAL" && "$under" == "OK" ]]; then
    pass "Offset of 60 s or more is CRITICAL in either direction"
else
    fail "Offset of 60 s or more is CRITICAL in either direction ($behind/$ahead/$under)"
fi

# 6 — Agent start-up: warns and carries on when not synchronised,
#     says nothing when synchronised.
eval "$(sed -n '/^log_level_rank() {/,/^}/p; /^log_runtime() {/,/^}/p; /^report_clock_at_start() {/,/^}/p' \
    "$ROOT/agent/runtime.sh")"
AGENT_LOG_LEVEL="INFO"

tracking "0.0" "0.0.0.0" "Not synchronised"
report_clock_at_start > "$WORK/start-unsynced.log"
unsynced_rc=$?

tracking "0.0001" "10.0.0.5" "Normal"
report_clock_at_start > "$WORK/start-synced.log"
synced_rc=$?

if (( unsynced_rc == 0 && synced_rc == 0 )) &&
   grep -q '\[WARN\] System clock is not synchronised (chrony: no); starting anyway' "$WORK/start-unsynced.log" &&
   [[ ! -s "$WORK/start-synced.log" ]]; then
    pass "Agent start-up warns once and continues when the clock is not synchronised"
else
    fail "Agent start-up warns once and continues when the clock is not synchronised"
    cat "$WORK/start-unsynced.log" "$WORK/start-synced.log"
fi

if ! grep -q 'ensure_time_synchronized\|installer/time_sync.sh' "$ROOT/agent/runtime.sh"; then
    pass "Agent runtime no longer tries to step the clock itself"
else
    fail "Agent runtime no longer tries to step the clock itself"
fi

# 7 — Units: time sync is wanted and ordered first, never required.
for unit in infraguard-agent infraguard-master; do
    file="$ROOT/packaging/systemd/$unit.service"

    if ! grep -q '^Requires=.*infraguard-time-sync' "$file" &&
       grep -qE '^Wants=.*infraguard-time-sync\.service' "$file" &&
       grep -qE '^After=.*infraguard-time-sync\.service' "$file"; then
        pass "$unit starts after time sync without requiring it"
    else
        fail "$unit starts after time sync without requiring it"
    fi
done

if grep -qx 'TimeoutStartSec=150' "$ROOT/packaging/systemd/infraguard-time-sync.service"; then
    pass "Time-sync wait has an upper bound"
else
    fail "Time-sync wait has an upper bound"
fi

if grep -qx 'modules/clock.sh' "$ROOT/packaging/manifests/agent.files"; then
    pass "Clock module is in the Agent package"
else
    fail "Clock module is in the Agent package"
fi

# 8 — Installer option INFRAGUARD_TIME_SERVERS.
unset -f chronyc
source "$ROOT/installer/time_sync.sh"
set +o errexit +o nounset
log_time_sync() { :; }

CHRONY_CONFIG="$WORK/chrony.conf"
original=$'pool 2.debian.pool.ntp.org iburst\ndriftfile /var/lib/chrony/chrony.drift\nmakestep 1 3'
printf '%s\n' "$original" > "$CHRONY_CONFIG"
chmod 0644 "$CHRONY_CONFIG"

TIME_SYNC_SERVERS=""
configure_time_servers

if [[ "$(cat "$CHRONY_CONFIG")" == "$original" ]]; then
    pass "No time servers given: chrony config untouched"
else
    fail "No time servers given: chrony config untouched"
fi

TIME_SYNC_SERVERS="ntp1.lab.internal 192.168.56.1"
configure_time_servers
TIME_SYNC_SERVERS="10.0.0.5 fd00::5"
configure_time_servers

expected="$original
# BEGIN InfraGuard time servers
server 10.0.0.5 iburst
server fd00::5 iburst
# END InfraGuard time servers"

if [[ "$(cat "$CHRONY_CONFIG")" == "$expected" &&
      "$(stat -c %a "$CHRONY_CONFIG")" == "644" ]]; then
    pass "Time servers added in one block; a reinstall replaces it; existing sources kept"
else
    fail "Time servers added in one block; a reinstall replaces it; existing sources kept"
    cat "$CHRONY_CONFIG"
fi

TIME_SYNC_SERVERS=""
configure_time_servers

if [[ "$(cat "$CHRONY_CONFIG")" == "$expected" ]]; then
    pass "Reinstall without the option keeps the configured block"
else
    fail "Reinstall without the option keeps the configured block"
fi

touch "$WORK/should-not-appear"
for bad in '*' '-x' 'ntp;reboot' 'a  b' ' a' 'a ' 'a$(id)' 'a"b' $'a\nb'; do
    TIME_SYNC_SERVERS="$bad"

    if ! ( cd "$WORK" && configure_time_servers 2>/dev/null ) &&
       [[ "$(cat "$CHRONY_CONFIG")" == "$expected" ]]; then
        pass "Rejected INFRAGUARD_TIME_SERVERS=$(printf '%q' "$bad"); config unchanged"
    else
        fail "Rejected INFRAGUARD_TIME_SERVERS=$(printf '%q' "$bad"); config unchanged"
    fi
done

echo
echo "=== RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"

if (( failed != 0 )); then
    exit 1
fi

echo "CLOCK SYNC: PASS"
