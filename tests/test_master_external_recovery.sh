#!/usr/bin/env bash

# InfraGuard Master external runtime recovery tests.
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALLER="$PROJECT_ROOT/master-installer/install.sh"

TEST_ROOT="$(mktemp -d)"
trap 'rm -rf -- "$TEST_ROOT"' EXIT

MASTER_STATE_DIR="$TEST_ROOT/state"
MASTER_RECOVERY_ROOT="$TEST_ROOT/installer-recovery/recovery"
MASTER_TIME_SYNC_SCRIPT="$TEST_ROOT/runtime/time_sync.sh"
MASTER_TIME_SYNC_UNIT="$TEST_ROOT/systemd/time-sync.service"
MASTER_SYSTEMD_UNIT="$TEST_ROOT/systemd/master.service"
# Absent before the first install of the fleet liveness timer (0.3.2).
MASTER_LIVENESS_SERVICE_UNIT="$TEST_ROOT/systemd/fleet-liveness.service"
MASTER_LIVENESS_TIMER_UNIT="$TEST_ROOT/systemd/fleet-liveness.timer"
# Absent before the first install of alerting (Master 0.4.0).
MASTER_ALERTS_SERVICE_UNIT="$TEST_ROOT/systemd/alerts.service"
MASTER_ALERTS_TIMER_UNIT="$TEST_ROOT/systemd/alerts.timer"
MASTER_ALERTS_COMMAND="$TEST_ROOT/sbin/infraguard-alerts"
# Absent before the first install of the operator API (Master 0.4.5).
MASTER_OPERATOR_SERVICE_UNIT="$TEST_ROOT/systemd/operator.service"
MASTER_OPERATOR_COMMAND="$TEST_ROOT/bin/infraguard-operator"
# Written only for a custom state directory (acknowledge slice).
MASTER_OPERATOR_STATE_DROPIN="$TEST_ROOT/systemd/operator.service.d/state-paths.conf"
# master.conf and the receiver TLS pair are in the backup list too (agent-tls).
MASTER_CONFIG_DIR="$TEST_ROOT/etc-master"
MASTER_ALERTS_CONFIG_SOCKET_UNIT="$TEST_ROOT/systemd/alerts-config.socket"
MASTER_ALERTS_CONFIG_SERVICE_UNIT="$TEST_ROOT/systemd/alerts-config@.service"

EXTERNAL_BACKUP_DIR=""
EXTERNAL_BACKUP_READY="false"

log_info() {
    printf '[INFO] %s\n' "$1"
}

log_error() {
    printf '[ERROR] %s\n' "$1" >&2
}

systemctl() {
    # Prevent tests from interacting with the real systemd manager.
    if [[ "$*" == "daemon-reload" ]]; then
        return 0
    fi

    printf 'Unexpected systemctl call: %s\n' "$*" >&2
    return 1
}
install() {
    # Simulate privileged directory creation within the isolated test root.
    if [[ "$#" -eq 8 ]] &&
       [[ "$1" == "-d" ]] &&
       [[ "$2" == "-o" ]] &&
       [[ "$3" == "root" ]] &&
       [[ "$4" == "-g" ]] &&
       [[ "$5" == "root" ]] &&
       [[ "$6" == "-m" ]] &&
       [[ "$7" == "0700" ]]; then

        case "$8" in
            "$TEST_ROOT/installer-recovery"|"$MASTER_RECOVERY_ROOT")
                command mkdir -p -m 0700 -- "$8"
                return $?
                ;;
        esac
    fi

    command install "$@"
}
# Simulate root ownership for the two isolated recovery directories.
stat() {
    if [[ "$#" -eq 4 &&
          "$1" == "-c" &&
          "$3" == "--" ]]; then

        case "$4" in
            "$TEST_ROOT/installer-recovery"|"$TEST_ROOT/installer-recovery/recovery")
                case "$2" in
                    '%u'|'%g') printf '0\n' ;;
                    '%a') command stat -c '%a' -- "$4" ;;
                    *) return 1 ;;
                esac
                return 0
                ;;
        esac
    fi

    command stat "$@"
}
# Load only the two recovery functions, never the installer entry point.
eval "$(
    sed -n \
        '/^validate_recovery_ancestors() {/,/^}/p;
         /^validate_recovery_directory() {/,/^}/p;
         /^backup_external_runtime() {/,/^}/p;
         /^restore_external_runtime() {/,/^}/p' \
        "$INSTALLER"
)"

