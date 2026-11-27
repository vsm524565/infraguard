
#!/usr/bin/env bash

# InfraGuard Master installer transaction lifecycle tests.
# Production functions are loaded without executing the installer.
# All filesystem operations are isolated and systemctl is mocked.

set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALLER="$PROJECT_ROOT/master-installer/install.sh"

WORK_DIR="$(mktemp -d)"
trap 'rm -rf -- "$WORK_DIR"' EXIT

for function in \
    begin_master_transaction \
    rollback_installation \
    rollback_fresh_master_installation \
    restore_master_service_state \
    rollback_master_transaction \
    run_step \
    cleanup
do
    definition="$(
        sed -n "/^${function}() {/,/^}/p" "$INSTALLER"
    )"

    if [[ -z "$definition" ]]; then
        echo "FAIL: Missing production function: $function" >&2
        exit 1
    fi

    eval "$definition"
done

passed=0
failed=0

log_info() { :; }
log_error() { :; }
log_step() { :; }
report_installation_failure() { :; }

# The fleet liveness timer has its own unit-aware tests in
# test_master_liveness_timer.sh. This systemctl mock tracks one unit
# only, so the timer steps are replaced with no-ops here.
stop_liveness_timer() { :; }
restore_liveness_timer_state() { :; }
# The alerting timer (Master 0.4.0) follows the same pattern; its
# functions are exercised in test_master_alerting_install.sh.
stop_alerts_timer() { :; }
restore_alerts_timer_state() { :; }
# The operator API service (Master 0.4.5) too: its functions are
# exercised in test_master_operator_install.sh.
stop_operator_service() { :; }
restore_operator_service_state() { :; }

# Mock recovery functions already covered by dedicated suites.
backup_external_runtime() {
    EXTERNAL_BACKUP_READY="true"
    EXTERNAL_BACKUP_DIR="$TEST_DIR/recovery"
    mkdir -p "$EXTERNAL_BACKUP_DIR"
    return 0
}

restore_external_runtime() {
    ((restore_calls += 1))

    if [[ "$MOCK_RESTORE_FAILURE" == "true" ]]; then
        return 1
    fi

    return 0
}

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
                printf 'enabled\n'
                return 0
            fi
            printf 'disabled\n'
            return 1
            ;;
        stop)
            MOCK_ACTIVE="false"
            ;;
        start|restart)
            ((restart_calls += 1))
            MOCK_ACTIVE="true"
            ;;
        enable)
            MOCK_ENABLED="true"
            ;;
        disable)
            # A unit that was never installed cannot be disabled.
            [[ "${MOCK_DISABLE_FAILS:-false}" == "true" ]] && return 1
            MOCK_ENABLED="false"
            ;;
        daemon-reload)
            return 0
            ;;
        *)
            printf 'Unexpected systemctl call: %s\n' "$*" >&2
            return 1
            ;;
    esac
}

pass() {
    printf 'PASS: %s\n' "$1"
    ((passed += 1))
}

fail() {
    printf 'FAIL: %s\n' "$1" >&2
    ((failed += 1))
}

assert_true() {
    local description="$1"
    shift

    if "$@"; then
        pass "$description"
    else
        fail "$description"
    fi
}

# Reset all transaction state for an independent scenario.
setup_fixture() {
    TEST_DIR="$WORK_DIR/$1"
    mkdir -p "$TEST_DIR"

    MASTER_INSTALL_DIR="$TEST_DIR/master"
    MASTER_CONFIG_DIR="$TEST_DIR/config"
    MASTER_RECOVERY_ROOT="$TEST_DIR/installer-recovery/recovery"
    MASTER_TIME_SYNC_SCRIPT="$TEST_DIR/runtime/time_sync.sh"
    MASTER_TIME_SYNC_UNIT="$TEST_DIR/systemd/time-sync.service"
    MASTER_SYSTEMD_UNIT="$TEST_DIR/systemd/master.service"

    mkdir -p "$MASTER_CONFIG_DIR"

    BACKUP_DIR=""
    BACKUP_STATUS="NOT_CREATED"
    STAGING_DIR=""
    TEMP_DIR=""
    EXTERNAL_BACKUP_DIR=""
    EXTERNAL_BACKUP_READY="false"

    TRANSACTION_STARTED="false"
    ROLLBACK_ATTEMPTED="false"
    ROLLBACK_SUCCEEDED="false"
    INSTALL_RESULT="FAILED"
    CURRENT_STEP=""

    MASTER_SOFTWARE_WAS_PRESENT="unknown"
    MASTER_SERVICE_WAS_INSTALLED="unknown"
    MASTER_SERVICE_WAS_ACTIVE="unknown"
    MASTER_SERVICE_WAS_ENABLED="unknown"
    MASTER_CONFIG_WAS_PRESENT="unknown"

    MOCK_LOAD_STATE="loaded"
    MOCK_ACTIVE="true"
    MOCK_ENABLED="true"
    MOCK_RESTORE_FAILURE="false"

    restart_calls=0
    restore_calls=0

    : > "$TEST_DIR/systemctl.log"
}

