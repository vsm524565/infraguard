#!/usr/bin/env bash

# InfraGuard
# Agent Installer Endpoint Normalization Tests

set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALLER="$PROJECT_ROOT/installer/install.sh"

eval "$(
    sed -n '/^normalize_master_endpoint() {/,/^}/p' "$INSTALLER"
)"

passed=0
failed=0

test_endpoint() {
    local input="$1"
    local expected="$2"
    local actual

    if actual="$(normalize_master_endpoint "$input" 2>/dev/null)" &&
       [[ "$actual" == "$expected" ]]; then
        echo "PASS: $input"
        ((passed += 1))
    else
        echo "FAIL: $input"
        ((failed += 1))
    fi
}

test_rejection() {
    local input="$1"

    if normalize_master_endpoint "$input" >/dev/null 2>&1; then
        echo "FAIL: Accepted invalid endpoint: $input"
        ((failed += 1))
    else
        echo "PASS: Rejected invalid endpoint: $input"
        ((passed += 1))
    fi
}

echo "=== VALID ENDPOINTS ==="

test_endpoint "http://192.168.56.105:8080" \
    "http://192.168.56.105:8080/api/v1/messages"

test_endpoint "http://192.168.56.105:8080/" \
    "http://192.168.56.105:8080/api/v1/messages"

test_endpoint "http://192.168.56.105:8080/api/v1/messages" \
    "http://192.168.56.105:8080/api/v1/messages"

test_endpoint "https://master.example.com/api/v1/messages/" \
    "https://master.example.com/api/v1/messages"

echo "=== INVALID ENDPOINTS ==="

test_rejection ""
test_rejection "192.168.56.105:8080"
test_rejection "ftp://master.example.com"
test_rejection "http://"
test_rejection "http://master.example.com/wrong-path"
test_rejection "http://master.example.com/api/v1/messages?token=123"
test_rejection "http://user@master.example.com"
test_rejection "http://master.example.com:8080/other"

echo "=== RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"

[[ "$failed" -eq 0 ]]