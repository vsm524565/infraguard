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
AGENT_LOG_DIR="${INFRAGUARD_LOG_DIR:-/var/log/infraguard-agent}"

INSTALL_LOG="$AGENT_LOG_DIR/install.log"

CURRENT_STEP=""
INSTALL_RESULT="FAILED"
BACKUP_STATUS="NOT_CREATED"

PACKAGE_NAME="infraguard-agent-${AGENT_VERSION}.tar.gz"
AGENT_PACKAGE_URL="${AGENT_PACKAGE_URL:-}"

TEMP_DIR=""
STAGING_DIR=""
BACKUP_DIR=""
PACKAGE_MANAGER=""

log_message() {
    local level="$1"
    local message="$2"

    printf '[%s] [%s] %s\n' \
        "$(date '+%Y-%m-%d %H:%M:%S')" \
        "$level" \
        "$message" >> "$INSTALL_LOG"
}

log_info() {
    local message="$1"

    log_message "INFO" "$message"
}

log_error() {
    local message="$1"

    log_message "ERROR" "$message"
}

log_step() {
    local message="$1"

    log_message "STEP" "$message"
}

create_log_directory() {
    install -d \
        -o root \
        -g root \
        -m 0750 \
        "$AGENT_LOG_DIR"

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

report_installation_failure() {
    local exit_code="$1"

    log_error "InfraGuard Agent installation failed."
    log_error "Failed step: ${CURRENT_STEP:-unknown}"
    log_error "Exit code: $exit_code"
    log_error "Temporary directory: ${TEMP_DIR:-none}"
    log_error "Staging directory: ${STAGING_DIR:-none}"
    log_error "Backup status: $BACKUP_STATUS"
    log_error "Backup directory: ${BACKUP_DIR:-none}"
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
        grep -Fx "$expected_root/VERSION" >/dev/null; then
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

rollback_installation() {
    log_info "Restoring previous Agent installation."

    rm -rf "$AGENT_INSTALL_DIR"

    if mv \
        "$BACKUP_DIR" \
        "$AGENT_INSTALL_DIR"; then
        echo "=== BEFORE ACTIVATION ==="
        echo "STAGING: $STAGING_DIR"
        echo "ACTIVE:  $AGENT_INSTALL_DIR"

        sha256sum "$STAGING_DIR/agent/send_heartbeat.sh"
        sed -n '1,10p' "$STAGING_DIR/agent/send_heartbeat.sh"

        echo "Active directory:"
        ls -ld "$AGENT_INSTALL_DIR" 2>/dev/null || echo "ACTIVE DOES NOT EXIST"

        BACKUP_DIR=""
        BACKUP_STATUS="RESTORED"

        log_info "Previous Agent installation restored successfully."
        return 0
    fi

    log_error "Failed to restore previous Agent installation."
    return 1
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
        BACKUP_STATUS="CREATED"
    fi

    if ! mv \
        "$STAGING_DIR" \
        "$AGENT_INSTALL_DIR"; then

        log_error "Failed to activate new Agent installation."

        if ! rollback_installation; then
            log_error "CRITICAL: Previous Agent installation could not be restored."
        fi

        return 1
    fi
    echo "=== AFTER ACTIVATION ==="

    sha256sum "$AGENT_INSTALL_DIR/agent/send_heartbeat.sh"
    sed -n '1,10p' "$AGENT_INSTALL_DIR/agent/send_heartbeat.sh"

    echo "Active directory:"
    ls -ld "$AGENT_INSTALL_DIR"
    STAGING_DIR=""

    rm -rf "$BACKUP_DIR"
    BACKUP_DIR=""
    BACKUP_STATUS="REMOVED"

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

    log_info "InfraGuard Agent installer started."
    log_info "Version: $AGENT_VERSION"

    run_step "Checking prerequisites" check_prerequisites
    run_step "Creating Agent account" create_agent_account
    run_step "Creating directories" create_directories
    run_step "Downloading Agent package" download_package
    run_step "Validating Agent package" validate_package
    run_step "Installing Agent package" install_package
    run_step "Initializing Agent" initialize_agent

    INSTALL_RESULT="SUCCESS"
    CURRENT_STEP=""

    log_info "InfraGuard Agent installation completed successfully."

    echo
    echo "InfraGuard Agent installation completed."
    echo "Version: $AGENT_VERSION"
    echo "User: $AGENT_USER"
    echo "Software: $AGENT_INSTALL_DIR"
    echo "Configuration: $AGENT_CONFIG_DIR"
    echo "State: $AGENT_STATE_DIR"
    echo "Logs: $AGENT_LOG_DIR"
}

main "$@"
