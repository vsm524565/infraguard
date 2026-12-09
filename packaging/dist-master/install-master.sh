#!/bin/bash

# InfraGuard
# Master Deployment Bootstrap

set -o errexit
set -o nounset
set -o pipefail

MASTER_VERSION="0.4.11"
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
# Verify the downloaded archive before extracting executable code.
if [[ ! "${MASTER_PACKAGE_SHA256:-}" =~ ^[[:xdigit:]]{64}$ ]]; then
    echo "ERROR: Valid MASTER_PACKAGE_SHA256 is required." >&2
    exit 1
fi

if ! printf '%s  %s\n' \
    "$MASTER_PACKAGE_SHA256" "$INSTALLER_ARCHIVE" |
    sha256sum --check --status; then

    echo "ERROR: Bootstrap package checksum mismatch." >&2
    exit 1
fi

echo "Bootstrap package SHA-256 verified."

# A minimal AlmaLinux/RHEL image may have no tar; the installer cannot be
# unpacked without it (Master 0.4.2).
if ! command -v tar >/dev/null 2>&1; then
    echo "Installing missing package: tar"

    if command -v dnf >/dev/null 2>&1; then
        dnf install -y -q tar >/dev/null
    elif command -v yum >/dev/null 2>&1; then
        yum install -y -q tar >/dev/null
    elif command -v apt-get >/dev/null 2>&1; then
        DEBIAN_FRONTEND=noninteractive apt-get install -y -qq tar >/dev/null
    fi

    if ! command -v tar >/dev/null 2>&1; then
        echo "ERROR: tar is required to unpack the Master installer." >&2
        exit 1
    fi
fi

tar \
    -xzf "$INSTALLER_ARCHIVE" \
    -C "$TEMP_DIR"

if [[ ! -x "$INSTALLER_DIR/installer/install.sh" ]]; then
    echo "ERROR: Master installer not found in package." >&2
    exit 1
fi

echo "Starting InfraGuard Master installation..."

# Options (for example --with-panel) go to the installer unchanged; it
# parses them strictly and refuses anything it does not know.
MASTER_PACKAGE_URL="$MASTER_PACKAGE_URL" \
MASTER_PACKAGE_SHA256="$MASTER_PACKAGE_SHA256" \
    "$INSTALLER_DIR/installer/install.sh" "$@"