prepare_existing_install() {
    mkdir -p "$MASTER_INSTALL_DIR"
    printf 'previous\n' > "$MASTER_INSTALL_DIR/version.txt"
    printf 'original config\n' > "$MASTER_CONFIG_DIR/master.conf"
}

simulate_upgrade() {
    BACKUP_DIR="$MASTER_INSTALL_DIR.backup.$$"

    mv -- "$MASTER_INSTALL_DIR" "$BACKUP_DIR"
    BACKUP_STATUS="CREATED"

    mkdir -p "$MASTER_INSTALL_DIR"
    printf 'replacement\n' > "$MASTER_INSTALL_DIR/version.txt"
}

failed_step() {
    return 37
}

echo "=== MASTER TRANSACTION LIFECYCLE ==="

# 1. Existing service and installation state.
setup_fixture existing-active
prepare_existing_install

begin_master_transaction

assert_true \
    "Existing Master transaction initialized" \
    test "$TRANSACTION_STARTED" = true

assert_true \
    "Original active and enabled state captured" \
    test "$MASTER_SERVICE_WAS_ACTIVE:$MASTER_SERVICE_WAS_ENABLED" = true:true

assert_true \
    "Existing configuration recorded" \
    test "$MASTER_CONFIG_WAS_PRESENT" = true

# 2. Inactive/disabled service.
setup_fixture existing-inactive
prepare_existing_install
MOCK_ACTIVE="false"
MOCK_ENABLED="false"

begin_master_transaction

assert_true \
    "Inactive and disabled state captured" \
    test "$MASTER_SERVICE_WAS_ACTIVE:$MASTER_SERVICE_WAS_ENABLED" = false:false

# 3. Fresh-install state.
setup_fixture fresh
MOCK_LOAD_STATE="not-found"
MOCK_ACTIVE="false"
MOCK_ENABLED="false"

begin_master_transaction

assert_true \
    "Fresh installation and absent unit detected" \
    test "$MASTER_SOFTWARE_WAS_PRESENT:$MASTER_SERVICE_WAS_INSTALLED" = false:false

# 4. Restore a previous version and service.
setup_fixture upgrade-recovery
prepare_existing_install
begin_master_transaction
simulate_upgrade

rollback_master_transaction

assert_true \
    "Previous Master software restored" \
    grep -Fxq previous "$MASTER_INSTALL_DIR/version.txt"

assert_true \
    "Original service running after rollback" \
    test "$MOCK_ACTIVE:$MOCK_ENABLED" = true:true

assert_true \
    "Rollback marked successful" \
    test "$ROLLBACK_SUCCEEDED" = true

# 5. Preserve an existing installation when activation never began.
setup_fixture pre-activation
prepare_existing_install
begin_master_transaction

rollback_master_transaction

assert_true \
    "Unmodified existing installation preserved" \
    grep -Fxq previous "$MASTER_INSTALL_DIR/version.txt"

assert_true \
    "No software backup falsely reported" \
    test "$BACKUP_STATUS" = NOT_CREATED

# 6. Fresh installation rollback removes new software/configuration.
setup_fixture fresh-recovery
MOCK_LOAD_STATE="not-found"
MOCK_ACTIVE="false"
MOCK_ENABLED="false"
begin_master_transaction

mkdir -p "$MASTER_INSTALL_DIR"
printf 'new\n' > "$MASTER_INSTALL_DIR/version.txt"
printf 'generated\n' > "$MASTER_CONFIG_DIR/master.conf"

rollback_master_transaction

assert_true \
    "Failed fresh software removed" \
    test ! -e "$MASTER_INSTALL_DIR"

