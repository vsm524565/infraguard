
#!/usr/bin/env bash

# InfraGuard Master Installer — Integration Tests
# Real archive validation, staging, activation and rollback.
# Isolated filesystem; privileged operations and systemd are mocked.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALLER="$ROOT/master-installer/install.sh"

WORK_DIR="$(mktemp -d)"
trap 'chmod -R u+rwX "$WORK_DIR" 2>/dev/null || true; rm -rf -- "$WORK_DIR"' EXIT

# Load only selected production functions; never run installer main().
for function in \
    validate_package \
    prepare_staging_install \
    begin_master_transaction \
    install_package \
    rollback_installation \
    rollback_fresh_master_installation \
    restore_master_service_state \
    rollback_master_transaction \
    remove_config_version \
    save_time_sync_mode \
    create_default_config \
    enable_master_service \
    run_step \
    cleanup
do
    definition="$(
        sed -n "/^${function}() {/,/^}/p" "$INSTALLER"
    )"

    if [[ -z "$definition" ]]; then
        echo "FAIL: Missing function: $function" >&2
        exit 1
    fi

    eval "$definition"
done

passed=0
failed=0

log_info() { :; }
log_step() { :; }
log_error() { printf 'ERROR: %s\n' "$*" >&2; }
report_installation_failure() { :; }

# The post-start stability check is tested on its own in
# test_master_service_activation.sh. Here it only reflects the mocked
# active state, so activation and rollback flows stay the focus.
MASTER_SERVICE_SETTLE_SECONDS=15
INSTALL_LOG="$WORK_DIR/install.log"
verify_master_service_stable() { [[ "$MOCK_ACTIVE" == "true" ]]; }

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

pass() {
    printf 'PASS: %s\n' "$1"
    ((passed += 1))
}

fail() {
    printf 'FAIL: %s\n' "$1" >&2
    ((failed += 1))
}

assert_true() {
    local label="$1"
    shift

    if "$@"; then
        pass "$label"
    else
        fail "$label"
    fi
}

# Never modify system ownership on the laptop.
chown() {
    return 0
}

# External recovery is covered by its dedicated 12-case test suite.
backup_external_runtime() {
    EXTERNAL_BACKUP_DIR="$MASTER_RECOVERY_ROOT/external.test"
    mkdir -p "$EXTERNAL_BACKUP_DIR"
    EXTERNAL_BACKUP_READY="true"
}

restore_external_runtime() {
    ((restore_calls += 1))

    [[ "$MOCK_RESTORE_FAILURE" != "true" ]]
}

# The runtime time-sync and unit installation paths are absolute.
# Their filesystem behavior is covered separately.
install_time_sync_runtime() {
    return 0
}

install_systemd_unit() {
    return 0
}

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
        enable)
            MOCK_ENABLED="true"
            ;;
        disable)
            MOCK_ENABLED="false"
            ;;
        stop)
            MOCK_ACTIVE="false"
            ;;
        start|restart)
            if [[ "$MOCK_FAIL_NEXT_START" == "true" ]]; then
                MOCK_FAIL_NEXT_START="false"
                return 1
            fi
            MOCK_ACTIVE="true"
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

setup_fixture() {
    local name="$1"
    TEST_DIR="$WORK_DIR/$name"

    mkdir -p "$TEST_DIR/download" "$TEST_DIR/config"

    MASTER_VERSION="0.3.0"
    MASTER_USER="$(id -un)"
    MASTER_GROUP="$(id -gn)"

    MASTER_INSTALL_DIR="$TEST_DIR/software"
    MASTER_CONFIG_DIR="$TEST_DIR/config"
    MASTER_STATE_DIR="$TEST_DIR/state"
    MASTER_RECOVERY_ROOT="$TEST_DIR/recovery"

    MASTER_TIME_SYNC_SCRIPT="$TEST_DIR/runtime/time_sync.sh"
    MASTER_TIME_SYNC_UNIT="$TEST_DIR/systemd/time-sync.service"
    MASTER_SYSTEMD_UNIT="$TEST_DIR/systemd/master.service"

    TEMP_DIR="$TEST_DIR/download"
    MASTER_PACKAGE_FILE="$TEMP_DIR/master.tar.gz"

    BACKUP_DIR=""
    BACKUP_STATUS="NOT_CREATED"
    STAGING_DIR=""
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

    MOCK_LOAD_STATE="not-found"
    MOCK_ACTIVE="false"
    MOCK_ENABLED="false"
    MOCK_FAIL_NEXT_START="false"
    MOCK_RESTORE_FAILURE="false"

    restore_calls=0
    : > "$TEST_DIR/systemctl.log"
}

# Generate controlled archives without requiring a published package.
make_package() {
    local mode="${1:-valid}"

    python3 - "$MASTER_PACKAGE_FILE" "$mode" <<'PY'
import io
import sys
import tarfile

destination, mode = sys.argv[1:]
root = "infraguard-master-0.3.0"

def add_file(archive, name, content):
    data = content.encode()
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = 0o644
    archive.addfile(info, io.BytesIO(data))

with tarfile.open(destination, "w:gz") as archive:
    version = "9.9.9\n" if mode == "wrong-version" else "0.3.0\n"
    add_file(archive, f"{root}/VERSION", version)
    add_file(
        archive,
        f"{root}/master/receiver.py",
        "# integration fixture\n"
    )

    if mode == "duplicate":
        add_file(archive, f"{root}/VERSION", "0.3.0\n")

    elif mode == "traversal":
        add_file(archive, f"{root}/../outside.txt", "unsafe\n")

    elif mode == "symlink":
        link = tarfile.TarInfo(f"{root}/unsafe-link")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        archive.addfile(link)
PY
}