mkdir -p "$(dirname "$MASTER_TIME_SYNC_SCRIPT")"
mkdir -p "$(dirname "$MASTER_TIME_SYNC_UNIT")"

printf 'original time sync\n' > "$MASTER_TIME_SYNC_SCRIPT"
printf 'original time sync unit\n' > "$MASTER_TIME_SYNC_UNIT"
printf 'original master unit\n' > "$MASTER_SYSTEMD_UNIT"

echo "=== TEST 1: BACKUP EXISTING FILES ==="

backup_external_runtime

[[ "$EXTERNAL_BACKUP_READY" == "true" ]]
[[ -f "$EXTERNAL_BACKUP_DIR/files.manifest" ]]

grep -Fxq "PRESENT $MASTER_TIME_SYNC_SCRIPT" \
    "$EXTERNAL_BACKUP_DIR/files.manifest"

grep -Fxq "PRESENT $MASTER_TIME_SYNC_UNIT" \
    "$EXTERNAL_BACKUP_DIR/files.manifest"

grep -Fxq "PRESENT $MASTER_SYSTEMD_UNIT" \
    "$EXTERNAL_BACKUP_DIR/files.manifest"

# Upgrade from a Master without the timer: its units are recorded absent.
grep -Fxq "ABSENT $MASTER_LIVENESS_SERVICE_UNIT" \
    "$EXTERNAL_BACKUP_DIR/files.manifest"

grep -Fxq "ABSENT $MASTER_LIVENESS_TIMER_UNIT" \
    "$EXTERNAL_BACKUP_DIR/files.manifest"

for alerting_file in "$MASTER_ALERTS_SERVICE_UNIT" "$MASTER_ALERTS_TIMER_UNIT" "$MASTER_ALERTS_COMMAND"; do
    grep -Fxq "ABSENT $alerting_file" "$EXTERNAL_BACKUP_DIR/files.manifest"
done

# A default-state Master has no operator drop-in: recorded absent.
grep -Fxq "ABSENT $MASTER_OPERATOR_STATE_DROPIN" "$EXTERNAL_BACKUP_DIR/files.manifest"

cmp "$MASTER_TIME_SYNC_SCRIPT" \
    "$EXTERNAL_BACKUP_DIR$MASTER_TIME_SYNC_SCRIPT"

cmp "$MASTER_TIME_SYNC_UNIT" \
    "$EXTERNAL_BACKUP_DIR$MASTER_TIME_SYNC_UNIT"

cmp "$MASTER_SYSTEMD_UNIT" \
    "$EXTERNAL_BACKUP_DIR$MASTER_SYSTEMD_UNIT"

echo "PASS: Existing runtime files backed up correctly."
echo
echo "=== TEST 2: RESTORE MODIFIED FILES ==="

# Simulate files being replaced during a Master upgrade.
printf 'updated time sync\n' > "$MASTER_TIME_SYNC_SCRIPT"
printf 'updated time sync unit\n' > "$MASTER_TIME_SYNC_UNIT"
printf 'updated master unit\n' > "$MASTER_SYSTEMD_UNIT"

# The upgrade also adds the fleet liveness units.
printf 'new liveness service\n' > "$MASTER_LIVENESS_SERVICE_UNIT"
printf 'new liveness timer\n' > "$MASTER_LIVENESS_TIMER_UNIT"

# And the alerting units and command (Master 0.4.0).
mkdir -p "$(dirname "$MASTER_ALERTS_COMMAND")"
printf 'new alerts service\n' > "$MASTER_ALERTS_SERVICE_UNIT"
printf 'new alerts timer\n' > "$MASTER_ALERTS_TIMER_UNIT"
printf 'new alerts command\n' > "$MASTER_ALERTS_COMMAND"

