#!/bin/bash

# InfraGuard
# Master Bootstrap Installer

set -o errexit
set -o nounset
set -o pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/time_sync.sh"

MASTER_VERSION="${MASTER_VERSION:-0.3.0}"

MASTER_USER="infraguard-master"
MASTER_GROUP="infraguard-master"

MASTER_INSTALL_DIR="${INFRAGUARD_MASTER_INSTALL_DIR:-/usr/local/lib/infraguard-master}"
MASTER_CONFIG_DIR="${INFRAGUARD_MASTER_CONFIG_DIR:-/etc/infraguard-master}"
MASTER_STATE_DIR="${INFRAGUARD_MASTER_STATE_DIR:-/var/lib/infraguard-master}"
MASTER_LOG_DIR="${INFRAGUARD_MASTER_LOG_DIR:-/var/log/infraguard-master}"

INSTALL_LOG="$MASTER_LOG_DIR/install.log"

PACKAGE_NAME="infraguard-master-${MASTER_VERSION}.tar.gz"
MASTER_PACKAGE_URL="${MASTER_PACKAGE_URL:-}"

TEMP_DIR=""
STAGING_DIR=""
BACKUP_DIR=""

CURRENT_STEP=""
INSTALL_RESULT="FAILED"
BACKUP_STATUS="NOT_CREATED"


log_message() {
    local level="$1"
    local message="$2"

    printf '[%s] [%s] %s\n' \
        "$(date '+%Y-%m-%d %H:%M:%S')" \
        "$level" \
        "$message" >> "$INSTALL_LOG"
}


log_info() {
    log_message "INFO" "$1"
}


log_error() {
    log_message "ERROR" "$1"
}


log_step() {
    log_message "STEP" "$1"
}


create_log_directory() {

    install -d \
        -o root \
        -g root \
        -m 0750 \
        "$MASTER_LOG_DIR"

    touch "$INSTALL_LOG"

    chown root:root "$INSTALL_LOG"
    chmod 0640 "$INSTALL_LOG"
}


require_root() {

    if [[ "$EUID" -ne 0 ]]; then
        echo "ERROR: This installer must be run as root." >&2
        exit 1
    fi
}


detect_package_manager() {

    if command -v apt-get >/dev/null 2>&1; then
        PACKAGE_MANAGER="apt-get"
    elif command -v dnf >/dev/null 2>&1; then
        PACKAGE_MANAGER="dnf"
    elif command -v yum >/dev/null 2>&1; then
        PACKAGE_MANAGER="yum"
    else
        echo "ERROR: Unsupported package manager." >&2
        return 1
    fi

    echo "Package manager: $PACKAGE_MANAGER"
}


check_prerequisites() {

    detect_package_manager

    local required_commands=(
        id
        useradd
        groupadd
        install
        tar
        curl
        runuser
        python3
        openssl
        grep
        awk
        mktemp
        find
        getent
    )

    local command

    for command in "${required_commands[@]}"; do
        if ! command -v "$command" >/dev/null 2>&1; then
            echo "ERROR: Required command not found: $command" >&2
            return 1
        fi
    done

    echo "Prerequisites: OK"
}


create_master_account() {

    if getent group "$MASTER_GROUP" >/dev/null 2>&1; then
        echo "Master group already exists: $MASTER_GROUP"
    else
        groupadd --system "$MASTER_GROUP"
        echo "Created Master group: $MASTER_GROUP"
    fi

    if id "$MASTER_USER" >/dev/null 2>&1; then
        echo "Master user already exists: $MASTER_USER"
    else
        useradd \
            --system \
            --gid "$MASTER_GROUP" \
            --home-dir "$MASTER_STATE_DIR" \
            --no-create-home \
            --shell /usr/sbin/nologin \
            "$MASTER_USER"

        echo "Created Master user: $MASTER_USER"
    fi
}


create_directories() {

    install -d \
        -o root \
        -g root \
        -m 0755 \
        "$(dirname "$MASTER_INSTALL_DIR")"

    install -d \
        -o "$MASTER_USER" \
        -g "$MASTER_GROUP" \
        -m 0750 \
        "$MASTER_CONFIG_DIR"

    install -d \
        -o "$MASTER_USER" \
        -g "$MASTER_GROUP" \
        -m 0750 \
        "$MASTER_STATE_DIR"

    install -d \
        -o "$MASTER_USER" \
        -g "$MASTER_GROUP" \
        -m 0750 \
        "$MASTER_LOG_DIR"
}


download_package() {

    if [[ -z "$MASTER_PACKAGE_URL" ]]; then
        echo "ERROR: MASTER_PACKAGE_URL is not configured." >&2
        return 1
    fi

    TEMP_DIR="$(mktemp -d)"

    local package_file="$TEMP_DIR/$PACKAGE_NAME"

    echo "Downloading Master package..."

    curl \
        --fail \
        --silent \
        --show-error \
        --location \
        "$MASTER_PACKAGE_URL/$PACKAGE_NAME" \
        --output "$package_file"

    echo "Package downloaded."

    MASTER_PACKAGE_FILE="$package_file"
}


