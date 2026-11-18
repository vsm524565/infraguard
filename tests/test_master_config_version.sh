#!/usr/bin/env bash

# InfraGuard — master.conf no longer carries a MASTER_VERSION that goes
# stale after upgrades (finding 21). The real installer functions run
# against a temporary configuration directory.

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf -- "$WORK"' EXIT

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

eval "$(sed -n '/^remove_config_version() {/,/^}/p; /^save_time_sync_mode() {/,/^}/p; /^create_default_config() {/,/^}/p' \
    "$ROOT/master-installer/install.sh")"

log_info() { printf '%s\n' "$1" >> "$WORK/install.log"; }
log_error() { printf '%s\n' "$1" >> "$WORK/install.err"; }
chown() { :; }

MASTER_CONFIG_DIR="$WORK/etc"
MASTER_INSTALL_DIR="/usr/local/lib/infraguard-master"
MASTER_STATE_DIR="/var/lib/infraguard-master"
MASTER_USER="infraguard-master"
MASTER_GROUP="infraguard-master"
MASTER_VERSION="0.3.8"
CONFIG="$MASTER_CONFIG_DIR/master.conf"
mkdir -p "$MASTER_CONFIG_DIR"

echo "=== MASTER CONFIG VERSION ==="

# 1 — Fresh install: no MASTER_VERSION line, the real settings written.
if create_default_config &&
   ! grep -q 'MASTER_VERSION' "$CONFIG" &&
   [[ "$(cat "$CONFIG")" == $'MASTER_BIND_ADDRESS=0.0.0.0\nMASTER_PORT=8080\nMASTER_STATE_DIR=/var/lib/infraguard-master' ]] &&
   [[ "$(stat -c %a "$CONFIG")" == "640" ]]; then
    pass "Fresh install writes no MASTER_VERSION"
else
    fail "Fresh install writes no MASTER_VERSION"
    cat "$CONFIG"
fi

# 2 — Upgrade: the stale line goes, everything else stays as it was.
printf '%s\n' \
    'MASTER_VERSION=0.3.0' \
    '# admin note' \
    'MASTER_BIND_ADDRESS=192.168.56.105' \
    'MASTER_VERSIONING=keep' \
    'MASTER_PORT=9090' \
    'MASTER_STATE_DIR=/var/lib/infraguard-master' > "$CONFIG"
chmod 0600 "$CONFIG"
: > "$WORK/install.log"

if create_default_config &&
   [[ "$(cat "$CONFIG")" == $'# admin note\nMASTER_BIND_ADDRESS=192.168.56.105\nMASTER_VERSIONING=keep\nMASTER_PORT=9090\nMASTER_STATE_DIR=/var/lib/infraguard-master' ]] &&
   [[ "$(stat -c %a "$CONFIG")" == "600" ]] &&
   grep -q 'Removed unused MASTER_VERSION from master.conf' "$WORK/install.log"; then
    pass "Upgrade removes the stale MASTER_VERSION and keeps the rest, mode included"
else
    fail "Upgrade removes the stale MASTER_VERSION and keeps the rest, mode included"
    cat "$CONFIG" "$WORK/install.log"
fi

# 3 — Already clean: the file is not rewritten and nothing is logged.
before="$(stat -c %Y.%i "$CONFIG")"
sleep 1
: > "$WORK/install.log"

if create_default_config &&
   [[ "$(stat -c %Y.%i "$CONFIG")" == "$before" ]] &&
   ! grep -q 'Removed' "$WORK/install.log"; then
    pass "A clean configuration is left untouched"
else
    fail "A clean configuration is left untouched"
fi

# 4 — A file holding only the stale line ends up empty, not failed.
printf 'MASTER_VERSION=0.3.0\n' > "$CONFIG"

if create_default_config && [[ ! -s "$CONFIG" ]]; then
    pass "A file with only MASTER_VERSION is emptied without error"
else
    fail "A file with only MASTER_VERSION is emptied without error"
fi

# 5 — A symlinked configuration is still refused, target untouched.
printf 'MASTER_VERSION=0.3.0\n' > "$WORK/target"
rm -f "$CONFIG"
ln -s "$WORK/target" "$CONFIG"

if ! create_default_config 2>/dev/null &&
   [[ "$(cat "$WORK/target")" == "MASTER_VERSION=0.3.0" ]]; then
    pass "Symlinked master.conf is refused and its target unchanged"
else
    fail "Symlinked master.conf is refused and its target unchanged"
fi

echo
echo "=== RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"

if (( failed != 0 )); then
    exit 1
fi

echo "MASTER CONFIG VERSION: PASS"
