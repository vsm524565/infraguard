#!/bin/bash

# InfraGuard
# Master Package Builder

set -o errexit
set -o nounset
set -o pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

MASTER_VERSION="0.3.5"
PACKAGE_NAME="infraguard-master-${MASTER_VERSION}.tar.gz"

BUILD_DIR="$PROJECT_ROOT/packaging/build"
PACKAGE_ROOT="$BUILD_DIR/infraguard-master-${MASTER_VERSION}"
OUTPUT_FILE="$PROJECT_ROOT/packaging/$PACKAGE_NAME"
DIST_DIR="$PROJECT_ROOT/packaging/dist-master"
MANIFEST_FILE="$PROJECT_ROOT/packaging/manifests/master.files"

rm -rf "$BUILD_DIR"
mkdir -p "$PACKAGE_ROOT" "$DIST_DIR"

if [[ ! -f "$MANIFEST_FILE" ]]; then
    echo "ERROR: Master package manifest not found: $MANIFEST_FILE" >&2
    exit 1
fi

while IFS= read -r manifest_line; do

    [[ -z "$manifest_line" ]] && continue
    [[ "$manifest_line" == \#* ]] && continue

    if [[ "$manifest_line" == *" -> "* ]]; then
        source_file="${manifest_line%% -> *}"
        destination_file="${manifest_line#* -> }"
    else
        source_file="$manifest_line"
        destination_file="$manifest_line"
    fi

    source_path="$PROJECT_ROOT/$source_file"
    destination_path="$PACKAGE_ROOT/$destination_file"

    if [[ ! -f "$source_path" ]]; then
        echo "ERROR: Manifest source file does not exist: $source_file" >&2
        exit 1
    fi

    mkdir -p "$(dirname "$destination_path")"

    cp "$source_path" "$destination_path"

done < "$MANIFEST_FILE"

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

while IFS= read -r manifest_line; do

    [[ -z "$manifest_line" ]] && continue
    [[ "$manifest_line" == \#* ]] && continue

    if [[ "$manifest_line" == *" -> "* ]]; then
        destination_file="${manifest_line#* -> }"
    else
        destination_file="$manifest_line"
    fi

    if ! tar -tzf "$OUTPUT_FILE" |
        grep -Fx "infraguard-master-${MASTER_VERSION}/$destination_file" >/dev/null
    then
        echo "ERROR: Manifest file missing from Master package: $destination_file" >&2
        exit 1
    fi

done < "$MANIFEST_FILE"

cp "$OUTPUT_FILE" "$DIST_DIR/$PACKAGE_NAME"

cp "$PROJECT_ROOT/packaging/install-master.sh" \
    "$DIST_DIR/install-master.sh"

chmod 755 "$DIST_DIR/install-master.sh"

rm -rf "$BUILD_DIR"

echo
echo "Master package created:"
echo "$OUTPUT_FILE"
echo
echo "Master package published:"
echo "$DIST_DIR/$PACKAGE_NAME"

# Print the checksum operators must pass as MASTER_PACKAGE_SHA256.
# Builds are not byte-for-byte reproducible, so take it from this
# build, not from an earlier one.
echo
echo "Master package SHA-256:"
sha256sum "$DIST_DIR/$PACKAGE_NAME" | awk '{print $1}'
