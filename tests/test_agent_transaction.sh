
#!/usr/bin/env bash

# InfraGuard Agent installer transaction unit tests.
# All filesystem changes are confined to temporary directories.
# systemctl is mocked; no system services are modified.

set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALLER="$PROJECT_ROOT/installer/install.sh"

# Load production functions without executing main().
eval "$(
    for function in \
        begin_agent_transaction \
        install_package \
        rollback_installation \
        rollback_fresh_installation \
        restore_agent_service_state \
        rollback_agent_transaction \
        run_step \
        check_enrollment_install \
        main
    do
        sed -n "/^${function}() {/,/^}/p" "$INSTALLER"
    done
)"

WORK_DIR="$(mktemp -d)"
trap 'rm -rf -- "$WORK_DIR"' EXIT

passed=0
failed=0

log_info() { :; }
log_error() { :; }
log_step() { :; }
report_installation_failure() { :; }
require_root() { return 0; }
create_log_directory() { return 0; }
cleanup() { :; }

# Mock the recovery-data functions already covered by Set A.
backup_external_runtime() {
    RECOVERY_STATUS="CREATED"
    return 0
}

restore_external_runtime() {
    if [[ "${MOCK_RESTORE_FAILURE:-false}" == "true" ]]; then
        return 1
    fi

    RECOVERY_STATUS="RESTORED"
    return 0
}

prepare_staging_install() {
    STAGING_DIR="$TEST_DIR/staging"
    mkdir -p "$STAGING_DIR"
    printf 'new-version\n' > "$STAGING_DIR/version"
}

# Simulate systemd state and record service operations.
# Simulate systemd state transitions without touching real services.
systemctl() {
    printf '%s\n' "$*" >> "$TEST_DIR/systemctl.log"

    case "$1" in
        show)
            printf '%s\n' "$MOCK_LOAD_STATE"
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
            return 0
            ;;

        stop)
            MOCK_ACTIVE="false"
            return 0
            ;;

        enable)
            MOCK_ENABLED="true"
            return 0
            ;;

        disable)
            MOCK_ENABLED="false"
            return 0
            ;;

        daemon-reload)
            return 0
            ;;

        *)
            return 1
            ;;
    esac
}

pass() {
    printf 'PASS: %s\n' "$1"
    ((passed += 1))
}

fail() {
    printf 'FAIL: %s\n' "$1"
    ((failed += 1))
}

# Reset transaction state for an independent test.
setup_fixture() {
    TEST_DIR="$WORK_DIR/$1"
    mkdir -p "$TEST_DIR"

    AGENT_INSTALL_DIR="$TEST_DIR/software"
    BACKUP_DIR="$TEST_DIR/old-software"
    STAGING_DIR=""
    RECOVERY_DIR="$TEST_DIR/recovery"

    BACKUP_STATUS="NOT_CREATED"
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

    MOCK_LOAD_STATE="loaded"
    MOCK_ACTIVE="true"
    MOCK_ENABLED="true"
    MOCK_RESTORE_FAILURE="false"

    : > "$TEST_DIR/systemctl.log"
}

# Test 1: Capture an existing active, enabled installation.
setup_fixture existing_state
mkdir -p "$AGENT_INSTALL_DIR"

if begin_agent_transaction &&
   [[ "$AGENT_SOFTWARE_WAS_PRESENT" == "true" ]] &&
   [[ "$AGENT_SERVICE_WAS_ACTIVE" == "true" ]] &&
   [[ "$AGENT_SERVICE_WAS_ENABLED" == "true" ]] &&
   [[ "$TRANSACTION_STARTED" == "true" ]]; then
    pass "Existing Agent transaction state captured"
else
    fail "Existing Agent transaction state captured"
fi

# Test 2: Capture an installation with no existing service.
setup_fixture absent_service
MOCK_LOAD_STATE="not-found"
MOCK_ACTIVE="false"
MOCK_ENABLED="false"