assert_true \
    "Failed fresh configuration removed" \
    test ! -e "$MASTER_CONFIG_DIR/master.conf"

assert_true \
    "Fresh service remains inactive and disabled" \
    test "$MOCK_ACTIVE:$MOCK_ENABLED" = false:false

# 6b. A fresh installation that fails before the unit step (Master
#     0.4.2, reference build D-M6-2): systemctl cannot disable a unit
#     that does not exist, which is not a failed rollback.
setup_fixture fresh-early-failure
MOCK_LOAD_STATE="not-found"
MOCK_ACTIVE="false"
MOCK_ENABLED="false"
begin_master_transaction
mkdir -p "$MASTER_INSTALL_DIR"
MOCK_DISABLE_FAILS="true"

if rollback_master_transaction && [[ "$ROLLBACK_SUCCEEDED" == "true" ]]; then
    pass "Early fresh failure: rollback complete although the unit never existed"
else
    fail "Early fresh failure: rollback complete although the unit never existed"
fi

setup_fixture fresh-early-failure-unit
MOCK_LOAD_STATE="not-found"
MOCK_ACTIVE="false"
MOCK_ENABLED="false"
begin_master_transaction
mkdir -p "$(dirname "$MASTER_SYSTEMD_UNIT")"
printf 'unit\n' > "$MASTER_SYSTEMD_UNIT"

if ! rollback_master_transaction 2>/dev/null; then
    pass "A unit that exists but cannot be disabled is still a failed rollback"
else
    fail "A unit that exists but cannot be disabled is still a failed rollback"
fi
MOCK_DISABLE_FAILS="false"

# 7. A failed installation step triggers rollback once.
setup_fixture automatic
prepare_existing_install
begin_master_transaction
simulate_upgrade

if run_step "Simulated activation failure" failed_step; then
    fail "Installation failure was incorrectly accepted"
else
    rc=$?
    assert_true \
        "Original installer exit code preserved" \
        test "$rc" -eq 37
fi

assert_true \
    "Automatic rollback completed" \
    test "$ROLLBACK_SUCCEEDED" = true

assert_true \
    "External runtime restored once" \
    test "$restore_calls" -eq 1

# 8. Failed recovery must not restart the previous service.
setup_fixture incomplete
prepare_existing_install
begin_master_transaction
simulate_upgrade
MOCK_RESTORE_FAILURE="true"

if rollback_master_transaction; then
    fail "Incomplete recovery incorrectly reported success"
else
    pass "Incomplete recovery correctly rejected"
fi

assert_true \
    "Previous service not restarted after recovery failure" \
    test "$restart_calls" -eq 0

assert_true \
    "Rollback success flag remains false" \
    test "$ROLLBACK_SUCCEEDED" = false

# 9. Successful cleanup removes only transaction-owned backups.
setup_fixture cleanup-success
BACKUP_DIR="$MASTER_INSTALL_DIR.backup.$$"
EXTERNAL_BACKUP_DIR="$MASTER_RECOVERY_ROOT/external.test"
EXTERNAL_BACKUP_READY="true"
INSTALL_RESULT="SUCCESS"

mkdir -p "$BACKUP_DIR" "$EXTERNAL_BACKUP_DIR"

cleanup

assert_true \
    "Completed software backup removed" \
    test ! -e "$BACKUP_DIR"

assert_true \
    "Completed recovery snapshot removed" \
    test ! -e "$EXTERNAL_BACKUP_DIR"

# 10. Failed cleanup preserves recovery evidence.
setup_fixture cleanup-failure
BACKUP_DIR="$MASTER_INSTALL_DIR.backup.$$"
EXTERNAL_BACKUP_DIR="$MASTER_RECOVERY_ROOT/external.test"
EXTERNAL_BACKUP_READY="true"

mkdir -p "$BACKUP_DIR" "$EXTERNAL_BACKUP_DIR"

cleanup

assert_true \
    "Failed installation software backup preserved" \
    test -d "$BACKUP_DIR"

assert_true \
    "Failed installation recovery snapshot preserved" \
    test -d "$EXTERNAL_BACKUP_DIR"

echo
echo "=== RESULTS ==="
printf 'Passed: %s\nFailed: %s\n' "$passed" "$failed"

if (( failed != 0 )); then
    exit 1
fi

echo "MASTER TRANSACTION TESTS: PASS"
