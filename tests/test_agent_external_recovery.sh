
#!/usr/bin/env bash

# InfraGuard
# Agent External Recovery Unit Tests

set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALLER="$PROJECT_ROOT/installer/install.sh"

# Load the functions under test without executing the installer.
eval "$(
    for function in \
        validate_recovery_ancestors \
        validate_recovery_directory \
        backup_external_runtime \
        validate_restore_target \
        restore_external_runtime
    do
        sed -n "/^${function}() {/,/^}/p" "$INSTALLER"
    done
)"

WORK_DIR="$(mktemp -d)"
trap 'rm -rf -- "$WORK_DIR"' EXIT

passed=0
failed=0

log_info() { :; }
log_error() { printf 'ERROR: %s\n' "$*" >&2; }

pass() {
    printf 'PASS: %s\n' "$1"
    ((passed += 1))
}

fail() {
    printf 'FAIL: %s\n' "$1"
    ((failed += 1))
}

# Prepare a complete recovery fixture under a temporary directory.
setup_fixture() {
    local name="$1"
    local file
    local index

    TEST_DIR="$WORK_DIR/$name"
    RECOVERY_DIR="$TEST_DIR/recovery"
    RECOVERY_STATUS="CREATED"

    mkdir -p "$RECOVERY_DIR"

    RECOVERY_FILES=(
        "$TEST_DIR/config/agent.conf"
        "$TEST_DIR/systemd/agent.service"
        "$TEST_DIR/runtime/time_sync.sh"
        "$TEST_DIR/systemd/time_sync.service"
    )

    for file in "${RECOVERY_FILES[@]}"; do
        mkdir -p "$(dirname "$file")"
        printf 'original:%s\n' "$(basename "$file")" > "$file"
    done

    chmod 600 "${RECOVERY_FILES[0]}"

    : > "$RECOVERY_DIR/files.manifest"
    : > "$RECOVERY_DIR/files.sha256"

    for index in "${!RECOVERY_FILES[@]}"; do
        file="${RECOVERY_FILES[$index]}"

        mkdir -p "$RECOVERY_DIR$(dirname "$file")"
        cp -p "$file" "$RECOVERY_DIR$file"

        printf 'PRESENT %s\n' "$file" \
            >> "$RECOVERY_DIR/files.manifest"

        (
            cd "$RECOVERY_DIR"
            sha256sum -- "${file#/}"
        ) >> "$RECOVERY_DIR/files.sha256"
    done
}

# 1. Restore modified files.
setup_fixture restore_success

printf 'modified\n' > "${RECOVERY_FILES[0]}"

if restore_external_runtime &&
   grep -q '^original:' "${RECOVERY_FILES[0]}" &&
   [[ "$RECOVERY_STATUS" == "RESTORED" ]]; then
    pass "Modified configuration restored"
else
    fail "Modified configuration restored"
fi

# 2. Preserve original file permissions.
if [[ "$(stat -c '%a' "${RECOVERY_FILES[0]}")" == "600" ]]; then
    pass "Original file permissions restored"
else
    fail "Original file permissions restored"
fi

# 3. Remove a file that was originally absent.
setup_fixture absent_file

file="${RECOVERY_FILES[3]}"
sed -i "4c\\ABSENT $file" "$RECOVERY_DIR/files.manifest"
sed -i '4d' "$RECOVERY_DIR/files.sha256"
rm -f "$RECOVERY_DIR$file"

printf 'introduced-by-upgrade\n' > "$file"

if restore_external_runtime && [[ ! -e "$file" ]]; then
    pass "Originally absent file removed"
else
    fail "Originally absent file removed"
fi

# 4. Reject corrupted backup content.
setup_fixture corrupted_backup

printf 'tampered\n' > "$RECOVERY_DIR${RECOVERY_FILES[0]}"
printf 'installed-value\n' > "${RECOVERY_FILES[0]}"

if ! restore_external_runtime &&
   grep -q '^installed-value$' "${RECOVERY_FILES[0]}"; then
    pass "Corrupted backup rejected without modification"
else
    fail "Corrupted backup rejected without modification"
fi

# 5. Reject an incomplete manifest.
setup_fixture incomplete_manifest

sed -i '$d' "$RECOVERY_DIR/files.manifest"

if ! restore_external_runtime; then
    pass "Incomplete manifest rejected"
else
    fail "Incomplete manifest rejected"
fi

# 6. Reject an unauthorized manifest destination.
setup_fixture unauthorized_path

sed -i "1c\\PRESENT $TEST_DIR/unauthorized" \
    "$RECOVERY_DIR/files.manifest"

if ! restore_external_runtime; then
    pass "Unauthorized manifest destination rejected"
else
    fail "Unauthorized manifest destination rejected"
fi

# 7. Reject a missing backup copy.
setup_fixture missing_backup

rm -f "$RECOVERY_DIR${RECOVERY_FILES[1]}"

if ! restore_external_runtime; then
    pass "Missing backup file rejected"
else
    fail "Missing backup file rejected"
fi

# 8. Reject a symlink at a restoration target.
setup_fixture symlink_target

rm -f "${RECOVERY_FILES[0]}"
ln -s "${RECOVERY_FILES[1]}" "${RECOVERY_FILES[0]}"

if ! restore_external_runtime; then
    pass "Symlink restoration target rejected"
else
    fail "Symlink restoration target rejected"
fi

# 9. Reject additional checksum entries.
setup_fixture extra_checksum

cat "$RECOVERY_DIR/files.sha256" \
    | head -1 >> "$RECOVERY_DIR/files.sha256"

if ! restore_external_runtime; then
    pass "Additional checksum entry rejected"
else
    fail "Additional checksum entry rejected"
fi

echo
echo "=== AGENT EXTERNAL RECOVERY TEST RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"

[[ "$failed" -eq 0 ]]