if begin_agent_transaction &&
   [[ "$AGENT_SOFTWARE_WAS_PRESENT" == "false" ]] &&
   [[ "$AGENT_SERVICE_WAS_INSTALLED" == "false" ]] &&
   [[ "$AGENT_SERVICE_WAS_ACTIVE" == "false" ]]; then
    pass "Missing Agent installation detected"
else
    fail "Missing Agent installation detected"
fi

# Test 3: Package activation retains previous software.
setup_fixture software_activation
mkdir -p "$AGENT_INSTALL_DIR"
printf 'old-version\n' > "$AGENT_INSTALL_DIR/version"
AGENT_SOFTWARE_WAS_PRESENT="true"

if install_package &&
   [[ "$(cat "$AGENT_INSTALL_DIR/version")" == "new-version" ]] &&
   [[ "$(cat "$BACKUP_DIR/version")" == "old-version" ]] &&
   [[ "$BACKUP_STATUS" == "CREATED" ]] &&
   [[ "$AGENT_SOFTWARE_ACTIVATED" == "true" ]]; then
    pass "Previous software retained during upgrade"
else
    fail "Previous software retained during upgrade"
fi

# Test 4: Upgrade rollback restores previous software.
setup_fixture upgrade_rollback
mkdir -p "$AGENT_INSTALL_DIR" "$BACKUP_DIR"
printf 'new-version\n' > "$AGENT_INSTALL_DIR/version"
printf 'old-version\n' > "$BACKUP_DIR/version"

TRANSACTION_STARTED="true"
AGENT_SOFTWARE_WAS_PRESENT="true"
AGENT_SERVICE_WAS_INSTALLED="true"
AGENT_SERVICE_WAS_ACTIVE="true"
AGENT_SERVICE_WAS_ENABLED="true"
BACKUP_STATUS="CREATED"
RECOVERY_STATUS="CREATED"

if rollback_agent_transaction &&
   [[ "$(cat "$AGENT_INSTALL_DIR/version")" == "old-version" ]] &&
   [[ "$RECOVERY_STATUS" == "RESTORED" ]] &&
   [[ "$ROLLBACK_SUCCEEDED" == "true" ]] &&
   grep -q '^restart infraguard-agent.service$' "$TEST_DIR/systemctl.log"; then
    pass "Upgrade rollback restores software and active service"
else
    fail "Upgrade rollback restores software and active service"
fi

# Test 5: Inactive, disabled service remains inactive.
setup_fixture inactive_service
mkdir -p "$AGENT_INSTALL_DIR"
printf 'old-version\n' > "$AGENT_INSTALL_DIR/version"

TRANSACTION_STARTED="true"
AGENT_SOFTWARE_WAS_PRESENT="true"
AGENT_SERVICE_WAS_INSTALLED="true"
AGENT_SERVICE_WAS_ACTIVE="false"
AGENT_SERVICE_WAS_ENABLED="false"
RECOVERY_STATUS="CREATED"

if rollback_agent_transaction &&
   grep -q '^disable infraguard-agent.service$' "$TEST_DIR/systemctl.log" &&
   ! grep -q '^restart infraguard-agent.service$' "$TEST_DIR/systemctl.log" &&
   [[ "$ROLLBACK_SUCCEEDED" == "true" ]]; then
    pass "Inactive and disabled service state preserved"
else
    fail "Inactive and disabled service state preserved"
fi

# Test 6: Failed fresh installation removes its software.
setup_fixture fresh_install_rollback
mkdir -p "$AGENT_INSTALL_DIR"
printf 'new-version\n' > "$AGENT_INSTALL_DIR/version"

TRANSACTION_STARTED="true"
AGENT_SOFTWARE_WAS_PRESENT="false"
AGENT_SERVICE_WAS_INSTALLED="false"
AGENT_SERVICE_WAS_ACTIVE="false"
AGENT_SERVICE_WAS_ENABLED="false"
RECOVERY_STATUS="CREATED"

