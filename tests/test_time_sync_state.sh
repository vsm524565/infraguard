#!/usr/bin/env bash
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEST_ROOT="$(mktemp -d)"
trap 'rm -rf -- "$TEST_ROOT"' EXIT

# Load the time-sync functions without executing its entry point.
source "$PROJECT_ROOT/installer/time_sync.sh"

# Replace host operations with isolated test functions.
CHRONY_CALLS=0

record_chrony_call() {
    CHRONY_CALLS=$((CHRONY_CALLS + 1))
}

install_chrony() { record_chrony_call; }
configure_chrony() { record_chrony_call; }
activate_chrony() { record_chrony_call; }
synchronize_time() { record_chrony_call; }

install() {
    # Prevent privileged operations and writes outside the test directory.
    if [[ "${*: -1}" != "$TEST_ROOT/"* ]]; then
        echo "FAIL: Unexpected install destination." >&2
        return 1
    fi

    command mkdir -p -m 0700 -- "${@: -1}"
}

log_time_sync() { :; }

echo "=== TEST 1: REJECT SYMLINKED STATE DIRECTORY ==="

TARGET="$TEST_ROOT/directory-target"
mkdir "$TARGET"

TIME_SYNC_STATE_DIR="$TEST_ROOT/state-link"
TIME_SYNC_MARKER="$TIME_SYNC_STATE_DIR/time-sync-bootstrap-v1"

ln -s "$TARGET" "$TIME_SYNC_STATE_DIR"

if initialize_time_sync; then
    echo "FAIL: Symlinked state directory accepted."
    exit 1
fi
[[ "$CHRONY_CALLS" -eq 0 ]] || {
    echo "FAIL: Chrony invoked for unsafe state directory."
    exit 1
}

[[ -z "$(ls -A "$TARGET")" ]]
echo "PASS: Symlinked state directory rejected."

echo "=== TEST 2: REJECT SYMLINKED MARKER ==="

TIME_SYNC_STATE_DIR="$TEST_ROOT/state"
mkdir "$TIME_SYNC_STATE_DIR"

TARGET_FILE="$TEST_ROOT/marker-target"
printf 'original\n' > "$TARGET_FILE"

TIME_SYNC_MARKER="$TIME_SYNC_STATE_DIR/time-sync-bootstrap-v1"
ln -s "$TARGET_FILE" "$TIME_SYNC_MARKER"

if initialize_time_sync; then
    echo "FAIL: Symlinked marker accepted."
    exit 1
fi
[[ "$CHRONY_CALLS" -eq 0 ]] || {
    echo "FAIL: Chrony invoked for unsafe marker."
    exit 1
}
[[ "$(cat "$TARGET_FILE")" == "original" ]]
echo "PASS: Symlinked marker rejected without modifying its target."
echo "=== TEST 3: SUCCESSFUL BOOTSTRAP ==="

# Use a fresh state directory without symlinks.
TIME_SYNC_STATE_DIR="$TEST_ROOT/success-state"
TIME_SYNC_MARKER="$TIME_SYNC_STATE_DIR/time-sync-bootstrap-v1"

CHRONY_CALLS=0

initialize_time_sync

# All four mocked Chrony operations must execute.
[[ "$CHRONY_CALLS" -eq 4 ]] || {
    echo "FAIL: Expected 4 Chrony calls, got $CHRONY_CALLS."
    exit 1
}

# Verify that the bootstrap marker was created.
[[ -f "$TIME_SYNC_MARKER" ]] || {
    echo "FAIL: Bootstrap marker was not created."
    exit 1
}

grep -Fxq \
    "InfraGuard time-sync bootstrap completed." \
    "$TIME_SYNC_MARKER"

# Verify the expected permissions.
[[ "$(stat -c '%a' "$TIME_SYNC_STATE_DIR")" == "700" ]]
[[ "$(stat -c '%a' "$TIME_SYNC_MARKER")" == "640" ]]

echo "PASS: Bootstrap completed with correct marker and permissions."
echo "=== RESULTS ==="
echo "3 tests passed."