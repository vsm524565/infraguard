#!/usr/bin/env bash

# InfraGuard — fleet liveness cost does not grow with process starts per
# Agent. The old Bash loop started 2-3 Python processes and a date(1)
# per Agent every 30 s; the pass must start one Python for the fleet.
# Runs the real fleet_liveness.sh on 500 simulated Agents.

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

AGENTS=500
STATE="$WORK/state"
mkdir -p "$STATE/registry" "$WORK/bin"

# Count python3 and date starts through wrappers first on PATH.
for tool in python3 date; do
    real="$(command -v "$tool")"
    printf '#!/bin/sh\necho x >> "%s"\nexec "%s" "$@"\n' "$WORK/$tool.count" "$real" > "$WORK/bin/$tool"
    chmod +x "$WORK/bin/$tool"
done

count() {
    if [[ -f "$WORK/$1.count" ]]; then wc -l < "$WORK/$1.count"; else echo 0; fi
}

NOW=1800000000
FRESH="$(date -u -d "@$((NOW - 30))" '+%Y-%m-%dT%H:%M:%SZ')"
OLD="$(date -u -d "@$((NOW - 900))" '+%Y-%m-%dT%H:%M:%SZ')"

# Half the fleet heard from recently, half gone quiet.
python3 - "$STATE/registry" "$AGENTS" "$FRESH" "$OLD" <<'PY'
import json, sys, uuid
from pathlib import Path
registry, count, fresh, old = Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3], sys.argv[4]
for index in range(count):
    agent_id = str(uuid.uuid4())
    record = {"agent_id": agent_id, "agent_status": "online",
              "last_seen": fresh if index % 2 == 0 else old}
    (registry / agent_id).write_text(json.dumps(record, indent=2) + "\n")
PY

run() {
    PATH="$WORK/bin:$PATH" INFRAGUARD_MASTER_STATE_DIR="$STATE" \
        bash "$ROOT/master/fleet_liveness.sh" "$NOW"
}

echo "=== FLEET LIVENESS SCALE ($AGENTS Agents) ==="

started="$(date +%s%N)"
run > "$WORK/out.txt" 2> "$WORK/err.txt"
rc=$?
elapsed_ms=$(( ($(date +%s%N) - started) / 1000000 ))

if (( rc == 0 )) &&
   [[ "$(grep -c ' -> offline$' "$WORK/out.txt")" == "$((AGENTS / 2))" ]] &&
   [[ "$(grep -c . "$STATE/events/agent-status.jsonl")" == "$((AGENTS / 2))" ]] &&
   [[ ! -s "$WORK/err.txt" ]]; then
    pass "All $AGENTS Agents evaluated: $((AGENTS / 2)) went offline, one event each"
else
    fail "All $AGENTS Agents evaluated: $((AGENTS / 2)) went offline, one event each"
    head -5 "$WORK/err.txt"
fi

if [[ "$(count python3)" == "1" && "$(count date)" == "0" ]]; then
    pass "One python3 start and no date(1) for the whole fleet (old loop: ~$((AGENTS * 2)) and $AGENTS)"
else
    fail "One python3 start and no date(1) for the whole fleet ($(count python3) python3, $(count date) date)"
fi

echo "INFO: first pass with $((AGENTS / 2)) changes took ${elapsed_ms} ms"

# Steady state: nothing changed, nothing printed or written.
before="$(stat -c %Y "$STATE/events/agent-status.jsonl")"
started="$(date +%s%N)"
run > "$WORK/out2.txt" 2>&1
elapsed_ms=$(( ($(date +%s%N) - started) / 1000000 ))

if [[ ! -s "$WORK/out2.txt" ]] &&
   [[ "$(stat -c %Y "$STATE/events/agent-status.jsonl")" == "$before" ]] &&
   (( elapsed_ms < 5000 )); then
    pass "Steady-state pass over $AGENTS Agents is silent and took ${elapsed_ms} ms"
else
    fail "Steady-state pass over $AGENTS Agents is silent (${elapsed_ms} ms)"
fi

echo
echo "=== RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"

if (( failed != 0 )); then
    exit 1
fi

echo "FLEET LIVENESS SCALE: PASS"
