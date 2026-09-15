#!/bin/bash

# InfraGuard
# Agent Bootstrap Installer

set -o errexit
set -o nounset
set -o pipefail

AGENT_VERSION="${AGENT_VERSION:-0.3.0}"

AGENT_USER="infraguard"
AGENT_GROUP="infraguard"

AGENT_INSTALL_DIR="/usr/local/lib/infraguard-agent"
AGENT_CONFIG_DIR="/etc/infraguard"
AGENT_STATE_DIR="/var/lib/infraguard"

PACKAGE_NAME="infraguard-agent-${AGENT_VERSION}.tar.gz"

AGENT_PACKAGE_URL="${AGENT_PACKAGE_URL:-}"

TEMP_DIR=""
STAGING_DIR=""
BACKUP_DIR=""
PACKAGE_MANAGER=""


require_root() {

    if [[ "$EUID" -ne 0 ]]; then
        echo "ERROR: This installer must be run as root." >&2
        exit 1
    fi
}


detect_package_manager() {

    if command -v apt-get >/dev/null 2>&1; then
        PACKAGE_MANAGER="apt-get"
        return 0
    fi

    if command -v dnf >/dev/null 2>&1; then
        PACKAGE_MANAGER="dnf"
        return 0
    fi

    if command -v yum >/dev/null 2>&1; then
        PACKAGE_MANAGER="yum"
        return 0
    fi

    echo "ERROR: No supported package manager found." >&2
    echo "Supported package managers: apt-get, dnf, yum" >&2

    return 1
}


install_missing_dependencies() {

    local missing=0
    local required_commands=(
        id
        useradd
        install
        tar
        curl
        runuser
        openssl
        grep
        awk
        mktemp
        find
        python3
        getent
        groupadd
    )

    local command_name

    for command_name in "${required_commands[@]}"; do

        if ! command -v "$command_name" >/dev/null 2>&1; then
            missing=1
            break
        fi

    done


    if [[ "$missing" -eq 0 ]]; then
        echo "Dependencies: already available"
        return 0
    fi


    echo "Installing required dependencies..."


    case "$PACKAGE_MANAGER" in

        apt-get)

            apt-get update

            apt-get install -y \
                curl \
                tar \
                openssl \
                util-linux \
                passwd \
                coreutils \
                grep \
                findutils \
                python3 \
                mawk \
                ca-certificates

            ;;

        dnf|yum)

            "$PACKAGE_MANAGER" install -y \
                curl \
                tar \
                openssl \
                util-linux \
                shadow-utils \
                coreutils \
                grep \
                findutils \
                python3 \
                gawk \
                ca-certificates

            ;;

        *)

            echo "ERROR: Unsupported package manager: $PACKAGE_MANAGER" >&2
            return 1

            ;;
    esac
}


verify_prerequisites() {

    local required_commands=(
        id
        useradd
        install
        tar
        curl
        runuser
        openssl
        grep
        awk
        mktemp
        find
        python3
        getent
        groupadd
    )

    local command_name

    for command_name in "${required_commands[@]}"; do

        if ! command -v "$command_name" >/dev/null 2>&1; then
            echo "ERROR: Required command is still missing: $command_name" >&2
            return 1
        fi

    done

    echo "Prerequisites: OK"
}


check_prerequisites() {

    detect_package_manager

    echo "Package manager: $PACKAGE_MANAGER"

    install_missing_dependencies

    verify_prerequisites
}


create_agent_account() {

    if id "$AGENT_USER" >/dev/null 2>&1; then
        echo "Agent user already exists: $AGENT_USER"
        return 0
    fi


    if getent group "$AGENT_GROUP" >/dev/null 2>&1; then

        useradd \
            --system \
            --gid "$AGENT_GROUP" \
            --home-dir "$AGENT_STATE_DIR" \
            --create-home \
            --shell /usr/sbin/nologin \
            "$AGENT_USER"

    else

        useradd \
            --system \
            --user-group \
            --home-dir "$AGENT_STATE_DIR" \
            --create-home \
            --shell /usr/sbin/nologin \
            "$AGENT_USER"

    fi


    echo "Created Agent user: $AGENT_USER"
}


create_directories() {

    install -d \
        -o root \
        -g root \
        -m 0755 \
        "$(dirname "$AGENT_INSTALL_DIR")"


    install -d \
        -o "$AGENT_USER" \
        -g "$AGENT_GROUP" \
        -m 0750 \
        "$AGENT_CONFIG_DIR"


    install -d \
        -o "$AGENT_USER" \
        -g "$AGENT_GROUP" \
        -m 0750 \
        "$AGENT_STATE_DIR"
}


