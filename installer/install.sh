#!/bin/bash

# InfraGuard
# Agent Bootstrap Installer

set -o errexit
set -o nounset
set -o pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/time_sync.sh"

AGENT_VERSION="${AGENT_VERSION:-0.3.14}"

AGENT_USER="infraguard"
AGENT_GROUP="infraguard"

AGENT_INSTALL_DIR="/usr/local/lib/infraguard-agent"
AGENT_CONFIG_DIR="/etc/infraguard"
AGENT_STATE_DIR="/var/lib/infraguard"
AGENT_LOG_DIR="${INFRAGUARD_LOG_DIR:-/var/log/infraguard-agent}"
AGENT_SERVICE_WAS_INSTALLED="unknown"

MASTER_ENDPOINT="${INFRAGUARD_MASTER_ENDPOINT:-${MASTER_ENDPOINT:-}}"
RUNTIME_INTERVAL="${INFRAGUARD_RUNTIME_INTERVAL:-${RUNTIME_INTERVAL:-}}"
DIAGNOSTIC_INTERVAL="${INFRAGUARD_DIAGNOSTIC_INTERVAL:-${DIAGNOSTIC_INTERVAL:-}}"
# Optional per-server service list, e.g. "sshd|ssh cron|crond nginx".
AGENT_SERVICES="${INFRAGUARD_SERVICES:-}"
# How the host keeps time (finding 5): "chrony" (default) installs and
# configures chrony, which replaces systemd-timesyncd on Debian/Ubuntu;
# "existing" keeps the host's own time service untouched. Saved in
# agent.conf as TIME_SYNC_MODE so an upgrade keeps the same choice.
AGENT_TIME_SYNC_MODE="${INFRAGUARD_TIME_SYNC:-}"

# Master transport trust (docs/architecture/agent-tls.md). The trusted
# Master certificate is a local file the owner provisioned on this
# server, never downloaded. Pins (base64 SHA-256 of the Master
# certificate's public key, SPKI; one or two, comma-separated) are
# required for https://; "none" removes them (http:// endpoints only).
# Both, and the plain HTTP permission, are kept by upgrades that do not
# set them again. The directory is root-owned and outside the
# Agent-owned /etc/infraguard, so the Agent account cannot replace it.
MASTER_CA_SOURCE="${INFRAGUARD_MASTER_CA_FILE:-}"
MASTER_PIN_OPTION="${INFRAGUARD_MASTER_PIN_SHA256:-}"
ALLOW_PLAIN_HTTP_OPTION="${INFRAGUARD_ALLOW_PLAIN_HTTP:-}"
AGENT_TLS_DIR="/etc/infraguard-tls"
AGENT_TLS_POLICY="$AGENT_TLS_DIR/master-tls.conf"
AGENT_TLS_CA="$AGENT_TLS_DIR/master-ca.pem"
AGENT_ENROLL_MODE="${INFRAGUARD_ENROLL:-}"
AGENT_ENROLL_FENCE="$AGENT_TLS_DIR/enrollment-pending"
AGENT_ENROLL_LOCK=/run/infraguard-enrollment.lock
AGENT_ENROLL_CONFIRMED=false

INSTALL_LOG="$AGENT_LOG_DIR/install.log"

CURRENT_STEP=""
INSTALL_RESULT="FAILED"
BACKUP_STATUS="NOT_CREATED"

PACKAGE_NAME="infraguard-agent-${AGENT_VERSION}.tar.gz"
AGENT_PACKAGE_URL="${AGENT_PACKAGE_URL:-}"
AGENT_PACKAGE_SHA256="${AGENT_PACKAGE_SHA256:-}"

# How long the Agent must stay running, with the same process and no
# automatic restarts, before the installation counts as successful.
# It must be longer than RestartSec=5 in the unit, so a crash loop is
# seen at least once.
AGENT_SERVICE_SETTLE_SECONDS="${INFRAGUARD_SERVICE_SETTLE_SECONDS:-15}"

# SELinux file-context rule for the Agent service entry point.
# See apply_selinux_labels() for why it must be bin_t.
AGENT_SELINUX_ENTRYPOINT_PATTERN='/usr/local/lib/infraguard-agent/agent/runtime\.sh'
TIME_SYNC_INSTALL_DIR="/usr/local/lib/infraguard-time-sync"
TIME_SYNC_SCRIPT_FILE="$TIME_SYNC_INSTALL_DIR/time_sync.sh"
TIME_SYNC_UNIT_FILE="/etc/systemd/system/infraguard-time-sync.service"

TEMP_DIR=""
STAGING_DIR=""
BACKUP_DIR=""
PACKAGE_MANAGER=""

# Track external runtime files and service state during upgrades.
RECOVERY_DIR=""
RECOVERY_STATUS="NOT_CREATED"
AGENT_RECOVERY_ROOT="${INFRAGUARD_AGENT_RECOVERY_ROOT:-/var/lib/infraguard-agent-installer/recovery}"
AGENT_SERVICE_WAS_ACTIVE="unknown"
AGENT_SERVICE_WAS_ENABLED="unknown"
TRANSACTION_STARTED="false"
AGENT_SOFTWARE_WAS_PRESENT="false"
AGENT_SOFTWARE_ACTIVATED="false"
ROLLBACK_ATTEMPTED="false"
ROLLBACK_SUCCEEDED="false"