# And this run's operator drop-in (a custom state directory).
mkdir -p "$(dirname "$MASTER_OPERATOR_STATE_DROPIN")"
printf 'new state-paths drop-in\n' > "$MASTER_OPERATOR_STATE_DROPIN"

# Confirm the files actually changed.
if cmp -s "$MASTER_TIME_SYNC_SCRIPT" \
    "$EXTERNAL_BACKUP_DIR$MASTER_TIME_SYNC_SCRIPT"; then
    echo "FAIL: Time sync script was not modified."
    exit 1
fi

if cmp -s "$MASTER_TIME_SYNC_UNIT" \
    "$EXTERNAL_BACKUP_DIR$MASTER_TIME_SYNC_UNIT"; then
    echo "FAIL: Time sync unit was not modified."
    exit 1
fi

if cmp -s "$MASTER_SYSTEMD_UNIT" \
    "$EXTERNAL_BACKUP_DIR$MASTER_SYSTEMD_UNIT"; then
    echo "FAIL: Master unit was not modified."
    exit 1
fi

# Restore the original runtime files.
restore_external_runtime

# Verify restored files match their backups.
cmp "$MASTER_TIME_SYNC_SCRIPT" \
    "$EXTERNAL_BACKUP_DIR$MASTER_TIME_SYNC_SCRIPT"

cmp "$MASTER_TIME_SYNC_UNIT" \
    "$EXTERNAL_BACKUP_DIR$MASTER_TIME_SYNC_UNIT"

cmp "$MASTER_SYSTEMD_UNIT" \
    "$EXTERNAL_BACKUP_DIR$MASTER_SYSTEMD_UNIT"

# Units added by the failed upgrade must be removed again.
[[ ! -e "$MASTER_LIVENESS_SERVICE_UNIT" ]]
[[ ! -e "$MASTER_LIVENESS_TIMER_UNIT" ]]
[[ ! -e "$MASTER_ALERTS_SERVICE_UNIT" ]]
[[ ! -e "$MASTER_ALERTS_TIMER_UNIT" ]]
[[ ! -e "$MASTER_ALERTS_COMMAND" ]]
[[ ! -e "$MASTER_OPERATOR_STATE_DROPIN" ]]

echo "PASS: All modified runtime files restored correctly (this run's drop-in removed)."
echo
echo "=== TEST 3: RESTORE ORIGINALLY ABSENT FILES ==="

# Remove the existing test files to simulate a fresh installation.
rm -f \
    "$MASTER_TIME_SYNC_SCRIPT" \
    "$MASTER_TIME_SYNC_UNIT" \
    "$MASTER_SYSTEMD_UNIT"

# Reset backup state and capture the original absence.
EXTERNAL_BACKUP_READY="false"
EXTERNAL_BACKUP_DIR=""

backup_external_runtime

manifest="$EXTERNAL_BACKUP_DIR/files.manifest"

# Verify that all three files were originally absent.
grep -Fxq "ABSENT $MASTER_TIME_SYNC_SCRIPT" "$manifest"
grep -Fxq "ABSENT $MASTER_TIME_SYNC_UNIT" "$manifest"
grep -Fxq "ABSENT $MASTER_SYSTEMD_UNIT" "$manifest"

echo "PASS: Originally absent files recorded correctly."

# Simulate the installer creating new runtime files.
printf 'new time sync\n' > "$MASTER_TIME_SYNC_SCRIPT"
printf 'new time sync unit\n' > "$MASTER_TIME_SYNC_UNIT"
printf 'new master unit\n' > "$MASTER_SYSTEMD_UNIT"

# Confirm that the simulated installation created the files.
[[ -f "$MASTER_TIME_SYNC_SCRIPT" ]]
[[ -f "$MASTER_TIME_SYNC_UNIT" ]]
[[ -f "$MASTER_SYSTEMD_UNIT" ]]

