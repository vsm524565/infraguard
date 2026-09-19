#!/bin/bash

# InfraGuard
# Master Deployment Bootstrap

set -o errexit
set -o nounset
set -o pipefail

MASTER_VERSION="0.3.0"
MASTER_PACKAGE_URL="${MASTER_PACKAGE_URL:-}"

if [[ "$EUID" -ne 0 ]]; then
    echo "ERROR: Run this bootstrap as root." >&2
    exit 1
fi

if [[ -z "$MASTER_PACKAGE_URL" ]]; then
    echo "ERROR: MASTER_PACKAGE_URL is required." >&2
    exit 1
fi

TEMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TEMP_DIR"' EXIT

INSTALLER_ARCHIVE="$TEMP_DIR/infraguard-master-${MASTER_VERSION}.tar.gz"
INSTALLER_DIR="$TEMP_DIR/infraguard-master-${MASTER_VERSION}"

echo "Downloading InfraGuard Master installer..."

curl \
    --fail \
    --silent \
    --show-error \
    --location \
    --output "$INSTALLER_ARCHIVE" \
    "$MASTER_PACKAGE_URL/infraguard-master-${MASTER_VERSION}.tar.gz"

echo "Installer package downloaded."

tar \
    -xzf "$INSTALLER_ARCHIVE" \
    -C "$TEMP_DIR"

if [[ ! -x "$INSTALLER_DIR/installer/install.sh" ]]; then
    echo "ERROR: Master installer not found in package." >&2
    exit 1
fi

echo "Starting InfraGuard Master installation..."

MASTER_PACKAGE_URL="$MASTER_PACKAGE_URL" \
    "$INSTALLER_DIR/installer/install.sh"
