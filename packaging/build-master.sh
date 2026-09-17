#!/bin/bash

# InfraGuard
# Master Package Builder

set -o errexit
set -o nounset
set -o pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

MASTER_VERSION="0.3.0"
PACKAGE_NAME="infraguard-master-${MASTER_VERSION}.tar.gz"

BUILD_DIR="$PROJECT_ROOT/packaging/build"
PACKAGE_ROOT="$BUILD_DIR/infraguard-master-${MASTER_VERSION}"
OUTPUT_FILE="$PROJECT_ROOT/packaging/$PACKAGE_NAME"

rm -rf "$BUILD_DIR"

mkdir -p \
    "$PACKAGE_ROOT/master"

cp "$PROJECT_ROOT/master/enrollment.sh" \
    "$PACKAGE_ROOT/master/"

cp "$PROJECT_ROOT/master/registry.sh" \
    "$PACKAGE_ROOT/master/"

cp "$PROJECT_ROOT/master/test_receiver.py" \
    "$PACKAGE_ROOT/master/"

cp "$PROJECT_ROOT/master/verification.sh" \
   "$PACKAGE_ROOT/master/verification.sh"

printf '%s\n' "$MASTER_VERSION" > "$PACKAGE_ROOT/VERSION"

find "$PACKAGE_ROOT" \
    -type d \
    -exec chmod 755 {} +

find "$PACKAGE_ROOT" \
    -type f \
    -exec chmod 644 {} +

find "$PACKAGE_ROOT" \
    -type f \
    -name '*.sh' \
    -exec chmod 755 {} +

find "$PACKAGE_ROOT" \
    -type f \
    -name '*.py' \
    -exec chmod 755 {} +

tar \
    -czf "$OUTPUT_FILE" \
    -C "$BUILD_DIR" \
    "infraguard-master-${MASTER_VERSION}"

rm -rf "$BUILD_DIR"

echo "Master package created:"
echo "$OUTPUT_FILE"