# Roll back to the original state.
restore_external_runtime

# All three files should now be absent.
[[ ! -e "$MASTER_TIME_SYNC_SCRIPT" ]]
[[ ! -e "$MASTER_TIME_SYNC_UNIT" ]]
[[ ! -e "$MASTER_SYSTEMD_UNIT" ]]

echo "PASS: Newly created runtime files removed during rollback."
echo
echo "=== TEST 4: REJECT MISSING BACKUP FILE ==="

# Prepare three existing files.
printf 'original time sync\n' > "$MASTER_TIME_SYNC_SCRIPT"
printf 'original time sync unit\n' > "$MASTER_TIME_SYNC_UNIT"
printf 'original master unit\n' > "$MASTER_SYSTEMD_UNIT"

EXTERNAL_BACKUP_READY="false"
EXTERNAL_BACKUP_DIR=""

backup_external_runtime

# Simulate an upgrade replacing the original files.
printf 'updated time sync\n' > "$MASTER_TIME_SYNC_SCRIPT"
printf 'updated time sync unit\n' > "$MASTER_TIME_SYNC_UNIT"
printf 'updated master unit\n' > "$MASTER_SYSTEMD_UNIT"

# Simulate backup corruption by removing one backup copy.
rm -f "$EXTERNAL_BACKUP_DIR$MASTER_TIME_SYNC_UNIT"

# Restoration must fail.
if restore_external_runtime; then
    echo "FAIL: Restoration accepted a missing backup file."
    exit 1
fi

# Verify none of the updated runtime files were changed.
[[ "$(cat "$MASTER_TIME_SYNC_SCRIPT")" == "updated time sync" ]]
[[ "$(cat "$MASTER_TIME_SYNC_UNIT")" == "updated time sync unit" ]]
[[ "$(cat "$MASTER_SYSTEMD_UNIT")" == "updated master unit" ]]

echo "PASS: Missing backup rejected without modifying runtime files."
echo
echo "=== TEST 5: REJECT INCOMPLETE MANIFEST ==="

# Prepare original runtime files.
printf 'original time sync\n' > "$MASTER_TIME_SYNC_SCRIPT"
printf 'original time sync unit\n' > "$MASTER_TIME_SYNC_UNIT"
printf 'original master unit\n' > "$MASTER_SYSTEMD_UNIT"

EXTERNAL_BACKUP_READY="false"
EXTERNAL_BACKUP_DIR=""

backup_external_runtime

# Simulate an upgrade modifying all three files.
printf 'updated time sync\n' > "$MASTER_TIME_SYNC_SCRIPT"
printf 'updated time sync unit\n' > "$MASTER_TIME_SYNC_UNIT"
printf 'updated master unit\n' > "$MASTER_SYSTEMD_UNIT"

# Remove the final manifest entry to simulate an incomplete backup.
manifest="$EXTERNAL_BACKUP_DIR/files.manifest"

head -n 2 "$manifest" > "$TEST_ROOT/incomplete.manifest"
cp "$TEST_ROOT/incomplete.manifest" "$manifest"

# Restoration must reject the incomplete manifest.
if restore_external_runtime; then
    echo "FAIL: Restoration accepted an incomplete manifest."
    exit 1
fi

# Confirm no runtime files were modified.
[[ "$(cat "$MASTER_TIME_SYNC_SCRIPT")" == "updated time sync" ]]
[[ "$(cat "$MASTER_TIME_SYNC_UNIT")" == "updated time sync unit" ]]
[[ "$(cat "$MASTER_SYSTEMD_UNIT")" == "updated master unit" ]]

echo "PASS: Incomplete manifest rejected without modifying runtime files."
echo
echo "=== TEST 6: REJECT CONFLICTING MANIFEST ==="

# Prepare the original runtime files.
printf 'original time sync\n' > "$MASTER_TIME_SYNC_SCRIPT"
printf 'original time sync unit\n' > "$MASTER_TIME_SYNC_UNIT"
printf 'original master unit\n' > "$MASTER_SYSTEMD_UNIT"

