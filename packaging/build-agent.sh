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
DIST_DIR="$PROJECT_ROOT/packaging/dist"

rm -rf "$BUILD_DIR"
mkdir -p "$PACKAGE_ROOT" "$DIST_DIR"

mkdir -p \
    "$PACKAGE_ROOT/agent" \
    "$PACKAGE_ROOT/protocol" \
    "$PACKAGE_ROOT/transport" \
    "$PACKAGE_ROOT/installer"

cp "$PROJECT_ROOT/agent/identity.sh" "$PACKAGE_ROOT/agent/"
cp "$PROJECT_ROOT/agent/heartbeat.sh" "$PACKAGE_ROOT/agent/"
cp "$PROJECT_ROOT/agent/send_heartbeat.sh" "$PACKAGE_ROOT/agent/"
cp "$PROJECT_ROOT/agent/init.sh" "$PACKAGE_ROOT/agent/"
cp "$PROJECT_ROOT/agent/keys.sh" "$PACKAGE_ROOT/agent/"
cp "$PROJECT_ROOT/agent/enrollment.sh" "$PACKAGE_ROOT/agent/"
cp "$PROJECT_ROOT/agent/signing.sh" "$PACKAGE_ROOT/agent/signing.sh"
cp "$PROJECT_ROOT/agent/runtime.sh" "$PACKAGE_ROOT/agent/"

cp "$PROJECT_ROOT/protocol/messages.sh" "$PACKAGE_ROOT/protocol/"
cp "$PROJECT_ROOT/protocol/json.sh" "$PACKAGE_ROOT/protocol/"
cp "$PROJECT_ROOT/transport/http.sh" "$PACKAGE_ROOT/transport/"

cp "$PROJECT_ROOT/installer/install.sh" "$PACKAGE_ROOT/installer/"
cp "$PROJECT_ROOT/installer/time_sync.sh" "$PACKAGE_ROOT/installer/"

printf '%s\n' "$AGENT_VERSION" > "$PACKAGE_ROOT/VERSION"

find "$PACKAGE_ROOT" -type d -exec chmod 755 {} +
find "$PACKAGE_ROOT" -type f -exec chmod 644 {} +
find "$PACKAGE_ROOT" -type f -name '*.sh' -exec chmod 755 {} +

rm -f "$OUTPUT_FILE"

tar \
    -czf "$OUTPUT_FILE" \
    -C "$BUILD_DIR" \
    "infraguard-agent-${AGENT_VERSION}"

if ! tar -tzf "$OUTPUT_FILE" >/dev/null 2>&1; then
    echo "ERROR: Agent package validation failed." >&2
    exit 1
fi

if ! tar -tzf "$OUTPUT_FILE" |
    grep -Fx "infraguard-agent-${AGENT_VERSION}/VERSION" >/dev/null
then
    echo "ERROR: Agent package structure validation failed." >&2
    exit 1
fi

cp "$OUTPUT_FILE" "$DIST_DIR/$PACKAGE_NAME"
cp "$PROJECT_ROOT/packaging/install-agent.sh" "$DIST_DIR/install-agent.sh"
chmod 755 "$DIST_DIR/install-agent.sh"

rm -rf "$BUILD_DIR"

echo
echo "Agent package created:"
echo "$OUTPUT_FILE"
echo
echo "Agent package published:"
echo "$DIST_DIR/$PACKAGE_NAME"
