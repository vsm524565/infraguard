#!/bin/bash

# InfraGuard
# Agent Package Builder

set -o errexit
set -o nounset
set -o pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

AGENT_VERSION="0.3.0"
PACKAGE_NAME="infraguard-agent-${AGENT_VERSION}.tar.gz"

BUILD_DIR="$PROJECT_ROOT/packaging/build"
PACKAGE_ROOT="$BUILD_DIR/infraguard-agent-${AGENT_VERSION}"
OUTPUT_FILE="$PROJECT_ROOT/packaging/$PACKAGE_NAME"

rm -rf "$BUILD_DIR"
mkdir -p "$PACKAGE_ROOT"

mkdir -p \
    "$PACKAGE_ROOT/agent" \
    "$PACKAGE_ROOT/protocol" \
    "$PACKAGE_ROOT/transport" \
    "$PACKAGE_ROOT/installer"

cp "$PROJECT_ROOT/agent/identity.sh" \
    "$PACKAGE_ROOT/agent/"

cp "$PROJECT_ROOT/agent/heartbeat.sh" \
    "$PACKAGE_ROOT/agent/"

cp "$PROJECT_ROOT/agent/send_heartbeat.sh" \
    "$PACKAGE_ROOT/agent/"

cp "$PROJECT_ROOT/agent/init.sh" \
    "$PACKAGE_ROOT/agent/"

cp "$PROJECT_ROOT/agent/keys.sh" \
    "$PACKAGE_ROOT/agent/"

cp "$PROJECT_ROOT/agent/enrollment.sh" \
    "$PACKAGE_ROOT/agent/"

cp "$PROJECT_ROOT/agent/signing.sh" \
   "$PACKAGE_ROOT/agent/signing.sh"

cp "$PROJECT_ROOT/protocol/messages.sh" \
    "$PACKAGE_ROOT/protocol/"

cp "$PROJECT_ROOT/protocol/json.sh" \
    "$PACKAGE_ROOT/protocol/"

cp "$PROJECT_ROOT/transport/http.sh" \
    "$PACKAGE_ROOT/transport/"

cp "$PROJECT_ROOT/installer/install.sh" \
    "$PACKAGE_ROOT/installer/"

cp "$PROJECT_ROOT/installer/time_sync.sh" \
    "$PACKAGE_ROOT/installer/"

cp "$PROJECT_ROOT/agent/runtime.sh" "$PACKAGE_ROOT/agent/"

printf '%s\n' "$AGENT_VERSION" > "$PACKAGE_ROOT/VERSION"

find "$PACKAGE_ROOT" -type d -exec chmod 755 {} +
find "$PACKAGE_ROOT" -type f -exec chmod 644 {} +
find "$PACKAGE_ROOT" -type f -name '*.sh' -exec chmod 755 {} +

tar \
    -czf "$OUTPUT_FILE" \
    -C "$BUILD_DIR" \
    "infraguard-agent-${AGENT_VERSION}"

rm -rf "$BUILD_DIR"

echo "Agent package created:"
echo "$OUTPUT_FILE"