EXTERNAL_BACKUP_READY="false"
EXTERNAL_BACKUP_DIR=""

backup_external_runtime

# Simulate an upgrade modifying the runtime files.
printf 'updated time sync\n' > "$MASTER_TIME_SYNC_SCRIPT"
printf 'updated time sync unit\n' > "$MASTER_TIME_SYNC_UNIT"
printf 'updated master unit\n' > "$MASTER_SYSTEMD_UNIT"

manifest="$EXTERNAL_BACKUP_DIR/files.manifest"

# Replace one expected entry with a conflicting entry.
{
    printf 'PRESENT %s\n' "$MASTER_TIME_SYNC_SCRIPT"
    printf 'ABSENT %s\n' "$MASTER_TIME_SYNC_SCRIPT"
    printf 'PRESENT %s\n' "$MASTER_SYSTEMD_UNIT"
} > "$TEST_ROOT/conflicting.manifest"

cp "$TEST_ROOT/conflicting.manifest" "$manifest"

# Restoration must reject the conflicting manifest.
if restore_external_runtime; then
    echo "FAIL: Restoration accepted a conflicting manifest."
    exit 1
fi

# Verify no runtime files were modified.
[[ "$(cat "$MASTER_TIME_SYNC_SCRIPT")" == "updated time sync" ]]
[[ "$(cat "$MASTER_TIME_SYNC_UNIT")" == "updated time sync unit" ]]
[[ "$(cat "$MASTER_SYSTEMD_UNIT")" == "updated master unit" ]]

echo "PASS: Conflicting manifest rejected without modifying runtime files."
echo
echo "=== TEST 7: REJECT CORRUPTED BACKUP CONTENTS ==="

# Prepare original runtime files.
printf 'original time sync\n' > "$MASTER_TIME_SYNC_SCRIPT"
printf 'original time sync unit\n' > "$MASTER_TIME_SYNC_UNIT"
printf 'original master unit\n' > "$MASTER_SYSTEMD_UNIT"

EXTERNAL_BACKUP_READY="false"
EXTERNAL_BACKUP_DIR=""

backup_external_runtime

# Simulate an upgrade modifying the installed files.
printf 'updated time sync\n' > "$MASTER_TIME_SYNC_SCRIPT"
printf 'updated time sync unit\n' > "$MASTER_TIME_SYNC_UNIT"
printf 'updated master unit\n' > "$MASTER_SYSTEMD_UNIT"

# Corrupt one backup copy without changing its checksum record.
printf 'corrupted backup\n' > \
    "$EXTERNAL_BACKUP_DIR$MASTER_TIME_SYNC_UNIT"

# Restoration must reject the corrupted backup.
if restore_external_runtime; then
    echo "FAIL: Restoration accepted corrupted backup contents."
    exit 1
fi

# Verify the installed runtime files remain unchanged.
[[ "$(cat "$MASTER_TIME_SYNC_SCRIPT")" == "updated time sync" ]]
[[ "$(cat "$MASTER_TIME_SYNC_UNIT")" == "updated time sync unit" ]]
[[ "$(cat "$MASTER_SYSTEMD_UNIT")" == "updated master unit" ]]

echo "PASS: Corrupted backup rejected without modifying runtime files."
echo
echo "=== TEST 8: REJECT SYMLINKED RECOVERY DIRECTORY ==="

# Preserve the original recovery configuration.
ORIGINAL_RECOVERY_ROOT="$MASTER_RECOVERY_ROOT"

# Create an isolated directory that must not receive backup data.
SYMLINK_TARGET="$TEST_ROOT/symlink-target"
mkdir -p "$SYMLINK_TARGET"

# Point the recovery root at a symlink.
SYMLINK_RECOVERY_ROOT="$TEST_ROOT/symlink-recovery"
ln -s "$SYMLINK_TARGET" "$SYMLINK_RECOVERY_ROOT"

MASTER_RECOVERY_ROOT="$SYMLINK_RECOVERY_ROOT"
EXTERNAL_BACKUP_READY="false"
EXTERNAL_BACKUP_DIR=""

