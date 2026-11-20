#!/usr/bin/env bash

# InfraGuard — Agent message serialization must match the Master.
#
# The Master verifies each diagnostic signature by rebuilding the metrics
# JSON itself (master/receiver.py: sorted names, json.dumps(str(...)) on
# each name and value). If the Agent's bytes differ by one character, the
# signature check fails and the message is rejected. These tests build
# real messages with awkward values and compare against that rule.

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
source "$ROOT/protocol/messages.sh"

# Count python3 starts through a wrapper placed first on PATH.
mkdir "$WORK/bin"
REAL_PYTHON="$(command -v python3)"
printf '#!/bin/sh\necho x >> "%s"\nexec "%s" "$@"\n' "$WORK/python.count" "$REAL_PYTHON" \
    > "$WORK/bin/python3"
chmod +x "$WORK/bin/python3"

python_starts() {
    if [[ -f "$WORK/python.count" ]]; then
        wc -l < "$WORK/python.count"
    else
        echo 0
    fi
}

# Expected canonical metrics string, built exactly as receiver.py does.
master_metrics_json() {
    "$REAL_PYTHON" -c '
import json, sys
pairs = sys.stdin.buffer.read().split(b"\0")[:-1]
metrics = dict(zip(pairs[0::2], pairs[1::2]))
metrics = {k.decode(): v.decode() for k, v in metrics.items()}
print(",".join(
    f"{json.dumps(str(name), ensure_ascii=True)}:"
    f"{json.dumps(str(metrics[name]), ensure_ascii=True)}"
    for name in sorted(metrics)
), end="")
'
}

metrics_as_nul_pairs() {
    local name
    for name in "${!RESULT_METRICS[@]}"; do
        printf '%s\0%s\0' "$name" "${RESULT_METRICS[$name]}"
    done
}

check_result() {
    local description="$1"
    local expected
    local parsed

    create_diagnostic_result_message "11111111-2222-4333-8444-555555555555" \
        "2026-11-17T10:00:00Z" "1800000000000" || { fail "$description (build failed)"; return; }

    expected="$(metrics_as_nul_pairs | master_metrics_json)"

    # The payload must parse, and its metrics must round-trip unchanged.
    parsed="$(
        printf '%s' "$MESSAGE_PAYLOAD" | "$REAL_PYTHON" -c '
import json, sys
m = json.load(sys.stdin)["result"]["metrics"]
print(",".join(f"{json.dumps(k)}:{json.dumps(m[k])}" for k in sorted(m)), end="")
'
    )"

    if [[ "$MESSAGE_METRICS_JSON" == "$expected" && "$parsed" == "$expected" ]]; then
        pass "$description"
    else
        fail "$description"
        printf '  agent : %s\n  master: %s\n  parsed: %s\n' \
            "$MESSAGE_METRICS_JSON" "$expected" "$parsed"
    fi
}

echo "=== MESSAGE SERIALIZATION ==="

# 1 — Ordinary metrics, the common case, start no python3 at all.
PATH="$WORK/bin:$PATH"
create_result "network" "2026-11-17T10:00:00Z" "OK"
set_result_metric "interfaces" "eth0,lo"
set_result_metric "ipv4_addresses" "192.168.56.20/24"
set_result_metric "default_gateway" "192.168.56.1"
set_result_metric "usage_percent" "4.2"
before="$(python_starts)"
check_result "Plain ASCII metrics match the Master's canonical form"

if [[ "$(python_starts)" == "$before" ]]; then
    pass "Plain ASCII metrics start no python3"
else
    fail "Plain ASCII metrics start no python3 ($(( $(python_starts) - before )) starts)"
fi

# 2 — Quotes, backslashes and slashes are escaped like json.dumps.
create_result "services" "2026-11-17T10:00:00Z" "WARNING"
set_result_metric 'service_my"svc' 'say "hi"'
set_result_metric 'path\name' 'C:\temp\x'
set_result_metric "url" "http://a/b?c=d&e"
check_result "Quotes, backslashes and slashes match"

# 3 — Control characters and non-ASCII text use the json.dumps fallback.
create_result "processes" "2026-11-17T10:00:00Z" "OK"
set_result_metric "tabbed" $'a\tb'
set_result_metric "multi_line" $'one\ntwo'
set_result_metric "hostname_utf8" "café-日本"
set_result_metric "emoji" "ok 😀"
check_result "Control characters and non-ASCII match"

# 4 — Byte-order sorting of names (uppercase before lowercase, _ placement).
create_result "ports" "2026-11-17T10:00:00Z" "OK"
set_result_metric "b" "2"
set_result_metric "B" "1"
set_result_metric "a_b" "3"
set_result_metric "aB" "4"
set_result_metric "service_NetworkManager" "RUNNING"
set_result_metric "service_cron" "RUNNING"
check_result "Metric names sort in the same order as the Master"

# 5 — No metrics at all.
create_result "cpu" "2026-11-17T10:00:00Z" "OK"
check_result "Empty metrics match"

# 6 — Heartbeat payload is valid JSON with the exact values.
create_heartbeat_message "11111111-2222-4333-8444-555555555555" \
    'host"name' "0.3.6" "2026-11-17T10:00:00Z"

if [[ "$MESSAGE_PAYLOAD" == '{"hostname":"host\"name","agent_version":"0.3.6"}' ]] &&
   [[ "$MESSAGE_ID" =~ ^[0-9a-f-]{36}$ ]]; then
    pass "Heartbeat payload and message ID are correct"
else
    fail "Heartbeat payload and message ID are correct ($MESSAGE_PAYLOAD / $MESSAGE_ID)"
fi

# 7 — The stdin form used by the CLI formatter still works, newlines included.
if [[ "$(printf 'a"b\n' | json_escape)" == '"a\"b\n"' ]]; then
    pass "json_escape (stdin form) keeps working"
else
    fail "json_escape (stdin form) keeps working"
fi

echo
echo "=== RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"

if (( failed != 0 )); then
    exit 1
fi

echo "MESSAGE SERIALIZATION: PASS"
