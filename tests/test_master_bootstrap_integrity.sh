
#!/usr/bin/env bash

# InfraGuard Master bootstrap checksum integrity tests.
# Exercises the actual launcher in an isolated environment.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LAUNCHER="$ROOT/packaging/install-master.sh"
# The package directory the launcher expects is named after its own
# MASTER_VERSION; read it instead of repeating a release number here.
VERSION="$(sed -n 's/^MASTER_VERSION="\([0-9][0-9.]*\)"$/\1/p' "$LAUNCHER")"
if [[ ! "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo "FAIL: cannot read MASTER_VERSION from $LAUNCHER" >&2
    exit 1
fi

WORK="$(mktemp -d)"
trap 'rm -rf -- "$WORK"' EXIT

mkdir -p "$WORK/bin"
# Prepare an isolated launcher copy without the production root guard.
# The original launcher remains unchanged.
TEST_LAUNCHER="$WORK/install-master-test.sh"

python3 - "$LAUNCHER" "$TEST_LAUNCHER" <<'PY'
import pathlib
import sys

source = pathlib.Path(sys.argv[1]).read_text()

guard = '''if [[ "$EUID" -ne 0 ]]; then
    echo "ERROR: Run this bootstrap as root." >&2
    exit 1
fi'''

if source.count(guard) != 1:
    raise SystemExit("Expected exactly one bootstrap root guard.")

source = source.replace(guard, ': # Root check bypassed only in isolated test copy.')

pathlib.Path(sys.argv[2]).write_text(source)
PY

chmod +x "$TEST_LAUNCHER"
# Mock curl to use a local archive instead of HTTP.
cat > "$WORK/bin/curl" <<'MOCK'
#!/usr/bin/env bash
set -euo pipefail

if [[ "${MOCK_HTTP_FAIL:-0}" == "1" ]]; then
    exit 22
fi

output=""

while (( $# > 0 )); do
    case "$1" in
        --output)
            output="$2"
            shift 2
            ;;
        *)
            shift
            ;;
    esac
done

[[ -n "$output" ]] || exit 1
cp -- "$MOCK_ARCHIVE" "$output"
MOCK

chmod +x "$WORK/bin/curl"

# Construct a harmless installer fixture.
mkdir -p "$WORK/payload/infraguard-master-$VERSION/installer"

cat > "$WORK/payload/infraguard-master-$VERSION/installer/install.sh" <<'MOCK'
#!/usr/bin/env bash
printf 'EXECUTED\n' >> "$MOCK_EXECUTION_LOG"
printf '%s\n' "$MASTER_PACKAGE_SHA256" > "$MOCK_RECEIVED_SHA"
printf '%s\n' "$@" > "$MOCK_RECEIVED_ARGS"
MOCK

chmod +x "$WORK/payload/infraguard-master-$VERSION/installer/install.sh"

MOCK_ARCHIVE="$WORK/package.tar.gz"
export MOCK_ARCHIVE

tar -czf "$MOCK_ARCHIVE" \
    -C "$WORK/payload" \
    infraguard-master-$VERSION

EXPECTED_SHA="$(sha256sum "$MOCK_ARCHIVE" | awk '{print $1}')"

export MOCK_EXECUTION_LOG="$WORK/executed.log"
export MOCK_RECEIVED_SHA="$WORK/received-sha.txt"
export MOCK_RECEIVED_ARGS="$WORK/received-args.txt"

export MASTER_PACKAGE_URL="http://mock.local"
export PATH="$WORK/bin:$PATH"

passed=0
failed=0

pass() {
    echo "PASS: $1"
    passed=$((passed + 1))
}

fail() {
    echo "FAIL: $1"
    failed=$((failed + 1))
}

run_case() {
    local description="$1"
    local expected="$2"
    shift 2

    rm -f "$MOCK_EXECUTION_LOG" "$MOCK_RECEIVED_SHA" "$MOCK_RECEIVED_ARGS"

    if bash "$TEST_LAUNCHER" "$@" > "$WORK/output.log" 2>&1; then
        result="success"
    else
        result="failure"
    fi

    if [[ "$result" == "$expected" ]]; then
        if [[ "$expected" == "failure" && -e "$MOCK_EXECUTION_LOG" ]]; then
            fail "$description — installer executed unexpectedly"
        else
            pass "$description"
        fi
    else
        fail "$description"
        cat "$WORK/output.log"
    fi
}

echo "=== MASTER BOOTSTRAP INTEGRITY ==="

export MOCK_HTTP_FAIL=0

# Valid checksum must execute installer and forward the hash.
export MASTER_PACKAGE_SHA256="$EXPECTED_SHA"
run_case "Correct checksum accepted" success

if [[ -f "$MOCK_EXECUTION_LOG" ]] &&
   [[ "$(cat "$MOCK_RECEIVED_SHA")" == "$EXPECTED_SHA" ]]; then
    pass "Trusted checksum forwarded to installer"
else
    fail "Trusted checksum forwarded to installer"
fi

# Options reach the installer unchanged (it parses them strictly), only
# after the checksum was verified.
run_case "Correct checksum accepted with installer options" success \
    --with-panel --panel-origin "https://p.example.com:8443" "two words"
if [[ "$(cat "$MOCK_RECEIVED_ARGS")" == $'--with-panel\n--panel-origin\nhttps://p.example.com:8443\ntwo words' ]]; then
    pass "Installer options forwarded unchanged"
else
    fail "Installer options forwarded unchanged: $(cat "$MOCK_RECEIVED_ARGS")"
fi

export MASTER_PACKAGE_SHA256="$(printf '0%.0s' {1..64})"
run_case "Incorrect checksum rejected even with installer options" failure --with-panel
export MASTER_PACKAGE_SHA256="$EXPECTED_SHA"

# All invalid cases must fail before installer execution.
export MASTER_PACKAGE_SHA256=""
run_case "Missing checksum rejected" failure

export MASTER_PACKAGE_SHA256="invalid"
run_case "Malformed checksum rejected" failure

export MASTER_PACKAGE_SHA256="$(printf '0%.0s' {1..64})"
run_case "Incorrect checksum rejected" failure

export MASTER_PACKAGE_SHA256="$EXPECTED_SHA"
export MOCK_HTTP_FAIL=1
run_case "HTTP download failure rejected" failure

echo
echo "=== RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"

if (( failed != 0 )); then
    exit 1
fi

echo "MASTER BOOTSTRAP INTEGRITY: PASS"