# Backup creation must reject the symlink.
if backup_external_runtime; then
    echo "FAIL: Symlinked recovery directory was accepted."
    exit 1
fi

# Confirm that no backup data was written through the symlink.
[[ -z "$(ls -A "$SYMLINK_TARGET")" ]]
[[ "$EXTERNAL_BACKUP_READY" == "false" ]]
[[ -z "$EXTERNAL_BACKUP_DIR" ]]

# Restore the original test configuration.
MASTER_RECOVERY_ROOT="$ORIGINAL_RECOVERY_ROOT"

echo "PASS: Symlinked recovery directory rejected without writing backup data."
echo
echo "=== TEST 9: REJECT NON-DIRECTORY RECOVERY ROOT ==="

ORIGINAL_RECOVERY_ROOT="$MASTER_RECOVERY_ROOT"

INVALID_RECOVERY_ROOT="$TEST_ROOT/invalid-recovery-root"
printf 'do not modify\n' > "$INVALID_RECOVERY_ROOT"

MASTER_RECOVERY_ROOT="$INVALID_RECOVERY_ROOT"
EXTERNAL_BACKUP_READY="false"
EXTERNAL_BACKUP_DIR=""

if backup_external_runtime; then
    echo "FAIL: Non-directory recovery root accepted."
    exit 1
fi

[[ "$(cat "$INVALID_RECOVERY_ROOT")" == "do not modify" ]]
[[ "$EXTERNAL_BACKUP_READY" == "false" ]]
[[ -z "$EXTERNAL_BACKUP_DIR" ]]

MASTER_RECOVERY_ROOT="$ORIGINAL_RECOVERY_ROOT"

echo "PASS: Non-directory recovery root rejected."

echo
echo "=== TEST 10: REJECT NON-DIRECTORY RECOVERY PARENT ==="

INVALID_RECOVERY_PARENT="$TEST_ROOT/invalid-recovery-parent"
printf 'do not modify\n' > "$INVALID_RECOVERY_PARENT"

MASTER_RECOVERY_ROOT="$INVALID_RECOVERY_PARENT/recovery"
EXTERNAL_BACKUP_READY="false"
EXTERNAL_BACKUP_DIR=""

if backup_external_runtime; then
    echo "FAIL: Non-directory recovery parent accepted."
    exit 1
fi

[[ "$(cat "$INVALID_RECOVERY_PARENT")" == "do not modify" ]]
[[ "$EXTERNAL_BACKUP_READY" == "false" ]]
[[ -z "$EXTERNAL_BACKUP_DIR" ]]

MASTER_RECOVERY_ROOT="$ORIGINAL_RECOVERY_ROOT"

echo "PASS: Non-directory recovery parent rejected."
echo
echo "=== TEST 11: REJECT SYMLINKED RECOVERY ANCESTOR ==="

ORIGINAL_RECOVERY_ROOT="$MASTER_RECOVERY_ROOT"

# Create a real directory and a symlink pointing to it.
ANCESTOR_TARGET="$TEST_ROOT/ancestor-target"
ANCESTOR_LINK="$TEST_ROOT/ancestor-link"

mkdir -p "$ANCESTOR_TARGET"
ln -s "$ANCESTOR_TARGET" "$ANCESTOR_LINK"

# The symlink is above both the recovery parent and root.
MASTER_RECOVERY_ROOT="$ANCESTOR_LINK/installer/recovery"

EXTERNAL_BACKUP_READY="false"
EXTERNAL_BACKUP_DIR=""

if backup_external_runtime; then
    echo "FAIL: Symlinked recovery ancestor accepted."
    exit 1
fi

# No directories or backup files should be created through the symlink.
[[ -z "$(ls -A "$ANCESTOR_TARGET")" ]] || {
    echo "FAIL: Recovery data written through symlinked ancestor."
    exit 1
}

[[ "$EXTERNAL_BACKUP_READY" == "false" ]]
[[ -z "$EXTERNAL_BACKUP_DIR" ]]

