
#!/usr/bin/env bash

# InfraGuard Agent Installer — Integration Tests
# Uses real package staging, backup, restoration and rollback functions.
# Root-owned directory creation, chown and systemd are simulated.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALLER="$ROOT/installer/install.sh"
PACKAGE="$ROOT/packaging/dist/infraguard-agent-0.3.10.tar.gz"

if [[ ! -f "$PACKAGE" ]]; then
    echo "ERROR: Build the Agent package before integration testing." >&2
    exit 1
fi

# Load selected production functions without invoking main().
eval "$(
    for function in \
        validate_recovery_ancestors \
        validate_recovery_directory \
        backup_external_runtime \
        validate_restore_target \
        restore_external_runtime \
        begin_agent_transaction \
        prepare_staging_install \
        install_package \
        rollback_installation \
        rollback_fresh_installation \
        restore_agent_service_state \
        rollback_agent_transaction \
        run_step \
        cleanup
    do
        sed -n "/^${function}() {/,/^}/p" "$INSTALLER"
    done
)"

WORK_DIR="$(mktemp -d)"
trap 'chmod -R u+rwX "$WORK_DIR" 2>/dev/null || true; rm -rf -- "$WORK_DIR"' EXIT

passed=0
failed=0

log_info() { :; }
log_error() { printf 'ERROR: %s\n' "$*" >&2; }
log_step() { :; }
report_installation_failure() { :; }

pass() {
    echo "PASS: $1"
    ((passed += 1))
}

fail() {
    echo "FAIL: $1"
    ((failed += 1))
}

# Simulate systemd and maintain service state across operations.
systemctl() {
    printf '%s\n' "$*" >> "$TEST_DIR/systemctl.log"

    case "$1" in
        show)
            echo "$MOCK_LOAD_STATE"
            ;;
        is-active)
            [[ "$MOCK_ACTIVE" == "true" ]]
            ;;
        is-enabled)
            if [[ "$MOCK_ENABLED" == "true" ]]; then
                echo enabled
                return 0
            fi
            echo disabled
            return 1
            ;;
        start|restart)
            MOCK_ACTIVE="true"
            ;;
        stop)
            MOCK_ACTIVE="false"
            ;;
        enable)
            MOCK_ENABLED="true"
            ;;
        disable)
            MOCK_ENABLED="false"
            ;;
        daemon-reload)
            return 0
            ;;
        *)
            return 1
            ;;
    esac
}

# Simulate root-owned recovery storage, without changing laptop ownership.
install() {
    if [[ "${1:-}" == "-d" &&
          "${2:-}" == "-o" &&
          "${3:-}" == "root" &&
          "${4:-}" == "-g" &&
          "${5:-}" == "root" &&
          "${6:-}" == "-m" &&
          "${7:-}" == "0700" ]]; then

        command mkdir -p -- "${@: -1}"
        command chmod 0700 -- "${@: -1}"
    else
        command install "$@"
    fi
}

stat() {
    local target="${@: -1}"

    if [[ "$target" == "$AGENT_RECOVERY_ROOT" ||
          "$target" == "$(dirname "$AGENT_RECOVERY_ROOT")" ]]; then
        case "${2:-}" in
            '%u'|'%g') echo 0 ;;
            '%a') echo 700 ;;
            *) command stat "$@" ;;
        esac
    else
        command stat "$@"
    fi
}

# Avoid root ownership changes during package staging.
chown() {
    return 0
}

setup_fixture() {
    local name="$1"
    local mode="$2"
    local index

    TEST_DIR="$WORK_DIR/$name"

    mkdir -p "$TEST_DIR/download" "$TEST_DIR/state"

    AGENT_VERSION="0.3.10"
    PACKAGE_NAME="infraguard-agent-0.3.10.tar.gz"

    AGENT_INSTALL_DIR="$TEST_DIR/software"
    AGENT_CONFIG_DIR="$TEST_DIR/config"
    AGENT_STATE_DIR="$TEST_DIR/state"
    TEMP_DIR="$TEST_DIR/download"

    AGENT_RECOVERY_ROOT="$TEST_DIR/recovery-parent/recovery"

    STAGING_DIR=""
    BACKUP_DIR=""
    BACKUP_STATUS="NOT_CREATED"
    RECOVERY_DIR=""
    RECOVERY_STATUS="NOT_CREATED"

    TRANSACTION_STARTED="false"
    AGENT_SOFTWARE_WAS_PRESENT="false"
    AGENT_SOFTWARE_ACTIVATED="false"

    AGENT_SERVICE_WAS_INSTALLED="unknown"
    AGENT_SERVICE_WAS_ACTIVE="unknown"
    AGENT_SERVICE_WAS_ENABLED="unknown"

    ROLLBACK_ATTEMPTED="false"
    ROLLBACK_SUCCEEDED="false"
    INSTALL_RESULT="FAILED"
    CURRENT_STEP=""

    MOCK_LOAD_STATE="not-found"
    MOCK_ACTIVE="false"
    MOCK_ENABLED="false"

    RECOVERY_FILES=(
        "$TEST_DIR/config/agent.conf"
        "$TEST_DIR/systemd/agent.service"
        "$TEST_DIR/timesync/time_sync.sh"
        "$TEST_DIR/systemd/time_sync.service"
    )

    : > "$TEST_DIR/systemctl.log"

    cp -- "$PACKAGE" "$TEMP_DIR/$PACKAGE_NAME"

    printf 'persistent-identity\n' > "$AGENT_STATE_DIR/identity"

    if [[ "$mode" == "upgrade" ]]; then
        mkdir -p "$AGENT_INSTALL_DIR"
        printf 'old-software\n' > "$AGENT_INSTALL_DIR/marker"

        for index in "${!RECOVERY_FILES[@]}"; do
            mkdir -p "$(dirname "${RECOVERY_FILES[$index]}")"

            printf 'old-runtime-%s\n' "$index" \
                > "${RECOVERY_FILES[$index]}"
        done

        MOCK_LOAD_STATE="loaded"
        MOCK_ACTIVE="true"
        MOCK_ENABLED="true"
    fi
}

