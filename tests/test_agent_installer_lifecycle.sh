
#!/usr/bin/env bash

# InfraGuard Agent Installer — Functional Set C
# Lifecycle, package security, and failure-handling unit tests.
# No real installation, service changes, or network downloads.

set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALLER="$PROJECT_ROOT/installer/install.sh"

# Load production functions without executing the installer entrypoint.
eval "$(
    for function in \
        validate_package \
        prepare_staging_install \
        download_package \
        initialize_agent \
        begin_agent_transaction \
        cleanup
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

# Reset state between isolated test scenarios.
setup_fixture() {
    TEST_DIR="$WORK_DIR/$1"
    mkdir -p "$TEST_DIR"

    AGENT_VERSION="0.3.0"
    PACKAGE_NAME="infraguard-agent-${AGENT_VERSION}.tar.gz"

    AGENT_INSTALL_DIR="$TEST_DIR/software"
    AGENT_CONFIG_DIR="$TEST_DIR/config"
    AGENT_USER="infraguard"

    TEMP_DIR="$TEST_DIR/download"
    mkdir -p "$TEMP_DIR"

    STAGING_DIR=""
    BACKUP_DIR=""
    BACKUP_STATUS="NOT_CREATED"

    RECOVERY_DIR=""
    RECOVERY_STATUS="NOT_CREATED"
    AGENT_RECOVERY_ROOT="$TEST_DIR/recovery-root"

    TRANSACTION_STARTED="false"
    AGENT_SOFTWARE_WAS_PRESENT="false"

    AGENT_SERVICE_WAS_INSTALLED="unknown"
    AGENT_SERVICE_WAS_ACTIVE="unknown"
    AGENT_SERVICE_WAS_ENABLED="unknown"

    INSTALL_RESULT="FAILED"
}

# Generate controlled tar.gz fixtures for archive security tests.
make_archive() {
    local archive="$1"
    local variant="$2"

    python3 - "$archive" "$variant" <<'PY'
import io
import sys
import tarfile

archive_path, variant = sys.argv[1:]
root = "infraguard-agent-0.3.0"

def add_file(archive, name, content=b"test\n"):
    entry = tarfile.TarInfo(name)
    entry.size = len(content)
    entry.mode = 0o644
    archive.addfile(entry, io.BytesIO(content))

with tarfile.open(archive_path, "w:gz") as archive:
    directory = tarfile.TarInfo(root + "/")
    directory.type = tarfile.DIRTYPE
    directory.mode = 0o755
    archive.addfile(directory)

    add_file(archive, root + "/VERSION", b"0.3.0\n")
    add_file(archive, root + "/agent.sh", b"#!/bin/bash\n")

    if variant == "traversal":
        add_file(archive, root + "/../../escape.txt")

    elif variant == "symlink":
        entry = tarfile.TarInfo(root + "/unsafe-link")
        entry.type = tarfile.SYMTYPE
        entry.linkname = "/etc/passwd"
        archive.addfile(entry)

    elif variant == "duplicate":
        add_file(archive, root + "/VERSION", b"other\n")

    elif variant == "outside-root":
        add_file(archive, "unexpected/file.txt")
PY
}

# 1 — Valid archive.
setup_fixture valid_package
make_archive "$TEMP_DIR/$PACKAGE_NAME" valid

if validate_package; then
    pass "Valid Agent archive accepted"
else
    fail "Valid Agent archive accepted"
fi

# 2 — Path traversal.
setup_fixture traversal
make_archive "$TEMP_DIR/$PACKAGE_NAME" traversal

if ! validate_package; then
    pass "Archive path traversal rejected"
else
    fail "Archive path traversal rejected"
fi

# 3 — Symlink member.
setup_fixture symlink
make_archive "$TEMP_DIR/$PACKAGE_NAME" symlink

if ! validate_package; then
    pass "Archive symlink rejected"
else
    fail "Archive symlink rejected"
fi

# 4 — Duplicate archive member.
setup_fixture duplicate
make_archive "$TEMP_DIR/$PACKAGE_NAME" duplicate

if ! validate_package; then
    pass "Duplicate archive member rejected"
else
    fail "Duplicate archive member rejected"
fi

# 5 — Unexpected package root.
setup_fixture outside_root
make_archive "$TEMP_DIR/$PACKAGE_NAME" outside-root

if ! validate_package; then
    pass "Unexpected package root rejected"
else
    fail "Unexpected package root rejected"
fi

# 6 — Successful package staging.
setup_fixture staging_success
make_archive "$TEMP_DIR/$PACKAGE_NAME" valid

# Only ownership changes are mocked; extraction and copying are real.
chown() {
    return 0
}