validate_package() {

    local package_file="$MASTER_PACKAGE_FILE"
    local expected_root="infraguard-master-${MASTER_VERSION}"

    if ! tar -tzf "$package_file" >/dev/null 2>&1; then
        echo "ERROR: Master package is not a valid archive." >&2
        return 1
    fi

    if ! tar -tzf "$package_file" |
        grep -Fx "$expected_root/VERSION" >/dev/null; then

        echo "ERROR: Master package VERSION file is missing." >&2
        return 1
    fi

    echo "Package validation: OK"
}


prepare_staging_install() {

    STAGING_DIR="$MASTER_INSTALL_DIR.new.$$"

    rm -rf "$STAGING_DIR"

    mkdir -p "$STAGING_DIR"

    tar \
        -xzf "$MASTER_PACKAGE_FILE" \
        -C "$STAGING_DIR" \
        --strip-components=1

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


rollback_installation() {

    log_info "Restoring previous Master installation."

    rm -rf "$MASTER_INSTALL_DIR"

    if mv \
        "$BACKUP_DIR" \
        "$MASTER_INSTALL_DIR"; then

        BACKUP_DIR=""

        BACKUP_STATUS="RESTORED"

        log_info "Previous Master installation restored successfully."
        return 0
    fi

    log_error "Failed to restore previous Master installation."
    return 1
}


install_package() {

    prepare_staging_install

    BACKUP_DIR="$MASTER_INSTALL_DIR.backup.$$"

    rm -rf "$BACKUP_DIR"

    echo "Installing Master package..."

    if [[ -e "$MASTER_INSTALL_DIR" ]]; then

        echo "Moving current Master installation to temporary backup..."

        mv \
            "$MASTER_INSTALL_DIR" \
            "$BACKUP_DIR"

        BACKUP_STATUS="CREATED"
    fi

    if ! mv \
        "$STAGING_DIR" \
        "$MASTER_INSTALL_DIR"; then

        log_error "Failed to activate new Master installation."

        if ! rollback_installation; then
            log_error "CRITICAL: Previous Master installation could not be restored."
        fi

        return 1
    fi

    STAGING_DIR=""

    rm -rf "$BACKUP_DIR"

    BACKUP_DIR=""

    BACKUP_STATUS="REMOVED"

    echo "Master package installed."
}


create_default_config() {

    local config_file="$MASTER_CONFIG_DIR/master.conf"

    if [[ -e "$config_file" ]]; then
        log_info "Master configuration already exists."
        return 0
    fi

    cat > "$config_file" <<EOF
MASTER_VERSION=$MASTER_VERSION
MASTER_BIND_ADDRESS=0.0.0.0
MASTER_PORT=8080
EOF

    chown "$MASTER_USER:$MASTER_GROUP" "$config_file"
    chmod 0640 "$config_file"

    log_info "Default Master configuration created."
}


report_installation_failure() {

    local exit_code="$1"

    log_error "InfraGuard Master installation failed."
    log_error "Failed step: ${CURRENT_STEP:-unknown}"
    log_error "Exit code: $exit_code"
    log_error "Temporary directory: ${TEMP_DIR:-none}"
    log_error "Staging directory: ${STAGING_DIR:-none}"
    log_error "Backup status: $BACKUP_STATUS"
    log_error "Backup directory: ${BACKUP_DIR:-none}"
}


run_step() {

    local step_name="$1"
    shift

    CURRENT_STEP="$step_name"

    log_step "$step_name started."

    local exit_code=0

    if "$@"; then
        exit_code=0
    else
        exit_code=$?
    fi

    if [[ "$exit_code" -eq 0 ]]; then
        log_info "$step_name completed successfully."
        CURRENT_STEP=""
        return 0
    fi

    log_error "$step_name failed."
    log_error "Exit code: $exit_code"

    report_installation_failure "$exit_code"

    return "$exit_code"
}


cleanup() {

    if [[ -n "$STAGING_DIR" && -e "$STAGING_DIR" ]]; then
        log_info "Removing staging directory."
        rm -rf "$STAGING_DIR"
    fi

    if [[ -n "$BACKUP_DIR" && -e "$BACKUP_DIR" ]]; then
        log_info "Removing backup directory."
        rm -rf "$BACKUP_DIR"
    fi

    if [[ -n "$TEMP_DIR" && -d "$TEMP_DIR" ]]; then
        log_info "Removing temporary workspace."
        rm -rf "$TEMP_DIR"
    fi
}


main() {

    trap cleanup EXIT

    require_root
    create_log_directory

    log_info "InfraGuard Master installer started."
    log_info "Version: $MASTER_VERSION"

    run_step "Checking prerequisites" check_prerequisites
    run_step "Bootstrapping host time synchronization" initialize_time_sync
    run_step "Creating Master account" create_master_account
    run_step "Creating directories" create_directories
    run_step "Downloading Master package" download_package
    run_step "Validating Master package" validate_package
    run_step "Installing Master package" install_package
    run_step "Creating default configuration" create_default_config

    INSTALL_RESULT="SUCCESS"
    CURRENT_STEP=""

    log_info "InfraGuard Master installation completed successfully."

    echo
    echo "InfraGuard Master installation completed."
    echo "Version: $MASTER_VERSION"
    echo "User: $MASTER_USER"
    echo "Software: $MASTER_INSTALL_DIR"
    echo "Configuration: $MASTER_CONFIG_DIR"
    echo "State: $MASTER_STATE_DIR"
    echo "Logs: $MASTER_LOG_DIR"
}

main "$@"