# A simulated failure that occurs after runtime files are replaced.
fail_after_mutation() {
    local file

    for file in "${RECOVERY_FILES[@]}"; do
        printf 'new-runtime\n' > "$file"
    done

    return 42
}

# Scenario 1: A successful upgrade retains new software and cleans backups.
setup_fixture successful_upgrade upgrade

if begin_agent_transaction &&
   install_package; then

    INSTALL_RESULT="SUCCESS"
    cleanup

    if [[ -f "$AGENT_INSTALL_DIR/VERSION" &&
          ! -e "$AGENT_INSTALL_DIR/marker" &&
          "$BACKUP_STATUS" == "REMOVED" &&
          "$RECOVERY_STATUS" == "REMOVED" ]]; then
        pass "Successful upgrade activates software and cleans backups"
    else
        fail "Successful upgrade activates software and cleans backups"
    fi
else
    fail "Successful upgrade activates software and cleans backups"
fi

# Scenario 2: A failed upgrade restores software and all runtime files.
setup_fixture failed_upgrade upgrade

if begin_agent_transaction && install_package; then
    exit_code=0
    run_step "Injected runtime failure" fail_after_mutation ||
        exit_code=$?

    restored="true"

    for index in "${!RECOVERY_FILES[@]}"; do
        if [[ "$(cat "${RECOVERY_FILES[$index]}")" != "old-runtime-$index" ]]; then
            restored="false"
        fi
    done

    if [[ "$exit_code" == "42" &&
          "$restored" == "true" &&
          -f "$AGENT_INSTALL_DIR/marker" &&
          "$RECOVERY_STATUS" == "RESTORED" &&
          "$ROLLBACK_SUCCEEDED" == "true" &&
          "$MOCK_ACTIVE" == "true" &&
          "$MOCK_ENABLED" == "true" ]]; then
        pass "Failed upgrade restores software, files and service state"
    else
        fail "Failed upgrade restores software, files and service state"
    fi
else
    fail "Failed upgrade fixture prepared"
fi

# Scenario 3: Failed rollback retains external recovery evidence.
if [[ -d "$RECOVERY_DIR" ]]; then
    cleanup

    if [[ -d "$RECOVERY_DIR" ]]; then
        pass "Failed upgrade preserves recovery evidence"
    else
        fail "Failed upgrade preserves recovery evidence"
    fi
else
    fail "Failed upgrade preserves recovery evidence"
fi

# Scenario 4: Fresh-install failure removes new software, not identity.
setup_fixture failed_fresh_install fresh

if begin_agent_transaction && install_package; then
    mkdir -p "$AGENT_CONFIG_DIR"
    printf 'new-config\n' > "${RECOVERY_FILES[0]}"

    MOCK_ACTIVE="true"
    MOCK_ENABLED="true"

    exit_code=0
    run_step "Injected fresh-install failure" \
        bash -c 'exit 42' || exit_code=$?

    if [[ "$exit_code" == "42" &&
          ! -e "$AGENT_INSTALL_DIR" &&
          ! -e "${RECOVERY_FILES[0]}" &&
          -f "$AGENT_STATE_DIR/identity" &&
          "$MOCK_ACTIVE" == "false" &&
          "$MOCK_ENABLED" == "false" &&
          "$ROLLBACK_SUCCEEDED" == "true" ]]; then
        pass "Fresh-install rollback preserves identity and removes new files"
    else
        fail "Fresh-install rollback preserves identity and removes new files"
    fi
else
    fail "Failed fresh-install fixture prepared"
fi

# Scenario 5: Staging failure must not remove existing software.
setup_fixture staging_failure upgrade

mkdir -p "$AGENT_INSTALL_DIR.new.$$"
printf 'collision\n' > "$AGENT_INSTALL_DIR.new.$$/important"

if begin_agent_transaction; then
    exit_code=0
    run_step "Injected staging collision" install_package ||
        exit_code=$?

    if [[ "$exit_code" != "0" &&
          -f "$AGENT_INSTALL_DIR/marker" &&
          -f "$AGENT_INSTALL_DIR.new.$$/important" &&
          "$ROLLBACK_SUCCEEDED" == "true" ]]; then
        pass "Staging failure preserves previous software"
    else
        fail "Staging failure preserves previous software"
    fi
else
    fail "Staging-failure transaction prepared"
fi

echo
echo "=== AGENT INSTALLER INTEGRATION RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"

[[ "$failed" -eq 0 ]]