if prepare_staging_install &&
   [[ -f "$STAGING_DIR/VERSION" ]] &&
   [[ "$(cat "$STAGING_DIR/VERSION")" == "0.3.0" ]]; then
    pass "Package staged successfully"
else
    fail "Package staged successfully"
fi

unset -f chown

# 7 — Existing staging directory must not be deleted.
setup_fixture staging_collision
make_archive "$TEMP_DIR/$PACKAGE_NAME" valid

collision="$AGENT_INSTALL_DIR.new.$$"
mkdir -p "$collision"
printf 'preserve\n' > "$collision/important"

if ! prepare_staging_install &&
   [[ "$(cat "$collision/important")" == "preserve" ]]; then
    pass "Existing staging directory preserved"
else
    fail "Existing staging directory preserved"
fi

# 8 — Failed package download must propagate error.
setup_fixture download_failure
AGENT_PACKAGE_URL="http://example.invalid"

curl() {
    return 22
}

if ! download_package; then
    pass "Download failure propagated"
else
    fail "Download failure propagated"
fi

unset -f curl

# 9 — Failed Agent initialization must propagate error.
setup_fixture initialization_failure
mkdir -p "$AGENT_INSTALL_DIR/agent"
printf '#!/bin/bash\nexit 42\n' \
    > "$AGENT_INSTALL_DIR/agent/init.sh"

runuser() {
    return 42
}

if ! initialize_agent; then
    pass "Agent initialization failure propagated"
else
    fail "Agent initialization failure propagated"
fi

unset -f runuser

# 10 — Failed recovery backup must prevent transaction start.
setup_fixture transaction_failure

systemctl() {
    case "$1" in
        show) echo loaded ;;
        is-active) return 1 ;;
        is-enabled)
            echo disabled
            return 1
            ;;
        *) return 0 ;;
    esac
}

backup_external_runtime() {
    RECOVERY_STATUS="IN_PROGRESS"
    RECOVERY_DIR="$TEST_DIR/recovery-incomplete"
    mkdir -p "$RECOVERY_DIR"
    return 1
}

if ! begin_agent_transaction &&
   [[ "$TRANSACTION_STARTED" == "false" ]] &&
   [[ -d "$RECOVERY_DIR" ]]; then
    pass "Failed transaction preparation preserves evidence"
else
    fail "Failed transaction preparation preserves evidence"
fi

unset -f systemctl backup_external_runtime

# 11 — Failed installation must preserve recovery backups.
setup_fixture cleanup_failure

BACKUP_DIR="$AGENT_INSTALL_DIR.backup.$$"
STAGING_DIR="$AGENT_INSTALL_DIR.new.$$"
RECOVERY_DIR="$AGENT_RECOVERY_ROOT/external.test"

mkdir -p "$BACKUP_DIR" "$STAGING_DIR" "$RECOVERY_DIR"

printf 'old\n' > "$BACKUP_DIR/version"
printf 'evidence\n' > "$RECOVERY_DIR/manifest"

cleanup

if [[ -d "$BACKUP_DIR" &&
      -d "$RECOVERY_DIR" &&
      ! -e "$STAGING_DIR" ]]; then
    pass "Failed installation preserves recovery evidence"
else
    fail "Failed installation preserves recovery evidence"
fi

# 12 — Successful installation removes verified temporary backups.
setup_fixture cleanup_success

BACKUP_DIR="$AGENT_INSTALL_DIR.backup.$$"
STAGING_DIR="$AGENT_INSTALL_DIR.new.$$"
RECOVERY_DIR="$AGENT_RECOVERY_ROOT/external.test"

mkdir -p "$BACKUP_DIR" "$STAGING_DIR" "$RECOVERY_DIR"

INSTALL_RESULT="SUCCESS"
RECOVERY_STATUS="CREATED"

cleanup

if [[ ! -e "$BACKUP_DIR" &&
      ! -e "$STAGING_DIR" &&
      ! -e "$RECOVERY_DIR" &&
      "$BACKUP_STATUS" == "REMOVED" &&
      "$RECOVERY_STATUS" == "REMOVED" ]]; then
    pass "Successful installation cleans verified backups"
else
    fail "Successful installation cleans verified backups"
fi

# 13 — Cleanup must refuse unrelated staging directories.
setup_fixture cleanup_safety

STAGING_DIR="$TEST_DIR/unrelated"
mkdir -p "$STAGING_DIR"
printf 'keep\n' > "$STAGING_DIR/important"

cleanup

if [[ -f "$STAGING_DIR/important" ]]; then
    pass "Unrelated staging directory preserved"
else
    fail "Unrelated staging directory preserved"
fi

echo
echo "=== AGENT INSTALLER LIFECYCLE RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"

[[ "$failed" -eq 0 ]]