RECOVERY_FILES=(
    "/etc/infraguard/agent.conf"
    "/etc/infraguard-tls/master-tls.conf"
    "/etc/infraguard-tls/master-ca.pem"
    "/etc/systemd/system/infraguard-agent.service"
    "/usr/local/lib/infraguard-time-sync/time_sync.sh"
    "/etc/systemd/system/infraguard-time-sync.service"
)
# Reject unsafe path components before preparing recovery storage.
validate_recovery_ancestors() {
    local recovery_path="$1"
    local current_path=""
    local component
    local -a components

    if [[ "$recovery_path" != /* ]]; then
        log_error "Recovery path must be absolute."
        return 1
    fi

    IFS='/' read -r -a components <<< "$recovery_path"

    for component in "${components[@]}"; do
        [[ -z "$component" ]] && continue

        if [[ "$component" == "." || "$component" == ".." ]]; then
            log_error "Recovery path contains an unsafe component."
            return 1
        fi

        current_path="$current_path/$component"

        if [[ -L "$current_path" ]]; then
            log_error "Recovery path contains a symlink: $current_path"
            return 1
        fi

        if [[ -e "$current_path" && ! -d "$current_path" ]]; then
            log_error "Recovery path contains a non-directory: $current_path"
            return 1
        fi
    done
}
# Require a root-owned private recovery directory.
validate_recovery_directory() {
    local directory="$1"
    local owner_uid
    local owner_gid
    local permissions

    if [[ -L "$directory" || ! -d "$directory" ]]; then
        log_error "Invalid recovery directory: $directory"
        return 1
    fi

    owner_uid="$(stat -c '%u' -- "$directory")" || return 1
    owner_gid="$(stat -c '%g' -- "$directory")" || return 1
    permissions="$(stat -c '%a' -- "$directory")" || return 1

    if [[ "$owner_uid" != "0" ||
          "$owner_gid" != "0" ||
          "$permissions" != "700" ]]; then
        log_error "Unsafe recovery directory ownership or permissions: $directory"
        return 1
    fi
}
# Preserve external Agent runtime files before upgrading software.
backup_external_runtime() {
    local recovery_root="$AGENT_RECOVERY_ROOT"
    local recovery_parent
    local file
    local backup_target
    local manifest
    local checksums

    recovery_parent="$(dirname -- "$recovery_root")" || return 1

    validate_recovery_ancestors "$recovery_root" || return 1

    if [[ -L "$recovery_parent" || -L "$recovery_root" ]]; then
        log_error "Recovery path contains a symlink."
        return 1
    fi

    if [[ -e "$recovery_parent" && ! -d "$recovery_parent" ]]; then
        log_error "Recovery parent is not a directory."
        return 1
    fi

    if [[ -e "$recovery_root" && ! -d "$recovery_root" ]]; then
        log_error "Recovery root is not a directory."
        return 1
    fi

    install -d -o root -g root -m 0700 "$recovery_parent" || return 1
    install -d -o root -g root -m 0700 "$recovery_root" || return 1

    validate_recovery_directory "$recovery_parent" || return 1
    validate_recovery_directory "$recovery_root" || return 1

    RECOVERY_STATUS="IN_PROGRESS"

    RECOVERY_DIR="$(mktemp -d "$recovery_root/external.XXXXXXXX")" ||
        return 1

    chmod 0700 "$RECOVERY_DIR" || return 1

    manifest="$RECOVERY_DIR/files.manifest"
    checksums="$RECOVERY_DIR/files.sha256"

    : > "$manifest" || return 1
    : > "$checksums" || return 1

    for file in "${RECOVERY_FILES[@]}"; do
        if [[ -f "$file" && ! -L "$file" ]]; then
            backup_target="$RECOVERY_DIR$file"

            mkdir -p "$(dirname "$backup_target")" || return 1
            cp -p -- "$file" "$backup_target" || return 1

            (
                cd "$RECOVERY_DIR" || exit 1
                sha256sum -- "${file#/}"
            ) >> "$checksums" || return 1

            printf 'PRESENT %s\n' "$file" >> "$manifest" || return 1

        elif [[ ! -e "$file" && ! -L "$file" ]]; then
            printf 'ABSENT %s\n' "$file" >> "$manifest" || return 1

        else
            log_error "Unsupported external runtime file type: $file"
            return 1
        fi
    done

    RECOVERY_STATUS="CREATED"

    log_info "External Agent runtime backup prepared: $RECOVERY_DIR"
}
# Validate an external runtime restoration target.
validate_restore_target() {
    local target="$1"
    local allowed_file
    local is_allowed="false"

    # Restoration may only operate on explicitly approved files.
    for allowed_file in "${RECOVERY_FILES[@]}"; do
        if [[ "$target" == "$allowed_file" ]]; then
            is_allowed="true"
            break
        fi
    done

    if [[ "$is_allowed" != "true" ]]; then
        log_error "Unauthorized recovery target: $target"
        return 1
    fi

    # Reject symlinks and non-directory path ancestors.
    validate_recovery_ancestors "$(dirname -- "$target")" ||
        return 1

    # Existing targets must be regular files, never symlinks.
    if [[ -L "$target" ]]; then
        log_error "Recovery target is a symlink: $target"
        return 1
    fi

    if [[ -e "$target" && ! -f "$target" ]]; then
        log_error "Unsupported recovery target type: $target"
        return 1
    fi
}
# Restore previously preserved Agent runtime files.
# Validate and restore the Agent's external runtime files.
restore_external_runtime() {
    local manifest
    local checksums
    local file
    local state
    local expected_entry
    local backup_source
    local checksum_entry
    local expected_checksum
    local index
    local checksum_index=0
    local present_count=0

    local -a manifest_entries=()
    local -a checksum_entries=()

    if [[ "$RECOVERY_STATUS" != "CREATED" ||
          -z "$RECOVERY_DIR" ||
          ! -d "$RECOVERY_DIR" ||
          -L "$RECOVERY_DIR" ]]; then
        log_error "External Agent recovery backup is unavailable."
        return 1
    fi

    validate_recovery_ancestors "$RECOVERY_DIR" || return 1

    manifest="$RECOVERY_DIR/files.manifest"
    checksums="$RECOVERY_DIR/files.sha256"

    if [[ ! -f "$manifest" || -L "$manifest" ||
          ! -f "$checksums" || -L "$checksums" ]]; then
        log_error "Recovery manifest or checksum file is invalid."
        return 1
    fi

    mapfile -t manifest_entries < "$manifest" || return 1
    mapfile -t checksum_entries < "$checksums" || return 1

    if (( ${#manifest_entries[@]} != ${#RECOVERY_FILES[@]} )); then
        log_error "Recovery manifest entry count mismatch."
        return 1
    fi

    # Preflight every approved target before modifying the filesystem.
    for index in "${!RECOVERY_FILES[@]}"; do
        file="${RECOVERY_FILES[$index]}"
        expected_entry="${manifest_entries[$index]}"

        validate_restore_target "$file" || return 1

        case "$expected_entry" in
            "PRESENT $file")
                backup_source="$RECOVERY_DIR$file"

                validate_recovery_ancestors \
                    "$(dirname -- "$backup_source")" || return 1

                if [[ ! -f "$backup_source" ||
                      -L "$backup_source" ]]; then
                    log_error "Missing recovery backup: $file"
                    return 1
                fi

                ((present_count += 1))
                ;;

            "ABSENT $file")
                ;;

            *)
                log_error "Invalid recovery manifest entry: $file"
                return 1
                ;;
        esac
    done

    if (( ${#checksum_entries[@]} != present_count )); then
        log_error "Recovery checksum entry count mismatch."
        return 1
    fi

    # Require exactly one checksum entry for each PRESENT file.
    for index in "${!RECOVERY_FILES[@]}"; do
        file="${RECOVERY_FILES[$index]}"

        if [[ "${manifest_entries[$index]}" != "PRESENT $file" ]]; then
            continue
        fi

        checksum_entry="${checksum_entries[$checksum_index]}"

        expected_checksum="${checksum_entry:0:64}"

        if [[ ! "$expected_checksum" =~ ^[[:xdigit:]]{64}$ ||
              "${checksum_entry:64:2}" != "  " ||
              "${checksum_entry:66}" != "${file#/}" ]]; then
            log_error "Invalid recovery checksum entry: $file"
            return 1
        fi

        ((checksum_index += 1))
    done

    # Verify backup integrity when original runtime files existed.
    # An entirely fresh installation may have zero PRESENT entries.
    if (( present_count > 0 )); then
        if ! (
            cd "$RECOVERY_DIR" &&
            sha256sum -c --status files.sha256
        ); then
            log_error "External Agent backup integrity verification failed."
            return 1
        fi
    else
        # The earlier checksum count validation requires zero entries.
        # Also ensure the checksum manifest contains no hidden data.
        if [[ -s "$checksums" ]]; then
            log_error "Unexpected checksum data for fresh installation."
            return 1
        fi

        log_info "No previous external runtime files require checksum verification."
    fi

    # Apply the previously validated recovery manifest.
    for index in "${!RECOVERY_FILES[@]}"; do
        file="${RECOVERY_FILES[$index]}"
        state="${manifest_entries[$index]%% *}"

        # Recheck targets before modifying them.
        validate_restore_target "$file" || return 1

        case "$state" in
            PRESENT)
                backup_source="$RECOVERY_DIR$file"

                mkdir -p -- "$(dirname -- "$file")" || return 1

                cp -p -- "$backup_source" "$file" || return 1
                ;;

            ABSENT)
                rm -f -- "$file" || return 1
                ;;
        esac
    done

    RECOVERY_STATUS="RESTORED"

    log_info "External Agent runtime files restored."
}
# Capture the existing installation state before upgrading.
# Capture the original Agent installation and systemd state.
begin_agent_transaction() {
    local load_state
    local enable_state

    if [[ -e "$AGENT_INSTALL_DIR" || -L "$AGENT_INSTALL_DIR" ]]; then
        if [[ ! -d "$AGENT_INSTALL_DIR" ||
              -L "$AGENT_INSTALL_DIR" ]]; then
            log_error "Existing Agent installation path is unsafe."
            return 1
        fi

        AGENT_SOFTWARE_WAS_PRESENT="true"
    else
        AGENT_SOFTWARE_WAS_PRESENT="false"
    fi

    load_state="$(
        systemctl show \
            --property=LoadState \
            --value infraguard-agent.service
    )" || return 1

    case "$load_state" in
        loaded)
            AGENT_SERVICE_WAS_INSTALLED="true"
            ;;
        not-found)
            AGENT_SERVICE_WAS_INSTALLED="false"
            ;;
        *)
            log_error "Unsupported original Agent unit state: $load_state"
            return 1
            ;;
    esac

    if systemctl is-active --quiet infraguard-agent.service; then
        AGENT_SERVICE_WAS_ACTIVE="true"
    else
        AGENT_SERVICE_WAS_ACTIVE="false"
    fi

    if [[ "$AGENT_SERVICE_WAS_INSTALLED" == "false" ]]; then
        AGENT_SERVICE_WAS_ENABLED="false"
    else
        enable_state="$(
            systemctl is-enabled infraguard-agent.service 2>/dev/null
        )" || true

        case "$enable_state" in
            enabled)
                AGENT_SERVICE_WAS_ENABLED="true"
                ;;
            disabled)
                AGENT_SERVICE_WAS_ENABLED="false"
                ;;
            *)
                log_error "Unsupported Agent enable state: $enable_state"
                return 1
                ;;
        esac
    fi

    # Backup must complete before any transactional changes begin.
    if ! backup_external_runtime; then
        log_error "Agent transaction preparation failed."

        if [[ -n "$RECOVERY_DIR" ]]; then
            log_error "Incomplete recovery data preserved: $RECOVERY_DIR"
        fi

        return 1
    fi

    TRANSACTION_STARTED="true"

    log_info "Agent installation transaction prepared."
}
# Decide the time-sync mode: the installer option, else the mode saved
# in agent.conf by an earlier install, else chrony.
resolve_time_sync_mode() {
    local saved=""
    local config_file="$AGENT_CONFIG_DIR/agent.conf"

    if [[ -z "$AGENT_TIME_SYNC_MODE" && -f "$config_file" && ! -L "$config_file" ]]; then
        saved="$(grep -m1 '^TIME_SYNC_MODE=' "$config_file" 2>/dev/null)" || true
        saved="${saved#TIME_SYNC_MODE=}"
        AGENT_TIME_SYNC_MODE="$saved"
    fi

    AGENT_TIME_SYNC_MODE="${AGENT_TIME_SYNC_MODE:-chrony}"

    case "$AGENT_TIME_SYNC_MODE" in
        chrony|existing)
            ;;
        *)
            log_error "INFRAGUARD_TIME_SYNC must be chrony or existing (got '$AGENT_TIME_SYNC_MODE')."
            return 1
            ;;
    esac
}


# INFRAGUARD_TIME_SYNC=existing: change nothing, but the clock must
# already be synchronised; the Master rejects messages from a clock more
# than 5 minutes off, so installing on an unsynchronised host would only
# fail later and more quietly.
verify_existing_time_sync() {
    local state
    local ntp_active
    local synchronized
    local service=""
    local candidate

    state="$(timedatectl show -p NTP -p NTPSynchronized 2>/dev/null)" || true
    ntp_active="$(sed -n 's/^NTP=//p' <<< "$state")"
    synchronized="$(sed -n 's/^NTPSynchronized=//p' <<< "$state")"

    for candidate in chronyd chrony systemd-timesyncd ntpd ntpsec ntp; do
        if systemctl is-active --quiet "$candidate" 2>/dev/null; then
            service="$candidate"
            break
        fi
    done

    if [[ "$synchronized" != "yes" ]]; then
        log_error "INFRAGUARD_TIME_SYNC=existing, but the system clock is not synchronised (NTPSynchronized=${synchronized:-unknown}, time service: ${service:-none found}). Fix the existing time service, or install without this option to let InfraGuard set up chrony."
        return 1
    fi

    log_info "Keeping the existing time service (${service:-unknown}, NTP=${ntp_active:-unknown}); the clock is synchronised. Nothing was installed or changed."
}


# The "Bootstrapping host time synchronization" step, for either mode.
bootstrap_time_sync() {
    resolve_time_sync_mode || return 1

    if [[ "$AGENT_TIME_SYNC_MODE" == "existing" ]]; then
        verify_existing_time_sync
        return $?
    fi

    log_info "Time sync: installing and configuring chrony. On Debian/Ubuntu this replaces systemd-timesyncd (they cannot run together). To keep the existing time service, install with INFRAGUARD_TIME_SYNC=existing."
    initialize_time_sync
}


# INFRAGUARD_TIME_SYNC=existing: remove InfraGuard's own time-sync unit
# and script if an earlier chrony-mode install left them, so nothing of
# InfraGuard's steps the clock any more. Both are recovery files, so a
# failed install restores them. chrony itself is not uninstalled.
remove_time_sync_runtime() {
    local file
    local removed=false

    for file in "$TIME_SYNC_UNIT_FILE" "$TIME_SYNC_SCRIPT_FILE"; do
        if [[ -L "$file" ]]; then
            log_error "Unexpected symlink: $file"
            return 1
        fi

        if [[ -f "$file" ]]; then
            rm -f -- "$file" || return 1
            removed=true
        fi
    done

    if [[ "$removed" == "true" ]]; then
        rmdir -- "$TIME_SYNC_INSTALL_DIR" 2>/dev/null || true
        systemctl daemon-reload || return 1
        log_info "Removed InfraGuard's time-sync unit (time sync mode: existing). Installed packages such as chrony were left in place."
    else
        log_info "Time sync mode: existing; no InfraGuard time-sync unit installed."
    fi
}


# Install the Agent's runtime time synchronization components.
install_time_sync_runtime() {
    if [[ "$AGENT_TIME_SYNC_MODE" == "existing" ]]; then
        remove_time_sync_runtime
        return $?
    fi

    local runtime_source="$AGENT_INSTALL_DIR/infraguard-time-sync/time_sync.sh"
    local runtime_target_dir="/usr/local/lib/infraguard-time-sync"
    local runtime_target="$runtime_target_dir/time_sync.sh"

    local unit_source="$AGENT_INSTALL_DIR/systemd/infraguard-time-sync.service"
    local unit_target="/etc/systemd/system/infraguard-time-sync.service"

    if [[ ! -f "$runtime_source" || -L "$runtime_source" ]]; then
        log_error "Invalid runtime time-sync source: $runtime_source"
        return 1
    fi

    if [[ ! -f "$unit_source" || -L "$unit_source" ]]; then
        log_error "Invalid runtime time-sync unit: $unit_source"
        return 1
    fi

    install -d -o root -g root -m 0755 \
        "$runtime_target_dir" || return 1

    install -o root -g root -m 0755 \
        "$runtime_source" "$runtime_target" || return 1

    install -o root -g root -m 0644 \
        "$unit_source" "$unit_target" || return 1

    systemctl daemon-reload || return 1

    log_info "Agent runtime time synchronization installed."
}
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

# Keep install.log bounded: at 1 MB it becomes .1, older files move up,
# and .5 is deleted. Runs once per install, before anything is logged.
INSTALL_LOG_MAX_BYTES=1048576
INSTALL_LOG_KEEP=5

rotate_install_log() {
    local size
    local index

    [[ -f "$INSTALL_LOG" ]] || return 0

    size="$(stat -c '%s' -- "$INSTALL_LOG")" || return 1

    if (( size < INSTALL_LOG_MAX_BYTES )); then
        return 0
    fi

    rm -f -- "$INSTALL_LOG.$INSTALL_LOG_KEEP" || return 1

    for (( index = INSTALL_LOG_KEEP - 1; index >= 1; index-- )); do
        if [[ -f "$INSTALL_LOG.$index" ]]; then
            mv -f -- "$INSTALL_LOG.$index" "$INSTALL_LOG.$((index + 1))" || return 1
        fi
    done

    mv -f -- "$INSTALL_LOG" "$INSTALL_LOG.1"
}

create_log_directory() {
    install -d \
        -o root \
        -g root \
        -m 0750 \
        "$AGENT_LOG_DIR"

    rotate_install_log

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

# Execute an installation step and recover a failed transaction.
run_step() {
    local step_name="$1"
    local exit_code=0

    shift

    CURRENT_STEP="$step_name"

    log_step "$step_name started."

    if "$@"; then
        log_info "$step_name completed successfully."
        CURRENT_STEP=""
        return 0
    else
        exit_code=$?
    fi

    log_error "$step_name failed."
    log_error "Exit code: $exit_code"

    report_installation_failure "$exit_code"

    if [[ "${AGENT_ENROLL_CONFIRMED:-false}" == true ||
          ( -n "${AGENT_ENROLL_FENCE:-}" &&
            ( -e "$AGENT_ENROLL_FENCE" || -L "$AGENT_ENROLL_FENCE" ) ) ]]; then
        log_error "Preserving the Agent identity and installation. Run $AGENT_INSTALL_DIR/agent/enroll.sh --resume as root."
    elif [[ "$TRANSACTION_STARTED" == "true" &&
            "$ROLLBACK_ATTEMPTED" == "false" ]]; then

        if rollback_agent_transaction; then
            log_info "Automatic Agent recovery completed."
        else
            log_error "Automatic Agent recovery was incomplete."
        fi
    fi

    # Preserve the original installation failure code.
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
    log_error "Transaction started: $TRANSACTION_STARTED"
    log_error "Recovery status: $RECOVERY_STATUS"
    log_error "Recovery directory: ${RECOVERY_DIR:-none}"
    log_error "Rollback attempted: $ROLLBACK_ATTEMPTED"
    log_error "Rollback succeeded: $ROLLBACK_SUCCEEDED"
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

# Prepare Agent software, configuration, and persistent state directories.
create_directories() {
    install -d \
        -o root \
        -g root \
        -m 0755 \
        "$(dirname "$AGENT_INSTALL_DIR")" || return 1

    install -d \
        -o "$AGENT_USER" \
        -g "$AGENT_GROUP" \
        -m 0750 \
        "$AGENT_CONFIG_DIR" || return 1

    install -d \
        -o "$AGENT_USER" \
        -g "$AGENT_GROUP" \
        -m 0750 \
        "$AGENT_STATE_DIR" || return 1

    log_info "Agent directories prepared."
}

# Download the versioned Agent release package.
download_package() {
    if [[ -z "$AGENT_PACKAGE_URL" ]]; then
        log_error "AGENT_PACKAGE_URL is not configured."
        return 1
    fi

    TEMP_DIR="$(mktemp -d)" || return 1

    log_info "Downloading Agent package."

    curl \
        --fail \
        --silent \
        --show-error \
        --location \
        --connect-timeout 15 \
        --max-time 180 \
        --output "$TEMP_DIR/$PACKAGE_NAME" \
        "$AGENT_PACKAGE_URL/$PACKAGE_NAME" || return 1

    if [[ ! -s "$TEMP_DIR/$PACKAGE_NAME" ]]; then
        log_error "Downloaded Agent package is empty."
        return 1
    fi

    # Verify the exact archive downloaded for installation. The
    # bootstrap checked its own copy; this download is a separate one.
    if [[ ! "$AGENT_PACKAGE_SHA256" =~ ^[[:xdigit:]]{64}$ ]]; then
        log_error "Valid AGENT_PACKAGE_SHA256 is required."
        return 1
    fi

    if ! printf '%s  %s\n' \
        "$AGENT_PACKAGE_SHA256" "$TEMP_DIR/$PACKAGE_NAME" |
        sha256sum --check --status; then

        log_error "Downloaded Agent package checksum mismatch."
        return 1
    fi

    log_info "Agent package downloaded and SHA-256 verified."
}

# Validate archive structure and member types before extraction.
validate_package() {
    local package_file="$TEMP_DIR/$PACKAGE_NAME"
    local expected_root="infraguard-agent-${AGENT_VERSION}"

    if [[ ! -f "$package_file" || -L "$package_file" ]]; then
        log_error "Agent package is missing or invalid."
        return 1
    fi

    # Python's tarfile reader lets us reject unsafe archive members
    # before GNU tar extracts the package.
    python3 - "$package_file" "$expected_root" <<'PY'
import sys
import tarfile
from pathlib import PurePosixPath

archive_path, expected_root = sys.argv[1:]
seen = set()
version_found = False

try:
    with tarfile.open(archive_path, "r:gz") as archive:
        members = archive.getmembers()

        if not members:
            raise ValueError("Empty Agent package")

        for member in members:
            name = member.name
            path = PurePosixPath(name)
            parts = name.split("/")

            if (
                not name
                or name.startswith("/")
                or "\\" in name
                or any(part in ("", ".", "..") for part in parts)
            ):
                # Permit a conventional trailing slash on directories.
                if not (
                    member.isdir()
                    and name.endswith("/")
                    and all(
                        part not in ("", ".", "..")
                        for part in name[:-1].split("/")
                    )
                ):
                    raise ValueError(f"Unsafe archive path: {name}")

            if path.parts[0] != expected_root:
                raise ValueError(f"Unexpected package root: {name}")

            if not (member.isfile() or member.isdir()):
                raise ValueError(f"Unsupported archive member: {name}")

            normalized = str(path)

            if normalized in seen:
                raise ValueError(f"Duplicate archive member: {name}")

            seen.add(normalized)

            if normalized == f"{expected_root}/VERSION":
                if not member.isfile():
                    raise ValueError("VERSION is not a regular file")
                version_found = True

        if not version_found:
            raise ValueError("Agent VERSION file is missing")

except (tarfile.TarError, OSError, ValueError) as error:
    print(f"ERROR: Invalid Agent package: {error}", file=sys.stderr)
    sys.exit(1)
PY
}

# Extract, validate, and stage Agent software before activation.
prepare_staging_install() {
    local extracted_dir="$TEMP_DIR/infraguard-agent-${AGENT_VERSION}"
    local staging_candidate="$AGENT_INSTALL_DIR.new.$$"

    log_info "Preparing new Agent installation."

    if [[ -e "$staging_candidate" || -L "$staging_candidate" ]]; then
        log_error "Staging destination already exists: $staging_candidate"
        return 1
    fi

    tar -xzf "$TEMP_DIR/$PACKAGE_NAME" \
        -C "$TEMP_DIR" || return 1

    if [[ ! -d "$extracted_dir" || -L "$extracted_dir" ]]; then
        log_error "Extracted Agent directory is invalid."
        return 1
    fi

    if [[ ! -f "$extracted_dir/VERSION" ||
          -L "$extracted_dir/VERSION" ]]; then
        log_error "Agent VERSION file is missing or invalid."
        return 1
    fi

    if [[ "$(cat "$extracted_dir/VERSION")" != "$AGENT_VERSION" ]]; then
        log_error "Agent version mismatch."
        return 1
    fi

    mkdir -- "$staging_candidate" || return 1
    STAGING_DIR="$staging_candidate"

    # Plain recursive copy, not "cp -a": archive mode would also copy
    # the SELinux label of the /tmp workspace (user_tmp_t), which
    # systemd refuses to execute. New files take the label of their
    # destination instead. Ownership and modes are reset below.
    cp -R -- "$extracted_dir/." "$STAGING_DIR/" || return 1

    chown -R root:root -- "$STAGING_DIR" || return 1

    find "$STAGING_DIR" -type d \
        -exec chmod 755 {} + || return 1

    find "$STAGING_DIR" -type f \
        -exec chmod 644 {} + || return 1

    find "$STAGING_DIR" -type f -name '*.sh' \
        -exec chmod 755 {} + || return 1

    log_info "Agent staging installation prepared."
}

# Restore the previous Agent software when a valid backup exists.
rollback_installation() {
    if [[ -z "$BACKUP_DIR" || ! -d "$BACKUP_DIR" ]]; then
        log_error "Rollback unavailable: previous software backup is missing."
        return 1
    fi

    log_info "Restoring previous Agent installation."

    if [[ -e "$AGENT_INSTALL_DIR" ]]; then
        rm -rf -- "$AGENT_INSTALL_DIR" || return 1
    fi

    if mv -- "$BACKUP_DIR" "$AGENT_INSTALL_DIR"; then
        BACKUP_DIR=""
        BACKUP_STATUS="RESTORED"

        log_info "Previous Agent installation restored successfully."
        return 0
    fi

    log_error "Failed to restore previous Agent installation."
    return 1
}
# Remove software created by a failed fresh installation.
rollback_fresh_installation() {
    if [[ "$AGENT_SOFTWARE_WAS_PRESENT" != "false" ]]; then
        log_error "Fresh-install cleanup refused: previous software existed."
        return 1
    fi

    if [[ -L "$AGENT_INSTALL_DIR" ]]; then
        log_error "Fresh-install cleanup refused: installation path is a symlink."
        return 1
    fi

    if [[ -d "$AGENT_INSTALL_DIR" ]]; then
        rm -rf -- "$AGENT_INSTALL_DIR" || return 1
    fi

    AGENT_SOFTWARE_ACTIVATED="false"

    log_info "Failed fresh Agent software installation removed."
}
# Restore the Agent service to its original state.
restore_agent_service_state() {
    local result=0

    systemctl daemon-reload || return 1

    if [[ "$AGENT_SERVICE_WAS_INSTALLED" == "false" ]]; then
        if systemctl is-active --quiet infraguard-agent.service; then
            log_error "Agent service remains active after rollback."
            return 1
        fi

        if systemctl is-enabled --quiet infraguard-agent.service; then
            log_error "Agent service remains enabled after rollback."
            return 1
        fi

        log_info "Original Agent service was absent; inactive state restored."
        return 0
    fi

    if [[ "$AGENT_SERVICE_WAS_ENABLED" == "true" ]]; then
        systemctl enable infraguard-agent.service || result=1
    elif [[ "$AGENT_SERVICE_WAS_ENABLED" == "false" ]]; then
        systemctl disable infraguard-agent.service || result=1
    else
        log_error "Original Agent enablement state is unknown."
        return 1
    fi

    if [[ "$AGENT_SERVICE_WAS_ACTIVE" == "true" ]]; then
        systemctl restart infraguard-agent.service || result=1
    elif [[ "$AGENT_SERVICE_WAS_ACTIVE" == "false" ]]; then
        systemctl stop infraguard-agent.service || result=1
    else
        log_error "Original Agent active state is unknown."
        return 1
    fi

    if (( result != 0 )); then
        log_error "Previous Agent service state restoration failed."
        return 1
    fi

    log_info "Previous Agent service state restored."
}
# Coordinate recovery of software, runtime files, and service state.
rollback_agent_transaction() {
    local result=0

    if [[ "$TRANSACTION_STARTED" != "true" ]]; then
        log_error "Agent rollback refused: transaction was not started."
        return 1
    fi

    ROLLBACK_ATTEMPTED="true"

    log_info "Beginning Agent installation transaction rollback."

    # Stop the potentially activated Agent.
    # A missing unit on a fresh installation is not itself a rollback failure.
    if [[ "$AGENT_SERVICE_WAS_INSTALLED" == "true" ]]; then
        systemctl stop infraguard-agent.service || result=1
    elif [[ "$AGENT_SERVICE_WAS_INSTALLED" == "false" ]]; then
        if systemctl is-active --quiet infraguard-agent.service; then
            systemctl stop infraguard-agent.service || result=1
        fi
    else
        log_error "Original Agent service state is unknown."
        result=1
    fi

    if [[ "$AGENT_SOFTWARE_WAS_PRESENT" == "true" ]]; then
        if [[ "$BACKUP_STATUS" == "CREATED" ]]; then
            rollback_installation || result=1
        elif [[ "$BACKUP_STATUS" != "NOT_CREATED" &&
                "$BACKUP_STATUS" != "RESTORED" ]]; then
            log_error "Unexpected software backup state."
            result=1
        fi
    else
        rollback_fresh_installation || result=1
    fi
    # Undo enablement introduced by a failed fresh installation.
    # Do this before restoring the originally absent unit file.
    if [[ "$AGENT_SERVICE_WAS_INSTALLED" == "false" ]]; then
        systemctl disable infraguard-agent.service || result=1
    fi
    if [[ "$RECOVERY_STATUS" == "CREATED" ]]; then
        restore_external_runtime || result=1
    else
        log_error "External runtime recovery data is unavailable."
        result=1
    fi

    # Do not reactivate a service if software or runtime recovery failed.
    if (( result == 0 )) &&
    [[ "$RECOVERY_STATUS" == "RESTORED" ]]; then
        restore_agent_service_state || result=1
    else
        log_error "Service restoration skipped: rollback is incomplete."
        result=1
    fi

    if (( result != 0 )); then
        log_error "Agent rollback is incomplete. Manual recovery may be required."
        return 1
    fi

    ROLLBACK_SUCCEEDED="true"

    log_info "Agent installation transaction rolled back successfully."
}
# Stage and activate Agent software while retaining the previous version.
install_package() {
    prepare_staging_install || return 1

    BACKUP_DIR="$AGENT_INSTALL_DIR.backup.$$"

    if [[ -e "$BACKUP_DIR" || -L "$BACKUP_DIR" ]]; then
        log_error "Software backup destination already exists: $BACKUP_DIR"
        return 1
    fi

    log_info "Installing Agent package."

    if [[ "$AGENT_SOFTWARE_WAS_PRESENT" == "true" ]]; then
        if ! mv -- "$AGENT_INSTALL_DIR" "$BACKUP_DIR"; then
            log_error "Failed to preserve previous Agent software."
            return 1
        fi

        BACKUP_STATUS="CREATED"
    fi

    if ! mv -- "$STAGING_DIR" "$AGENT_INSTALL_DIR"; then
        log_error "Failed to activate new Agent installation."
        return 1
    fi

    STAGING_DIR=""
    AGENT_SOFTWARE_ACTIVATED="true"

    log_info "Agent software activated; previous version retained."
}

# Initialize Agent identity and credentials while preserving existing state.
initialize_agent() {
    local init_script="$AGENT_INSTALL_DIR/agent/init.sh"

    log_info "Initializing Agent identity and credentials."

    if [[ ! -f "$init_script" || -L "$init_script" ]]; then
        log_error "Agent initialization script is missing or invalid."
        return 1
    fi

    runuser \
        -u "$AGENT_USER" \
        -- \
        env \
        INFRAGUARD_CONFIG_DIR="$AGENT_CONFIG_DIR" \
        "$init_script" || return 1

    log_info "Agent identity and credentials initialized."
}
# Normalize the Master messaging endpoint for Agent HTTP transport.
# Validate and normalize the Master message endpoint.
normalize_master_endpoint() {
    local endpoint="$1"
    local origin
    local path

    [[ -n "$endpoint" ]] || {
        echo "ERROR: Master endpoint is empty." >&2
        return 1
    }

    endpoint="${endpoint%/}"

    if [[ ! "$endpoint" =~ ^https?://([^/?#]+)(/[^?#]*)?$ ]]; then
        echo "ERROR: Invalid Master endpoint URL." >&2
        return 1
    fi

    origin="${BASH_REMATCH[1]}"
    path="${BASH_REMATCH[2]:-}"

    if [[ "$origin" =~ [[:space:]@] ]]; then
        echo "ERROR: Invalid Master endpoint host." >&2
        return 1
    fi

    case "$path" in
        ""|"/api/v1/messages")
            ;;
        *)
            echo "ERROR: Unsupported Master endpoint path: $path" >&2
            return 1
            ;;
    esac

    printf '%s://%s/api/v1/messages\n' \
        "${endpoint%%://*}" \
        "$origin"
}
# Configure and secure the Agent runtime configuration.
configure_runtime() {
    local config_file="$AGENT_CONFIG_DIR/agent.conf"
    local normalized_endpoint

    log_info "Configuring Agent runtime."

    if [[ -L "$config_file" ]]; then
        log_error "Agent configuration path is a symlink."
        return 1
    fi

    if [[ -e "$config_file" && ! -f "$config_file" ]]; then
        log_error "Agent configuration path is not a regular file."
        return 1
    fi

    touch -- "$config_file" || return 1

    if [[ -n "$MASTER_ENDPOINT" ]]; then
        normalized_endpoint="$(
            normalize_master_endpoint "$MASTER_ENDPOINT"
        )" || return 1

        if grep -q '^MASTER_ENDPOINT=' "$config_file"; then
            sed -i \
                "s|^MASTER_ENDPOINT=.*|MASTER_ENDPOINT=$normalized_endpoint|" \
                "$config_file" || return 1
        else
            printf 'MASTER_ENDPOINT=%s\n' "$normalized_endpoint" \
                >> "$config_file" || return 1
        fi
    fi

    if [[ -n "$RUNTIME_INTERVAL" ]]; then
        if ! [[ "$RUNTIME_INTERVAL" =~ ^[0-9]+$ ]] ||
           (( RUNTIME_INTERVAL < 1 )); then
            log_error "RUNTIME_INTERVAL must be a positive integer."
            return 1
        fi

        if grep -q '^RUNTIME_INTERVAL=' "$config_file"; then
            sed -i \
                "s|^RUNTIME_INTERVAL=.*|RUNTIME_INTERVAL=$RUNTIME_INTERVAL|" \
                "$config_file" || return 1
        else
            printf 'RUNTIME_INTERVAL=%s\n' "$RUNTIME_INTERVAL" \
                >> "$config_file" || return 1
        fi
    fi

    if [[ -n "$DIAGNOSTIC_INTERVAL" ]]; then
        if ! [[ "$DIAGNOSTIC_INTERVAL" =~ ^[0-9]+$ ]] ||
           (( DIAGNOSTIC_INTERVAL < 1 )); then
            log_error "DIAGNOSTIC_INTERVAL must be a positive integer."
            return 1
        fi

        if grep -q '^DIAGNOSTIC_INTERVAL=' "$config_file"; then
            sed -i \
                "s|^DIAGNOSTIC_INTERVAL=.*|DIAGNOSTIC_INTERVAL=$DIAGNOSTIC_INTERVAL|" \
                "$config_file" || return 1
        else
            printf 'DIAGNOSTIC_INTERVAL=%s\n' "$DIAGNOSTIC_INTERVAL" \
                >> "$config_file" || return 1
        fi
    fi

    if [[ -n "$AGENT_SERVICES" ]]; then
        # Space-separated entries; each entry is one or more systemd unit
        # names joined by "|". Nothing else is allowed, so the value is
        # safe inside the double quotes systemd's EnvironmentFile reads.
        if ! [[ "$AGENT_SERVICES" =~ ^[A-Za-z0-9@._|-]+(\ [A-Za-z0-9@._|-]+)*$ ]] ||
           [[ "$AGENT_SERVICES" == *"||"* ||
              "$AGENT_SERVICES" =~ (^|\ )\| ||
              "$AGENT_SERVICES" =~ \|(\ |$) ]]; then
            log_error "INFRAGUARD_SERVICES must be unit names separated by spaces, with | between alternatives."
            return 1
        fi

        # The value contains "|", so it cannot go through the sed
        # s|...|...| used above: drop the old line and append the new one.
        sed -i '/^SERVICES=/d' "$config_file" || return 1
        printf 'SERVICES="%s"\n' "$AGENT_SERVICES" >> "$config_file" || return 1
    fi

    # Saved so later upgrades keep the same time-sync mode.
    if [[ -n "${AGENT_TIME_SYNC_MODE:-}" ]]; then
        sed -i '/^TIME_SYNC_MODE=/d' "$config_file" || return 1
        printf 'TIME_SYNC_MODE=%s\n' "$AGENT_TIME_SYNC_MODE" >> "$config_file" || return 1
    fi

    chown -- "$AGENT_USER:$AGENT_GROUP" "$config_file" || return 1
    chmod 600 -- "$config_file" || return 1

    log_info "Agent runtime configuration prepared."
}

# Check an owner-provided PEM file of one to four certificates: a local
# regular file, certificates only (no private key), none expired.
validate_master_ca_source() {
    local source="$1"
    local count
    local work
    local cert

    if [[ "$source" == *://* ]]; then
        log_error "INFRAGUARD_MASTER_CA_FILE must be a local file provisioned by the owner, not a URL."
        return 1
    fi

    if [[ ! -f "$source" || -L "$source" || ! -r "$source" ]]; then
        log_error "INFRAGUARD_MASTER_CA_FILE is not a readable regular file: $source"
        return 1
    fi

    if (( $(stat -c '%s' -- "$source") > 65536 )); then
        log_error "INFRAGUARD_MASTER_CA_FILE is larger than 64 KiB."
        return 1
    fi

    if grep -q 'PRIVATE KEY' -- "$source"; then
        log_error "INFRAGUARD_MASTER_CA_FILE contains a private key; provide only the certificate."
        return 1
    fi

    count="$(grep -c '^-----BEGIN CERTIFICATE-----$' -- "$source")" || count=0

    if (( count < 1 || count > 4 )); then
        log_error "INFRAGUARD_MASTER_CA_FILE must hold one to four PEM certificates (found $count)."
        return 1
    fi

    work="$(mktemp -d)" || return 1

    awk -v dir="$work" '
        /^-----BEGIN CERTIFICATE-----$/ { n++; out = dir "/cert" n ".pem" }
        out { print > out }
        /^-----END CERTIFICATE-----$/ { close(out); out = "" }
    ' "$source" || { rm -rf -- "$work"; return 1; }

    for cert in "$work"/cert*.pem; do
        if ! openssl x509 -in "$cert" -noout >/dev/null 2>&1; then
            rm -rf -- "$work"
            log_error "INFRAGUARD_MASTER_CA_FILE holds a certificate that cannot be read."
            return 1
        fi

        if ! openssl x509 -in "$cert" -noout -checkend 0 >/dev/null 2>&1; then
            rm -rf -- "$work"
            log_error "INFRAGUARD_MASTER_CA_FILE holds an expired certificate."
            return 1
        fi

        log_info "Trusted Master certificate: $(openssl x509 -in "$cert" -noout -subject -enddate -fingerprint -sha256 2>/dev/null | tr '\n' ' ')"
    done

    rm -rf -- "$work"
}

# Write FILE atomically from standard input, root:infraguard 0640.
write_trust_file() {
    local target="$1"
    local temp

    temp="$(mktemp "$AGENT_TLS_DIR/.tmp.XXXXXX")" || return 1

    if ! cat > "$temp" ||
       ! chown root:"$AGENT_GROUP" -- "$temp" ||
       ! chmod 0640 -- "$temp" ||
       ! mv -f -T -- "$temp" "$target"; then
        rm -f -- "$temp"
        return 1
    fi
}

# Provision the Master transport trust read by transport/http.sh:
# $AGENT_TLS_POLICY (ALLOW_PLAIN_HTTP, PIN_SHA256) and $AGENT_TLS_CA.
# Root-owned, readable by the Agent group, never writable by the Agent.
configure_transport_trust() {
    local config_file="$AGENT_CONFIG_DIR/agent.conf"
    local endpoint
    local allow_http=""
    local pins=""
    local line

    endpoint="$(sed -n 's/^MASTER_ENDPOINT=//p' "$config_file" | tail -n 1)"

    if [[ -L "$AGENT_TLS_DIR" || ( -e "$AGENT_TLS_DIR" && ! -d "$AGENT_TLS_DIR" ) ]]; then
        log_error "$AGENT_TLS_DIR is not a directory."
        return 1
    fi

    install -d -o root -g "$AGENT_GROUP" -m 0750 "$AGENT_TLS_DIR" || return 1

    for line in "$AGENT_TLS_POLICY" "$AGENT_TLS_CA"; do
        if [[ -L "$line" || ( -e "$line" && ! -f "$line" ) ]]; then
            log_error "$line is not a regular file."
            return 1
        fi
    done

    if [[ -f "$AGENT_TLS_POLICY" ]]; then
        allow_http="$(sed -n 's/^ALLOW_PLAIN_HTTP=//p' "$AGENT_TLS_POLICY" | tail -n 1)"
        pins="$(sed -n 's/^PIN_SHA256=//p' "$AGENT_TLS_POLICY" | tail -n 1)"
    fi

    case "$ALLOW_PLAIN_HTTP_OPTION" in
        "")
            if [[ "$endpoint" == https://* ]]; then
                # Moving to HTTPS withdraws the plain HTTP permission.
                allow_http="no"
            elif [[ -z "$allow_http" && "$endpoint" == http://* &&
                    "$AGENT_SOFTWARE_WAS_PRESENT" == "true" ]]; then
                # An existing installation from before TLS: keep it
                # working, and say so. Migration: docs/architecture/agent-tls.md.
                allow_http="yes"
                log_info "WARNING: Existing plain HTTP Master endpoint kept (ALLOW_PLAIN_HTTP=yes). Move to HTTPS: docs/architecture/agent-tls.md."
            fi
            ;;
        yes|no)
            allow_http="$ALLOW_PLAIN_HTTP_OPTION"
            ;;
        *)
            log_error "INFRAGUARD_ALLOW_PLAIN_HTTP must be yes or no."
            return 1
            ;;
    esac

    allow_http="${allow_http:-no}"

    if [[ "$endpoint" == http://* && "$allow_http" != yes ]]; then
        log_error "Plain HTTP to the Master needs INFRAGUARD_ALLOW_PLAIN_HTTP=yes (lab or migration only); otherwise use an https:// endpoint with INFRAGUARD_MASTER_CA_FILE."
        return 1
    fi

    case "$MASTER_PIN_OPTION" in
        "")
            ;;
        none)
            pins=""
            ;;
        *)
            if ! [[ "$MASTER_PIN_OPTION" =~ ^[A-Za-z0-9+/]{43}=(,[A-Za-z0-9+/]{43}=)?$ ]]; then
                log_error "INFRAGUARD_MASTER_PIN_SHA256 must be one or two base64 SHA-256 values separated by a comma."
                return 1
            fi
            pins="$MASTER_PIN_OPTION"
            ;;
    esac

    if [[ -n "$MASTER_CA_SOURCE" ]]; then
        validate_master_ca_source "$MASTER_CA_SOURCE" || return 1
        write_trust_file "$AGENT_TLS_CA" < "$MASTER_CA_SOURCE" || return 1
    fi

    if [[ "$endpoint" == https://* && ! -f "$AGENT_TLS_CA" ]]; then
        log_error "An https:// Master endpoint needs the Master certificate: set INFRAGUARD_MASTER_CA_FILE to a local copy provisioned by the owner."
        return 1
    fi

    if [[ "$endpoint" == https://* && -z "$pins" ]]; then
        log_error "An https:// Master endpoint needs INFRAGUARD_MASTER_PIN_SHA256: the base64 SHA-256 of the Master certificate's public key (docs/architecture/agent-tls.md)."
        return 1
    fi

    {
        printf 'ALLOW_PLAIN_HTTP=%s\n' "$allow_http"
        [[ -n "$pins" ]] && printf 'PIN_SHA256=%s\n' "$pins"
        true
    } | write_trust_file "$AGENT_TLS_POLICY" || return 1

    log_info "Master transport: ${endpoint%%://*}$( [[ -n "$pins" ]] && echo ", public key pinned"); plain HTTP allowed: $allow_http."
}

# Install the Agent systemd service definition.
install_systemd_unit() {
    local unit_source="$AGENT_INSTALL_DIR/systemd/infraguard-agent.service"
    local unit_target="/etc/systemd/system/infraguard-agent.service"

    if [[ ! -f "$unit_source" || -L "$unit_source" ]]; then
        log_error "Invalid Agent systemd unit source: $unit_source"
        return 1
    fi

    install -o root -g root -m 0644 \
        "$unit_source" "$unit_target" || return 1

    systemctl daemon-reload || return 1

    log_info "Agent systemd unit installed."
}

# Return success only when SELinux is enabled (enforcing or permissive).
selinux_is_enabled() {
    command -v selinuxenabled >/dev/null 2>&1 && selinuxenabled
}

# Make sure semanage is available; it is not always installed.
ensure_semanage() {
    if command -v semanage >/dev/null 2>&1; then
        return 0
    fi

    case "$PACKAGE_MANAGER" in
        dnf|yum)
            log_info "Installing semanage (policycoreutils-python-utils)."
            "$PACKAGE_MANAGER" install -y \
                policycoreutils-python-utils || return 1
            ;;
        *)
            log_error "semanage is required on SELinux hosts but is missing."
            return 1
            ;;
    esac

    if ! command -v semanage >/dev/null 2>&1; then
        log_error "semanage is still missing after installation."
        return 1
    fi
}

# Give installed files the SELinux labels systemd needs to run the Agent.
#
# Two problems were seen on AlmaLinux 10 with SELinux enforcing:
#   1. Files keeping the /tmp label (user_tmp_t) cannot be executed by
#      systemd: the unit fails with status 203/EXEC.
#   2. With the default /usr/local/lib label (lib_t), systemd runs the
#      Agent in the init_t domain. NoNewPrivileges=true then blocks the
#      domain change some commands need (hostname -> hostname_t), and
#      the Agent exits with 126.
#
# The fix registers runtime.sh as bin_t, the normal type for program
# entry points. The service then runs in unconfined_service_t, the
# standard domain for third-party services, and keeps NoNewPrivileges.
# The rule is stored in the local SELinux policy, so it survives
# reinstalls and full relabels (a one-off chcon would not).
apply_selinux_labels() {
    local runtime_file="$AGENT_INSTALL_DIR/agent/runtime.sh"
    local runtime_label

    if ! selinux_is_enabled; then
        log_info "SELinux is not enabled; file labeling skipped."
        return 0
    fi

    ensure_semanage || return 1

    # "-a" adds a new rule; "-m" updates the rule left by an earlier install.
    if semanage fcontext --list --locallist |
        awk '{print $1}' |
        grep -Fxq -- "$AGENT_SELINUX_ENTRYPOINT_PATTERN"; then

        semanage fcontext --modify --type bin_t \
            "$AGENT_SELINUX_ENTRYPOINT_PATTERN" || return 1
    else
        semanage fcontext --add --type bin_t \
            "$AGENT_SELINUX_ENTRYPOINT_PATTERN" || return 1
    fi

    # Reset every installed file to the label the policy expects.
    restorecon -R -F -- \
        "$AGENT_INSTALL_DIR" \
        "$TIME_SYNC_INSTALL_DIR" \
        /etc/systemd/system/infraguard-agent.service \
        /etc/systemd/system/infraguard-time-sync.service || return 1

    runtime_label="$(stat -c '%C' -- "$runtime_file")" || return 1

    if [[ "$runtime_label" != *:bin_t:* ]]; then
        log_error "Unexpected SELinux label on $runtime_file: $runtime_label"
        return 1
    fi

    log_info "SELinux labels applied ($runtime_file is $runtime_label)."
}

# Enable and activate the installed Agent runtime.
enable_agent_service() {
    if ! grep -q '^MASTER_ENDPOINT=' "$AGENT_CONFIG_DIR/agent.conf"; then
        echo "ERROR: MASTER_ENDPOINT is not configured." >&2
        return 1
    fi

    systemctl enable infraguard-agent.service || return 1

    if systemctl is-active --quiet infraguard-agent.service; then
        echo "Restarting existing Agent service..."
        systemctl restart infraguard-agent.service || return 1
    else
        echo "Starting Agent service..."
        systemctl start infraguard-agent.service || return 1
    fi

    # "is-active" right after start only proves systemd launched the
    # process; a crash-looping Agent also passes it. Watch it for a while.
    echo "Checking that the Agent stays running (${AGENT_SERVICE_SETTLE_SECONDS}s)..."

    if ! verify_agent_service_stable; then
        echo "ERROR: Agent service did not stay running. See $INSTALL_LOG" >&2
        return 1
    fi

    echo "Agent service activated successfully."
}

# Read one systemd property of a unit, e.g. MainPID or NRestarts.
service_property() {
    local unit="$1"
    local property="$2"

    systemctl show --property="$property" --value -- "$unit"
}

# Copy the latest service journal lines into the install log for RCA.
log_service_journal() {
    local unit="$1"

    log_error "Recent journal for $unit:"

    journalctl --unit="$unit" --lines=20 --no-pager \
        >> "$INSTALL_LOG" 2>&1 ||
        log_error "Journal could not be read."
}

# Succeed only if the Agent stays active with the same main process and
# no automatic restarts for AGENT_SERVICE_SETTLE_SECONDS.
# With Restart=on-failure a crashing Agent shows up as a new MainPID, a
# higher NRestarts, or a state other than active/running.
verify_agent_service_stable() {
    local unit="infraguard-agent.service"
    local settle="$AGENT_SERVICE_SETTLE_SECONDS"
    local initial_pid
    local initial_restarts
    local state
    local pid
    local restarts
    local elapsed=0

    if [[ ! "$settle" =~ ^[0-9]+$ ]] || (( settle < 1 )); then
        log_error "INFRAGUARD_SERVICE_SETTLE_SECONDS must be a positive integer."
        return 1
    fi

    initial_pid="$(service_property "$unit" MainPID)" || return 1
    initial_restarts="$(service_property "$unit" NRestarts)" || return 1

    if [[ ! "$initial_pid" =~ ^[1-9][0-9]*$ ]]; then
        log_error "Agent service has no main process after start."
        log_service_journal "$unit"
        return 1
    fi

    while (( elapsed < settle )); do
        sleep 1
        elapsed=$((elapsed + 1))

        state="$(service_property "$unit" ActiveState)/$(service_property "$unit" SubState)"
        pid="$(service_property "$unit" MainPID)"
        restarts="$(service_property "$unit" NRestarts)"

        if [[ "$state" != "active/running" ||
              "$pid" != "$initial_pid" ||
              "$restarts" != "$initial_restarts" ]]; then

            log_error "Agent service is not stable after ${elapsed}s: state=$state pid=$initial_pid->$pid restarts=$initial_restarts->$restarts"
            log_service_journal "$unit"
            return 1
        fi
    done

    log_info "Agent service stayed running for ${settle}s (PID $pid, restarts $restarts)."
}

# Remove verified temporary resources while preserving failed recovery data.
cleanup() {
    local expected_staging="$AGENT_INSTALL_DIR.new.$$"
    local expected_backup="$AGENT_INSTALL_DIR.backup.$$"

    # Remove only this installer's staging directory.
    if [[ -n "$STAGING_DIR" && -e "$STAGING_DIR" ]]; then
        if [[ "$STAGING_DIR" == "$expected_staging" &&
              -d "$STAGING_DIR" &&
              ! -L "$STAGING_DIR" ]]; then

            rm -rf -- "$STAGING_DIR" ||
                log_error "Failed to remove staging directory."
        else
            log_error "Unsafe staging cleanup path: $STAGING_DIR"
        fi
    fi

    # Preserve the previous version unless installation succeeded.
    if [[ -n "$BACKUP_DIR" &&
          ( -e "$BACKUP_DIR" || -L "$BACKUP_DIR" ) ]]; then

        if [[ "$INSTALL_RESULT" == "SUCCESS" &&
              "$BACKUP_DIR" == "$expected_backup" &&
              -d "$BACKUP_DIR" &&
              ! -L "$BACKUP_DIR" ]]; then

            if rm -rf -- "$BACKUP_DIR"; then
                BACKUP_DIR=""
                BACKUP_STATUS="REMOVED"
            else
                log_error "Failed to remove software backup."
            fi
        else
            log_error "Preserving software backup: $BACKUP_DIR"
        fi
    fi

    # The download workspace must be a private temporary directory.
    if [[ -n "$TEMP_DIR" && -d "$TEMP_DIR" &&
          ! -L "$TEMP_DIR" ]]; then
        if [[ "$TEMP_DIR" == /tmp/tmp.* ]]; then
            rm -rf -- "$TEMP_DIR" ||
                log_error "Failed to remove temporary workspace."
        else
            log_error "Unexpected temporary workspace: $TEMP_DIR"
        fi
    fi

    # Preserve external recovery data on any failed installation.
    if [[ -n "$RECOVERY_DIR" && -d "$RECOVERY_DIR" ]]; then
        if [[ "$INSTALL_RESULT" == "SUCCESS" &&
              "$RECOVERY_STATUS" == "CREATED" &&
              ! -L "$RECOVERY_DIR" &&
              "$RECOVERY_DIR" == "$AGENT_RECOVERY_ROOT"/external.* ]]; then

            if rm -rf -- "$RECOVERY_DIR"; then
                RECOVERY_DIR=""
                RECOVERY_STATUS="REMOVED"
            else
                log_error "Failed to remove completed recovery data."
            fi
        else
            log_info "Preserving recovery data: $RECOVERY_DIR"
        fi
    fi
}

# Run the complete Agent installation transaction.
check_enrollment_install() {
    local config_file="$AGENT_CONFIG_DIR/agent.conf"
    case "$AGENT_ENROLL_MODE" in
        ""|prompt) ;;
        *) echo "INFRAGUARD_ENROLL must be unset or prompt." >&2; return 1 ;;
    esac
    # Serialize even normal upgrades, which must never replace a pending
    # installation while an enrollment attempt is in flight.
    exec 9>"$AGENT_ENROLL_LOCK" || return 1
    flock -n 9 || {
        echo "Another Agent installation or enrollment is running." >&2
        return 1
    }
    if [[ -e "$AGENT_ENROLL_FENCE" || -L "$AGENT_ENROLL_FENCE" ]] ||
       { [[ -f "$config_file" && ! -L "$config_file" ]] &&
         grep -qx 'ENROLLMENT_PENDING=1' "$config_file"; }; then
        echo "Agent enrollment is pending. Run $AGENT_INSTALL_DIR/agent/enroll.sh --resume as root." >&2
        return 1
    fi
    if [[ "$AGENT_ENROLL_MODE" == prompt ]]; then
        if [[ -L "$config_file" ]] ||
           { [[ -f "$config_file" ]] && grep -q '^AGENT_ID=' "$config_file"; }; then
            echo "This Agent already has an identity. Use the normal upgrade path." >&2
            return 1
        fi
        if ! { : < /dev/tty; } 2>/dev/null; then
            echo "Enrollment requires a controlling terminal." >&2
            return 1
        fi
        if [[ "$MASTER_ENDPOINT" != https://* ]]; then
            echo "Enrollment requires an HTTPS Master endpoint." >&2
            return 1
        fi
    fi
}

enroll_new_agent() {
    "$AGENT_INSTALL_DIR/agent/enroll.sh" --install || return $?
    AGENT_ENROLL_CONFIRMED=true
}

main() {
    trap cleanup EXIT

    require_root || return $?
    check_enrollment_install || return $?
    create_log_directory || return $?

    log_info "InfraGuard Agent installer started."
    log_info "Version: $AGENT_VERSION"

    run_step "Checking prerequisites" check_prerequisites || return $?

    run_step \
        "Bootstrapping host time synchronization" \
        bootstrap_time_sync || return $?

    run_step "Creating Agent account" create_agent_account || return $?

    run_step "Creating directories" create_directories || return $?

    run_step "Downloading Agent package" download_package || return $?

    run_step "Validating Agent package" validate_package || return $?

    run_step \
        "Preparing Agent installation transaction" \
        begin_agent_transaction || return $?

    run_step "Installing Agent package" install_package || return $?

    run_step \
        "Installing runtime time synchronization" \
        install_time_sync_runtime || return $?

    run_step "Initializing Agent" initialize_agent || return $?

    run_step "Configuring Agent runtime" configure_runtime || return $?

    run_step \
        "Configuring Master transport trust" \
        configure_transport_trust || return $?

    run_step \
        "Installing Agent systemd unit" \
        install_systemd_unit || return $?

    run_step \
        "Applying SELinux file labels" \
        apply_selinux_labels || return $?

    if [[ "$AGENT_ENROLL_MODE" == prompt ]]; then
        run_step "Enrolling Agent" enroll_new_agent || return $?
    fi

    run_step \
        "Enabling Agent service" \
        enable_agent_service || return $?

    if [[ "$AGENT_ENROLL_MODE" == prompt ]]; then
        run_step "Recording Agent enrollment" "$AGENT_INSTALL_DIR/agent/enroll.sh" --finish || return $?
    fi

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
