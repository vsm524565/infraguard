#!/usr/bin/env bash
# InfraGuard Master software rollback tests.
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALLER="$PROJECT_ROOT/master-installer/install.sh"

TEST_ROOT="$(mktemp -d)"
trap 'rm -rf -- "$TEST_ROOT"' EXIT

MASTER_INSTALL_DIR="$TEST_ROOT/master"
BACKUP_DIR="$TEST_ROOT/master.backup"
BACKUP_STATUS="CREATED"

log_info() {
    printf '[INFO] %s\n' "$1"
}

log_error() {
    printf '[ERROR] %s\n' "$1" >&2
}

# Extract only the rollback function; never execute the installer.
eval "$(
    sed -n '/^rollback_installation() {/,/^}/p' "$INSTALLER"
)"

echo "=== TEST 1: RESTORE PREVIOUS SOFTWARE ==="

# Simulate the previous version preserved during an upgrade.
mkdir -p "$BACKUP_DIR"
printf 'version 1\n' > "$BACKUP_DIR/version.txt"

# Simulate the newly installed version.
mkdir -p "$MASTER_INSTALL_DIR"
printf 'version 2\n' > "$MASTER_INSTALL_DIR/version.txt"

rollback_installation

# Verify that the previous version was restored.
[[ -f "$MASTER_INSTALL_DIR/version.txt" ]]
[[ "$(cat "$MASTER_INSTALL_DIR/version.txt")" == "version 1" ]]

# Verify that the failed upgrade was preserved.
FAILED_INSTALL_DIR="$MASTER_INSTALL_DIR.failed.$$"

[[ -f "$FAILED_INSTALL_DIR/version.txt" ]]
[[ "$(cat "$FAILED_INSTALL_DIR/version.txt")" == "version 2" ]]

# Verify rollback state was updated.
[[ "$BACKUP_STATUS" == "RESTORED" ]]
[[ -z "$BACKUP_DIR" ]]

echo "PASS: Previous software restored and failed upgrade preserved."
echo
echo "=== TEST 2: REJECT MISSING SOFTWARE BACKUP ==="

# Reset rollback state for the next test.
BACKUP_DIR="$TEST_ROOT/missing-backup"
BACKUP_STATUS="CREATED"

# Prepare a current installation that must remain untouched.
printf 'current version\n' > "$MASTER_INSTALL_DIR/version.txt"

# A missing backup must cause rollback to fail.
if rollback_installation; then
    echo "FAIL: Rollback accepted a missing software backup."
    exit 1
fi

# Confirm that the current installation remains unchanged.
[[ -f "$MASTER_INSTALL_DIR/version.txt" ]]
[[ "$(cat "$MASTER_INSTALL_DIR/version.txt")" == "current version" ]]

# Failed rollback must not report a successful restoration.
[[ "$BACKUP_STATUS" == "CREATED" ]]
[[ "$BACKUP_DIR" == "$TEST_ROOT/missing-backup" ]]

echo "PASS: Missing backup rejected without modifying current software."
echo
echo "=== TEST 3: REJECT FAILED-INSTALL DESTINATION COLLISION ==="

# Prepare the previous version backup.
BACKUP_DIR="$TEST_ROOT/collision-backup"
BACKUP_STATUS="CREATED"

mkdir -p "$BACKUP_DIR"
printf 'previous version\n' > "$BACKUP_DIR/version.txt"

# Prepare the current installation.
printf 'current version\n' > "$MASTER_INSTALL_DIR/version.txt"

# Simulate a failed-install directory left by an earlier attempt.
FAILED_INSTALL_DIR="$MASTER_INSTALL_DIR.failed.$$"

mkdir -p "$FAILED_INSTALL_DIR"
printf 'preserved failed version\n' > "$FAILED_INSTALL_DIR/version.txt"

# Rollback must refuse to overwrite existing recovery data.
if rollback_installation; then
    echo "FAIL: Rollback accepted an existing failed-install directory."
    exit 1
fi

# Verify all three installations remain unchanged.
[[ "$(cat "$MASTER_INSTALL_DIR/version.txt")" == "current version" ]]
[[ "$(cat "$BACKUP_DIR/version.txt")" == "previous version" ]]
[[ "$(cat "$FAILED_INSTALL_DIR/version.txt")" == "preserved failed version" ]]

# Verify rollback state remains unchanged.
[[ "$BACKUP_STATUS" == "CREATED" ]]
[[ "$BACKUP_DIR" == "$TEST_ROOT/collision-backup" ]]

echo "PASS: Recovery destination collision rejected without data loss."
echo
echo "=== TEST 4: RECOVER CURRENT SOFTWARE AFTER RESTORE FAILURE ==="

# Remove the collision fixture created by Test 3.
rm -rf -- "$FAILED_INSTALL_DIR"

# Prepare the current and previous versions.
BACKUP_DIR="$TEST_ROOT/restore-failure-backup"
BACKUP_STATUS="CREATED"

mkdir -p "$BACKUP_DIR"
printf 'previous version\n' > "$BACKUP_DIR/version.txt"
printf 'current version\n' > "$MASTER_INSTALL_DIR/version.txt"

# Simulate failure only when restoring the previous backup.
mv() {
    if [[ "$#" -eq 3 ]] &&
       [[ "$1" == "--" ]] &&
       [[ "$2" == "$BACKUP_DIR" ]] &&
       [[ "$3" == "$MASTER_INSTALL_DIR" ]]; then
        echo "SIMULATED: Previous software restoration failed." >&2
        return 1
    fi

    command mv "$@"
}

# Rollback should fail but recover the current installation.
if rollback_installation; then
    echo "FAIL: Rollback reported success after restoration failure."
    exit 1
fi

# Verify the current installation was recovered.
[[ -f "$MASTER_INSTALL_DIR/version.txt" ]]
[[ "$(cat "$MASTER_INSTALL_DIR/version.txt")" == "current version" ]]

# Verify the previous backup was preserved.
[[ -f "$BACKUP_DIR/version.txt" ]]
[[ "$(cat "$BACKUP_DIR/version.txt")" == "previous version" ]]

# Verify no failed-install directory remains after recovery.
[[ ! -e "$MASTER_INSTALL_DIR.failed.$$" ]]

# Verify rollback state still indicates an available backup.
[[ "$BACKUP_STATUS" == "CREATED" ]]
[[ "$BACKUP_DIR" == "$TEST_ROOT/restore-failure-backup" ]]

unset -f mv

echo "PASS: Current software recovered and previous backup preserved."