if rollback_agent_transaction &&
   [[ ! -e "$AGENT_INSTALL_DIR" ]] &&
   [[ "$ROLLBACK_SUCCEEDED" == "true" ]]; then
    pass "Fresh-install software removed after failure"
else
    fail "Fresh-install software removed after failure"
fi

# Test 7: Failed runtime restoration prevents service restart.
setup_fixture recovery_failure
mkdir -p "$AGENT_INSTALL_DIR"

TRANSACTION_STARTED="true"
AGENT_SOFTWARE_WAS_PRESENT="true"
AGENT_SERVICE_WAS_INSTALLED="true"
AGENT_SERVICE_WAS_ACTIVE="true"
AGENT_SERVICE_WAS_ENABLED="true"
RECOVERY_STATUS="CREATED"
MOCK_RESTORE_FAILURE="true"

if ! rollback_agent_transaction &&
   [[ "$ROLLBACK_SUCCEEDED" == "false" ]] &&
   ! grep -q '^restart infraguard-agent.service$' "$TEST_DIR/systemctl.log"; then
    pass "Incomplete external recovery blocks service restart"
else
    fail "Incomplete external recovery blocks service restart"
fi

# Test 8: Installation step retains its original error code.
setup_fixture step_failure

TRANSACTION_STARTED="false"

failed_step() {
    return 42
}

exit_code=0
run_step "Simulated failure" failed_step || exit_code=$?

if [[ "$exit_code" == "42" ]]; then
    pass "Original installation failure code preserved"
else
    fail "Original installation failure code preserved"
fi

# Test 9: Main installation stops after the first failed step.
setup_fixture main_failure
AGENT_VERSION="0.3.0-test"
AGENT_ENROLL_MODE=""
AGENT_CONFIG_DIR="$TEST_DIR/config"
mkdir -p "$AGENT_CONFIG_DIR"
AGENT_ENROLL_FENCE="$TEST_DIR/fence"
AGENT_ENROLL_LOCK="$TEST_DIR/install.lock"
(
    run_step() {
        printf '%s\n' "$1" >> "$TEST_DIR/steps.log"
        return 17
    }

    main
) >/dev/null 2>&1 && main_exit_code=0 || main_exit_code=$?

if [[ "$main_exit_code" == "17" ]] &&
   [[ "$(wc -l < "$TEST_DIR/steps.log")" -eq 1 ]]; then
    pass "Main installation stops immediately on failure"
else
    fail "Main installation stops immediately on failure"
fi

# Prompt enrollment refuses an existing Agent before log creation or mutation.
(
    AGENT_ENROLL_MODE="prompt"
    printf 'AGENT_ID=existing\n' > "$AGENT_CONFIG_DIR/agent.conf"
    create_log_directory() { touch "$TEST_DIR/log-created"; }
    if main 2>"$TEST_DIR/preflight-output" ||
       [[ -f "$TEST_DIR/log-created" ]] ||
       ! grep -q 'already has an identity' "$TEST_DIR/preflight-output"; then
        exit 1
    fi
) && pass "Prompt enrollment refuses existing Agent without mutation" ||
    fail "Prompt enrollment refuses existing Agent without mutation"

# Neither a failed send nor a confirmed send with a service error may roll back.
for phase in pending confirmed; do
    (
        TRANSACTION_STARTED=true
        ROLLBACK_ATTEMPTED=false
        AGENT_ENROLL_CONFIRMED=false
        printf '%s fixture\n' "$phase" > "$AGENT_ENROLL_FENCE"
        rollback_agent_transaction() { touch "$TEST_DIR/rolled-back"; }
        rc=0
        run_step "Simulated enrollment or activation failure" failed_step || rc=$?
        [[ "$rc" == 42 && ! -e "$TEST_DIR/rolled-back" ]]
    ) && pass "Installer preserves a $phase enrollment after step failure" ||
        fail "Installer preserves a $phase enrollment after step failure"
done

echo
echo "=== AGENT TRANSACTION UNIT TEST RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"

[[ "$failed" -eq 0 ]]
