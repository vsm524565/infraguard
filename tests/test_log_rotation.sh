#!/usr/bin/env bash

# InfraGuard — size-based log rotation (1 MB, keep 5).
# Checks the same rule in its four places: the event log writer in
# master/events.sh and master/receiver.py, and install.log in both
# installers. Uses small limits and isolated files only.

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

load_function() {
    local file="$1"
    local name="$2"
    local definition

    definition="$(sed -n "/^${name}() {/,/^}/p" "$ROOT/$file")"

    if [[ -z "$definition" ]]; then
        echo "FAIL: ${name}() not found in $file" >&2
        exit 1
    fi

    eval "$definition"
}

# Write N bytes of filler to a file.
fill() {
    head -c "$2" /dev/zero | tr '\0' 'x' > "$1"
}

# Check that rotating `log` produces log.1..log.5 with the newest content
# in .1 and the oldest beyond .5 dropped. $2 is the command to rotate.
check_rotation() {
    local description="$1"
    local log="$2"
    shift 2

    local round

    rm -f -- "$log" "$log".*

    # Six rounds: each writes a distinct full file, then rotates.
    for round in 1 2 3 4 5 6; do
        fill "$log" 10
        printf '%s' "$round" >> "$log"
        "$@" || { fail "$description (rotate failed)"; return; }
    done

    if [[ ! -e "$log" ]] &&
       [[ "$(tail -c 1 "$log.1")" == "6" ]] &&
       [[ "$(tail -c 1 "$log.5")" == "2" ]] &&
       [[ ! -e "$log.6" ]] &&
       [[ "$(ls "$log".* | wc -l)" == "5" ]]; then
        pass "$description"
    else
        fail "$description"
        ls -l "$(dirname "$log")" >&2
    fi
}

echo "=== LOG ROTATION ==="

# 1 — events.sh: rotates at the limit, keeps 5.
load_function master/events.sh rotate_event_log
EVENT_LOG_KEEP=5
EVENT_LOG_MAX_BYTES=10

mkdir -p "$WORK/events"
check_rotation "events.sh keeps 5 rotated files, newest in .1" \
    "$WORK/events/agent-status.jsonl" \
    rotate_event_log "$WORK/events/agent-status.jsonl"

# 2 — events.sh: a file under the limit is left alone.
EVENT_LOG_MAX_BYTES=1048576
fill "$WORK/events/small.jsonl" 100
rotate_event_log "$WORK/events/small.jsonl"

if [[ -f "$WORK/events/small.jsonl" && ! -e "$WORK/events/small.jsonl.1" ]]; then
    pass "events.sh leaves a file under the limit alone"
else
    fail "events.sh leaves a file under the limit alone"
fi

# 3 — receiver.py: same rule as events.sh.
mkdir -p "$WORK/py"
python_rotate() {
    PYTHONPATH="$ROOT/master" python3 - "$1" <<'PY'
import sys
from pathlib import Path
from unittest.mock import patch

import receiver

with patch.object(receiver, "EVENT_LOG_MAX_BYTES", 10):
    receiver.rotate_event_log(Path(sys.argv[1]))
PY
}

check_rotation "receiver.py keeps 5 rotated files, newest in .1" \
    "$WORK/py/agent-status.jsonl" \
    python_rotate "$WORK/py/agent-status.jsonl"

# 4 — both installers rotate install.log the same way.
for installer in installer/install.sh master-installer/install.sh; do
    load_function "$installer" rotate_install_log
    INSTALL_LOG_KEEP=5
    INSTALL_LOG_MAX_BYTES=10
    INSTALL_LOG="$WORK/$(dirname "$installer")-install.log"

    check_rotation "$installer keeps 5 rotated install logs" \
        "$INSTALL_LOG" \
        rotate_install_log
done

# 5 — the production limits are 1 MB and 5 files everywhere.
if grep -q '^EVENT_LOG_MAX_BYTES=1048576$' "$ROOT/master/events.sh" &&
   grep -q '^EVENT_LOG_KEEP=5$' "$ROOT/master/events.sh" &&
   grep -q '^EVENT_LOG_MAX_BYTES = 1048576$' "$ROOT/master/receiver.py" &&
   grep -q '^EVENT_LOG_KEEP = 5$' "$ROOT/master/receiver.py" &&
   grep -q '^INSTALL_LOG_MAX_BYTES=1048576$' "$ROOT/installer/install.sh" &&
   grep -q '^INSTALL_LOG_MAX_BYTES=1048576$' "$ROOT/master-installer/install.sh"; then
    pass "Production limits are 1 MB x 5 in every writer"
else
    fail "Production limits are 1 MB x 5 in every writer"
fi

echo
echo "=== RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"

if (( failed != 0 )); then
    exit 1
fi

echo "LOG ROTATION: PASS"
