#!/usr/bin/env bash

# InfraGuard — CPU usage check (modules/cpu.sh).
# Feeds the real check two controlled /proc/stat snapshots; the "sleep"
# between them swaps in the second one. Also runs once against the real
# /proc/stat.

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

export INFRAGUARD_PROC_STAT="$WORK/stat"
source "$ROOT/modules/cpu.sh"

CPU_WARNING=70
CPU_CRITICAL=90
RUN_TIMESTAMP="2026-11-16T15:00:00Z"

# Line format: cpu user nice system idle iowait irq softirq steal guest guest_nice
BEFORE=""
AFTER=""

sleep() {
    printf '%s\n' "$AFTER" > "$INFRAGUARD_PROC_STAT"
}

run_case() {
    local description="$1"
    local expected_usage="$2"
    local expected_status="$3"

    BEFORE="$4"
    AFTER="$5"
    printf '%s\n' "$BEFORE" > "$INFRAGUARD_PROC_STAT"

    if check_cpu &&
       [[ "$CPU_USAGE" == "$expected_usage" ]] &&
       [[ "$CPU_STATUS" == "$expected_status" ]] &&
       [[ "${RESULT_METRICS[usage_percent]}" == "$expected_usage" ]] &&
       [[ "${RESULT_METADATA[status]}" == "$expected_status" ]]; then
        pass "$description"
    else
        fail "$description (got usage=${CPU_USAGE:-} status=${CPU_STATUS:-})"
    fi
}

echo "=== CPU CHECK ==="

# 1 — The case that broke: a completely idle CPU is 0%, not 100%.
run_case "Fully idle CPU reports 0.0 and OK" "0.0" "OK" \
    "cpu  100 0 100 1000 0 0 0 0 0 0" \
    "cpu  100 0 100 1400 0 0 0 0 0 0"

# 2 — Half busy.
run_case "Half busy CPU reports 50.0" "50.0" "OK" \
    "cpu  100 0 100 1000 0 0 0 0 0 0" \
    "cpu  150 0 150 1100 0 0 0 0 0 0"

# 3 — Thresholds: 75% is WARNING, 95% is CRITICAL.
run_case "75% is WARNING" "75.0" "WARNING" \
    "cpu  0 0 0 0 0 0 0 0 0 0" \
    "cpu  75 0 0 25 0 0 0 0 0 0"

run_case "95% is CRITICAL" "95.0" "CRITICAL" \
    "cpu  0 0 0 0 0 0 0 0 0 0" \
    "cpu  95 0 0 5 0 0 0 0 0 0"

# 4 — Waiting on disk (iowait) is idle time, not CPU work.
run_case "iowait counts as idle" "10.0" "OK" \
    "cpu  0 0 0 0 0 0 0 0 0 0" \
    "cpu  10 0 0 40 50 0 0 0 0 0"

# 5 — Time stolen by the hypervisor is not available, so it counts as used.
run_case "steal counts as used" "30.0" "OK" \
    "cpu  0 0 0 0 0 0 0 0 0 0" \
    "cpu  10 0 0 70 0 0 0 20 0 0"

# 6 — guest time is already inside user; it must not be counted twice.
run_case "guest time is not double-counted" "20.0" "OK" \
    "cpu  0 0 0 0 0 0 0 0 0 0" \
    "cpu  20 0 0 80 0 0 0 0 20 0"

# 7 — Rounding to one decimal.
run_case "Usage rounds to one decimal" "33.3" "OK" \
    "cpu  0 0 0 0 0 0 0 0 0 0" \
    "cpu  1 0 0 2 0 0 0 0 0 0"

# 8 — No ticks between samples: 0, not a division error.
run_case "Zero interval reports 0.0" "0.0" "OK" \
    "cpu  5 0 0 5 0 0 0 0 0 0" \
    "cpu  5 0 0 5 0 0 0 0 0 0"

# 9 — Short /proc/stat lines from old kernels still work.
run_case "Missing trailing fields count as zero" "50.0" "OK" \
    "cpu  0 0 0 0" \
    "cpu  10 0 0 10"

# 10 — An unexpected file is an error, not a made-up number.
printf 'garbage line\n' > "$INFRAGUARD_PROC_STAT"

if ! check_cpu 2>/dev/null; then
    pass "Unexpected stat file is rejected"
else
    fail "Unexpected stat file is rejected"
fi

# 11 — The real kernel counters give a value between 0 and 100.
unset -f sleep
CPU_STAT_FILE="/proc/stat"
CPU_SAMPLE_SECONDS=0.2

if check_cpu &&
   [[ "$CPU_USAGE" =~ ^[0-9]{1,3}\.[0-9]$ ]] &&
   (( CPU_INT >= 0 && CPU_INT <= 100 )); then
    pass "Real /proc/stat reading is in range ($CPU_USAGE%)"
else
    fail "Real /proc/stat reading is in range (${CPU_USAGE:-none})"
fi

echo
echo "=== RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"

if (( failed != 0 )); then
    exit 1
fi

echo "CPU CHECK: PASS"
