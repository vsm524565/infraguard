
#!/usr/bin/env bash

# InfraGuard Master package download integrity tests.
# Uses a mocked HTTP download and isolated temporary directories.

set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALLER="$PROJECT_ROOT/master-installer/install.sh"

WORK_DIR="$(mktemp -d)"
trap 'rm -rf -- "$WORK_DIR"' EXIT

definition="$(
    sed -n '/^download_package() {/,/^}/p' "$INSTALLER"
)"

if [[ -z "$definition" ]]; then
    echo "FAIL: download_package() not found." >&2
    exit 1
fi

eval "$definition"

passed=0
failed=0

log_info() { :; }
log_error() { printf 'ERROR: %s\n' "$*" >&2; }

# Simulate curl without making network requests.
curl() {
    local output=""
    local argument

    if [[ "${MOCK_DOWNLOAD_FAILURE:-false}" == "true" ]]; then
        return 22
    fi

    while (( $# > 0 )); do
        argument="$1"
        shift

        if [[ "$argument" == "--output" ]]; then
            output="$1"
            shift
        fi
    done

    [[ -n "$output" ]] || return 1

    cp -- "$MOCK_SOURCE_PACKAGE" "$output"
}

pass() {
    printf 'PASS: %s\n' "$1"
    ((passed += 1))
}

fail() {
    printf 'FAIL: %s\n' "$1" >&2
    ((failed += 1))
}

assert_rejected() {
    local description="$1"

    MASTER_PACKAGE_FILE=""

    if download_package; then
        fail "$description"
    else
        if [[ -z "$MASTER_PACKAGE_FILE" ]]; then
            pass "$description"
        else
            fail "$description — package unexpectedly accepted"
        fi
    fi

    # Remove test-created download workspaces.
    if [[ -n "${TEMP_DIR:-}" && -d "$TEMP_DIR" ]]; then
        rm -rf -- "$TEMP_DIR"
    fi
}

MASTER_PACKAGE_URL="http://mock.local"
PACKAGE_NAME="infraguard-master-0.3.10.tar.gz"

MOCK_SOURCE_PACKAGE="$WORK_DIR/package.tar.gz"
printf 'InfraGuard integrity fixture\n' > "$MOCK_SOURCE_PACKAGE"

EXPECTED_SHA="$(sha256sum "$MOCK_SOURCE_PACKAGE" | awk '{print $1}')"

echo "=== MASTER DOWNLOAD INTEGRITY ==="

# Test 1: Correct SHA-256.
MASTER_PACKAGE_SHA256="$EXPECTED_SHA"
MOCK_DOWNLOAD_FAILURE="false"
MASTER_PACKAGE_FILE=""

if download_package &&
   [[ -f "$MASTER_PACKAGE_FILE" ]] &&
   [[ "$(sha256sum "$MASTER_PACKAGE_FILE" | awk '{print $1}')" == "$EXPECTED_SHA" ]]; then
    pass "Correct SHA-256 accepted"
else
    fail "Correct SHA-256 accepted"
fi

rm -rf -- "$TEMP_DIR"

# Test 2: Incorrect SHA-256.
MASTER_PACKAGE_SHA256="$(printf '0%.0s' {1..64})"
assert_rejected "Incorrect SHA-256 rejected"

# Test 3: Missing SHA-256.
MASTER_PACKAGE_SHA256=""
assert_rejected "Missing SHA-256 rejected"

# Test 4: Malformed SHA-256.
MASTER_PACKAGE_SHA256="not-a-valid-checksum"
assert_rejected "Malformed SHA-256 rejected"

# Test 5: Download failure.
MASTER_PACKAGE_SHA256="$EXPECTED_SHA"
MOCK_DOWNLOAD_FAILURE="true"
assert_rejected "HTTP download failure rejected"

echo
echo "=== RESULTS ==="
printf 'Passed: %s\nFailed: %s\n' "$passed" "$failed"

if (( failed != 0 )); then
    exit 1
fi

echo "MASTER DOWNLOAD INTEGRITY: PASS"
