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
DIST_DIR="$PROJECT_ROOT/packaging/dist-master"

rm -rf "$BUILD_DIR"
mkdir -p "$PACKAGE_ROOT/master" \
    "$PACKAGE_ROOT/installer" \
    "$DIST_DIR"

MASTER_FILES=(
    "enrollment.sh"
    "registry.sh"
    "test_receiver.py"
    "verification.sh"
    "liveness.sh"
    "fleet_liveness.sh"
    "events.sh"
)

for file in "${MASTER_FILES[@]}"; do
    cp "$PROJECT_ROOT/master/$file" \
       "$PACKAGE_ROOT/master/"
done

cp "$PROJECT_ROOT/master-installer/install.sh" \
   "$PACKAGE_ROOT/installer/install.sh"

cp "$PROJECT_ROOT/master-installer/time_sync.sh" \
   "$PACKAGE_ROOT/installer/time_sync.sh"

printf '%s\n' "$MASTER_VERSION" > "$PACKAGE_ROOT/VERSION"

find "$PACKAGE_ROOT" -type d -exec chmod 755 {} +
find "$PACKAGE_ROOT" -type f -exec chmod 644 {} +
find "$PACKAGE_ROOT" -type f -name '*.sh' -exec chmod 755 {} +
find "$PACKAGE_ROOT" -type f -name '*.py' -exec chmod 755 {} +

rm -f "$OUTPUT_FILE"

tar \
    -czf "$OUTPUT_FILE" \
    -C "$BUILD_DIR" \
    "infraguard-master-${MASTER_VERSION}"

if ! tar -tzf "$OUTPUT_FILE" >/dev/null 2>&1; then
    echo "ERROR: Master package validation failed." >&2
    exit 1
fi

if ! tar -tzf "$OUTPUT_FILE" |
    grep -Fx "infraguard-master-${MASTER_VERSION}/VERSION" >/dev/null
then
    echo "ERROR: Master package structure validation failed." >&2
    exit 1
fi

cp "$OUTPUT_FILE" "$DIST_DIR/$PACKAGE_NAME"
cp "$PROJECT_ROOT/packaging/install-master.sh" "$DIST_DIR/install-master.sh"
chmod 755 "$DIST_DIR/install-master.sh"

rm -rf "$BUILD_DIR"

echo
echo "Master package created:"
echo "$OUTPUT_FILE"
echo
echo "Master package published:"
echo "$DIST_DIR/$PACKAGE_NAME"