download_package() {

    if [[ -z "$AGENT_PACKAGE_URL" ]]; then
        echo "ERROR: AGENT_PACKAGE_URL is not set." >&2
        return 1
    fi


    TEMP_DIR="$(mktemp -d)"


    echo "Downloading Agent package..."


    curl \
        --fail \
        --silent \
        --show-error \
        --location \
        --output "$TEMP_DIR/$PACKAGE_NAME" \
        "$AGENT_PACKAGE_URL/$PACKAGE_NAME"


    echo "Package downloaded."
}


validate_package() {

    local package_file="$TEMP_DIR/$PACKAGE_NAME"
    local expected_root="infraguard-agent-${AGENT_VERSION}"


    if ! tar -tzf "$package_file" >/dev/null 2>&1; then

        echo "ERROR: Agent package is not a valid archive." >&2
        return 1

    fi


    if ! tar -tzf "$package_file" |
        grep -Fx "$expected_root/VERSION">/dev/null; then

        echo "ERROR: Agent package has an invalid structure." >&2
        return 1

    fi


    echo "Package validation: OK"
}


prepare_staging_install() {

    local extracted_dir="$TEMP_DIR/infraguard-agent-${AGENT_VERSION}"


    echo "Preparing new Agent installation..."


    tar \
        -xzf "$TEMP_DIR/$PACKAGE_NAME" \
        -C "$TEMP_DIR"


    if [[ ! -d "$extracted_dir" ]]; then

        echo "ERROR: Extracted Agent directory not found." >&2
        return 1

    fi


    if [[ ! -f "$extracted_dir/VERSION" ]]; then

        echo "ERROR: Agent VERSION file is missing." >&2
        return 1

    fi


    if [[ "$(cat "$extracted_dir/VERSION")" != "$AGENT_VERSION" ]]; then

        echo "ERROR: Agent version mismatch." >&2
        return 1

    fi


    STAGING_DIR="$AGENT_INSTALL_DIR.new.$$"


    rm -rf "$STAGING_DIR"


    mkdir -p "$STAGING_DIR"


    cp -a \
        "$extracted_dir/." \
        "$STAGING_DIR/"


    chown -R root:root "$STAGING_DIR"


    find "$STAGING_DIR" \
        -type d \
        -exec chmod 755 {} +


    find "$STAGING_DIR" \
        -type f \
        -exec chmod 644 {} +


    find "$STAGING_DIR" \
        -type f \
        -name '*.sh' \
        -exec chmod 755 {} +


    echo "Staging installation prepared."
}


install_package() {

    prepare_staging_install


    BACKUP_DIR="$AGENT_INSTALL_DIR.backup.$$"


    rm -rf "$BACKUP_DIR"


    echo "Installing Agent package..."


    if [[ -e "$AGENT_INSTALL_DIR" ]]; then

        echo "Moving current installation to temporary backup..."

        mv \
            "$AGENT_INSTALL_DIR" \
            "$BACKUP_DIR"

    fi


    if ! mv \
        "$STAGING_DIR" \
        "$AGENT_INSTALL_DIR"; then

        echo "ERROR: Failed to activate new Agent installation." >&2


        if [[ -e "$BACKUP_DIR" ]]; then

            echo "Restoring previous Agent installation..."

            rm -rf "$AGENT_INSTALL_DIR"

            mv \
                "$BACKUP_DIR" \
                "$AGENT_INSTALL_DIR"

            BACKUP_DIR=""

        fi


        return 1
    fi


    STAGING_DIR=""


    rm -rf "$BACKUP_DIR"

    BACKUP_DIR=""


    echo "Agent package installed."
}


initialize_agent() {

    echo "Initializing Agent identity and credentials..."


    runuser \
        -u "$AGENT_USER" \
        -- \
        env \
        INFRAGUARD_CONFIG_DIR="$AGENT_CONFIG_DIR" \
        "$AGENT_INSTALL_DIR/agent/init.sh"


    echo "Agent identity and credentials initialized."
}


cleanup() {

    if [[ -n "$STAGING_DIR" && -e "$STAGING_DIR" ]]; then
        rm -rf "$STAGING_DIR"
    fi


    if [[ -n "$BACKUP_DIR" && -e "$BACKUP_DIR" ]]; then
        rm -rf "$BACKUP_DIR"
    fi


    if [[ -n "$TEMP_DIR" && -d "$TEMP_DIR" ]]; then
        rm -rf "$TEMP_DIR"
    fi
}


main() {

    trap cleanup EXIT


    require_root


    check_prerequisites


    create_agent_account


    create_directories


    download_package


    validate_package


    install_package


    initialize_agent


    echo
    echo "InfraGuard Agent installation completed."
    echo "Version: $AGENT_VERSION"
    echo "User: $AGENT_USER"
    echo "Software: $AGENT_INSTALL_DIR"
    echo "Configuration: $AGENT_CONFIG_DIR"
    echo "State: $AGENT_STATE_DIR"
}


main "$@"