prepare_old_install() {
    mkdir -p "$MASTER_INSTALL_DIR"
    printf 'previous\n' > "$MASTER_INSTALL_DIR/version.txt"
    printf 'existing configuration\n' > \
        "$MASTER_CONFIG_DIR/master.conf"

    MOCK_LOAD_STATE="loaded"
    MOCK_ACTIVE="true"
    MOCK_ENABLED="true"
}

echo "=== MASTER INSTALLER INTEGRATION ==="

# 1. Validate and stage a real generated archive.
setup_fixture valid-staging
make_package valid

validate_package
prepare_staging_install

assert_true "Valid archive staged" \
    test -f "$STAGING_DIR/master/receiver.py"

assert_true "Staged version matches" \
    grep -Fxq 0.3.0 "$STAGING_DIR/VERSION"

# 2. Reject unsafe archives before extraction.
for mode in traversal symlink duplicate; do
    setup_fixture "invalid-$mode"
    make_package "$mode"

    if validate_package; then
        fail "Unsafe archive accepted: $mode"
    else
        pass "Unsafe archive rejected: $mode"
    fi
done

# 3. Reject mismatched VERSION during staging.
setup_fixture wrong-version
make_package wrong-version

if validate_package && prepare_staging_install; then
    fail "Incorrect package version accepted"
else
    pass "Incorrect package version rejected"
fi

# 4. Fresh installation: validation through activation.
setup_fixture fresh-install
make_package valid

run_step "Validate" validate_package
run_step "Prepare transaction" begin_master_transaction
run_step "Install software" install_package
run_step "Create config" create_default_config
run_step "Activate service" enable_master_service

assert_true "Fresh Master software activated" \
    test -f "$MASTER_INSTALL_DIR/master/receiver.py"

assert_true "Fresh Master configuration created" \
    test -f "$MASTER_CONFIG_DIR/master.conf"

assert_true "Fresh Master service active" \
    test "$MOCK_ACTIVE:$MOCK_ENABLED" = true:true

INSTALL_RESULT="SUCCESS"
cleanup

# 5. Successful upgrade retains backup until completion.
setup_fixture successful-upgrade
prepare_old_install
make_package valid

validate_package
begin_master_transaction
install_package

assert_true "Previous software backed up" \
    test -f "$BACKUP_DIR/version.txt"

assert_true "Replacement software activated" \
    test -f "$MASTER_INSTALL_DIR/master/receiver.py"

enable_master_service
INSTALL_RESULT="SUCCESS"
cleanup

assert_true "Successful upgrade backup removed" \
    test ! -e "$MASTER_INSTALL_DIR.backup.$$"

# 6. Failed upgrade activation triggers full rollback.
setup_fixture failed-upgrade
prepare_old_install
make_package valid

validate_package
begin_master_transaction
install_package

MOCK_FAIL_NEXT_START="true"

if run_step "Activate Master" enable_master_service; then
    fail "Failed service activation accepted"
else
    pass "Failed service activation detected"
fi

assert_true "Previous software restored after failure" \
    grep -Fxq previous "$MASTER_INSTALL_DIR/version.txt"

assert_true "Previous Master service restored" \
    test "$MOCK_ACTIVE:$MOCK_ENABLED" = true:true

assert_true "Coordinated rollback completed" \
    test "$ROLLBACK_SUCCEEDED" = true

# 7. Fresh installation failure removes introduced runtime.
setup_fixture failed-fresh
make_package valid

validate_package
begin_master_transaction
install_package
create_default_config

MOCK_FAIL_NEXT_START="true"

if run_step "Activate fresh Master" enable_master_service; then
    fail "Failed fresh activation accepted"
else
    pass "Failed fresh activation detected"
fi

assert_true "Failed fresh software removed" \
    test ! -e "$MASTER_INSTALL_DIR"

assert_true "Failed fresh config removed" \
    test ! -e "$MASTER_CONFIG_DIR/master.conf"

assert_true "Failed fresh service inactive" \
    test "$MOCK_ACTIVE:$MOCK_ENABLED" = false:false

# 8. Existing staging destination must not be overwritten.
setup_fixture staging-collision
make_package valid

collision="$MASTER_INSTALL_DIR.new.$$"
mkdir -p "$collision"
printf 'preserve\n' > "$collision/sentinel"

if prepare_staging_install; then
    fail "Existing staging destination accepted"
else
    pass "Existing staging destination rejected"
fi

assert_true "Staging collision preserved existing data" \
    grep -Fxq preserve "$collision/sentinel"

echo
echo "=== INTEGRATION RESULTS ==="
printf 'Passed: %s\nFailed: %s\n' "$passed" "$failed"

if (( failed != 0 )); then
    exit 1
fi

echo "MASTER INSTALLER INTEGRATION: PASS"
