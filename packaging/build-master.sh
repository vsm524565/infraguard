#!/bin/bash

# InfraGuard
# Master Package Builder

set -o errexit
set -o nounset
set -o pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

MASTER_VERSION="0.4.10"
PACKAGE_NAME="infraguard-master-${MASTER_VERSION}.tar.gz"

# INFRAGUARD_BUILD_OUTPUT_DIR (tests): build into that existing directory
# only. Nothing is written under packaging/ and nothing is published.
BUILD_ONLY_DIR="${INFRAGUARD_BUILD_OUTPUT_DIR:-}"
if [[ -n "$BUILD_ONLY_DIR" ]]; then
    if [[ "$BUILD_ONLY_DIR" != /* || ! -d "$BUILD_ONLY_DIR" || -L "$BUILD_ONLY_DIR" ]]; then
        echo "ERROR: INFRAGUARD_BUILD_OUTPUT_DIR must be an existing absolute directory." >&2
        exit 1
    fi
    BUILD_DIR="$BUILD_ONLY_DIR/build"
    OUTPUT_FILE="$BUILD_ONLY_DIR/$PACKAGE_NAME"
else
    BUILD_DIR="$PROJECT_ROOT/packaging/build"
    OUTPUT_FILE="$PROJECT_ROOT/packaging/$PACKAGE_NAME"
fi
PACKAGE_ROOT="$BUILD_DIR/infraguard-master-${MASTER_VERSION}"
DIST_DIR="$PROJECT_ROOT/packaging/dist-master"
MANIFEST_FILE="$PROJECT_ROOT/packaging/manifests/master.files"

SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH:-1767225600}"

if ! [[ "$SOURCE_DATE_EPOCH" =~ ^[0-9]+$ ]]; then
    echo "ERROR: SOURCE_DATE_EPOCH must be a Unix time in seconds." >&2
    exit 1
fi

rm -rf "$BUILD_DIR"
mkdir -p "$PACKAGE_ROOT"
[[ -n "$BUILD_ONLY_DIR" ]] || mkdir -p "$DIST_DIR"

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

# Reproducible archive (finding 15): the same sources always give the
# same bytes, so the published SHA-256 stays valid for that version.
# Everything that used to vary between builds is fixed: file times
# (SOURCE_DATE_EPOCH, default 2026-01-01T00:00:00Z), owner and group
# (root), file order (sorted by name), and the gzip header (no name or
# time stamp). Modes are already set explicitly above.
tar \
    --create \
    --file - \
    --format=gnu \
    --sort=name \
    --mtime="@$SOURCE_DATE_EPOCH" \
    --owner=0 \
    --group=0 \
    --numeric-owner \
    -C "$BUILD_DIR" \
    "infraguard-master-${MASTER_VERSION}" |
    gzip -n > "$OUTPUT_FILE"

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

if [[ -n "$BUILD_ONLY_DIR" ]]; then
    rm -rf "$BUILD_DIR"
    echo "Master package built (not published): $OUTPUT_FILE"
    sha256sum "$OUTPUT_FILE"
    exit 0
fi

# A published version is immutable: its checksum may already be in use.
# Rebuilding it from the same sources gives the same bytes; different
# bytes mean the sources changed, so the version must be bumped.
# ALLOW_REPUBLISH=1 overrides this while a version is still unreleased.
if [[ -f "$DIST_DIR/$PACKAGE_NAME" ]] &&
   ! cmp -s "$OUTPUT_FILE" "$DIST_DIR/$PACKAGE_NAME" &&
   [[ "${ALLOW_REPUBLISH:-0}" != "1" ]]; then
    echo "ERROR: $PACKAGE_NAME is already published with different contents." >&2
    echo "Bump MASTER_VERSION, or set ALLOW_REPUBLISH=1 if this version was never released." >&2
    rm -rf "$BUILD_DIR"
    exit 1
fi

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
# Builds are reproducible, so this matches every build of this version
# from the same sources.
echo
echo "Master package SHA-256:"
sha256sum "$DIST_DIR/$PACKAGE_NAME" | awk '{print $1}'