MASTER_RECOVERY_ROOT="$ORIGINAL_RECOVERY_ROOT"

echo "PASS: Symlinked recovery ancestor rejected without writing data."
echo
echo "=== TEST 12: VALIDATE RECOVERY DIRECTORY METADATA ==="

METADATA_TEST_DIR="$TEST_ROOT/metadata-test"
mkdir -m 0700 "$METADATA_TEST_DIR"

# Mock metadata for this test only.
MOCK_UID="0"
MOCK_GID="0"
MOCK_MODE="700"
SHARED_STAT_DEFINITION="$(declare -f stat)"
stat() {
    if [[ "$#" -eq 4 &&
          "$1" == "-c" &&
          "$3" == "--" &&
          "$4" == "$METADATA_TEST_DIR" ]]; then

        case "$2" in
            '%u') printf '%s\n' "$MOCK_UID" ;;
            '%g') printf '%s\n' "$MOCK_GID" ;;
            '%a') printf '%s\n' "$MOCK_MODE" ;;
            *) return 1 ;;
        esac
    else
        eval "$SHARED_STAT_DEFINITION"
        stat "$@"
    fi
}

# Case A: Valid root-owned private directory.
validate_recovery_directory "$METADATA_TEST_DIR" || {
    echo "FAIL: Valid recovery directory rejected."
    exit 1
}

# Case B: Non-root ownership.
MOCK_UID="1000"

if validate_recovery_directory "$METADATA_TEST_DIR"; then
    echo "FAIL: Non-root-owned directory accepted."
    exit 1
fi

MOCK_UID="0"

# Case C: Incorrect group.
MOCK_GID="1000"

if validate_recovery_directory "$METADATA_TEST_DIR"; then
    echo "FAIL: Incorrect recovery directory group accepted."
    exit 1
fi

MOCK_GID="0"

# Case D: Insecure permissions.
MOCK_MODE="755"

if validate_recovery_directory "$METADATA_TEST_DIR"; then
    echo "FAIL: Insecure recovery directory permissions accepted."
    exit 1
fi

MOCK_MODE="700"

# Case E: Symlink rejection.
METADATA_TEST_LINK="$TEST_ROOT/metadata-link"
ln -s "$METADATA_TEST_DIR" "$METADATA_TEST_LINK"

if validate_recovery_directory "$METADATA_TEST_LINK"; then
    echo "FAIL: Symlinked recovery directory accepted."
    exit 1
fi

# Restore the shared recovery-directory metadata mock.
eval "$SHARED_STAT_DEFINITION"
unset SHARED_STAT_DEFINITION

echo "PASS: Recovery ownership, group, permissions and symlink validation."
echo
echo "=== TEST 13: RESTORE AN EARLIER OPERATOR DROP-IN ==="

# A custom-state Master already had a drop-in; the failed upgrade
# rewrote it. Rollback restores the earlier one, byte for byte.
mkdir -p "$(dirname "$MASTER_OPERATOR_STATE_DROPIN")"
printf '[Service]\nReadWritePaths=\nReadWritePaths=/srv/state/alerts/incidents/open\n' \
    > "$MASTER_OPERATOR_STATE_DROPIN"
cp "$MASTER_OPERATOR_STATE_DROPIN" "$TEST_ROOT/dropin.before"

EXTERNAL_BACKUP_READY="false"
EXTERNAL_BACKUP_DIR=""
backup_external_runtime > /dev/null
grep -Fxq "PRESENT $MASTER_OPERATOR_STATE_DROPIN" "$EXTERNAL_BACKUP_DIR/files.manifest"

printf 'rewritten by the failed upgrade\n' > "$MASTER_OPERATOR_STATE_DROPIN"
restore_external_runtime > /dev/null
cmp "$TEST_ROOT/dropin.before" "$MASTER_OPERATOR_STATE_DROPIN"

echo "PASS: An earlier operator drop-in restored on rollback."
echo
echo "=== RESULTS ==="
echo "13 external recovery tests passed."