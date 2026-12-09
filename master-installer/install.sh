#!/bin/bash

# InfraGuard
# Master Bootstrap Installer

set -o errexit
set -o nounset
set -o pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Keep privileged bootstrap state separate from Master application state.
INFRAGUARD_STATE_DIR="/var/lib/infraguard-master-installer"
export INFRAGUARD_STATE_DIR

source "$SCRIPT_DIR/time_sync.sh"
# Opt-in panel provisioning (--with-panel). Sourcing defines functions only.
source "$SCRIPT_DIR/panel_setup.sh"

MASTER_VERSION="${MASTER_VERSION:-0.4.11}"

MASTER_USER="infraguard-master"
MASTER_GROUP="infraguard-master"

MASTER_INSTALL_DIR="${INFRAGUARD_MASTER_INSTALL_DIR:-/usr/local/lib/infraguard-master}"
MASTER_CONFIG_DIR="${INFRAGUARD_MASTER_CONFIG_DIR:-/etc/infraguard-master}"
MASTER_STATE_DIR="${INFRAGUARD_MASTER_STATE_DIR:-/var/lib/infraguard-master}"
# Set only when the state directory is given explicitly. On an upgrade the
# saved master.conf decides (resolve_master_state_dir).
MASTER_STATE_DIR_OVERRIDE="${INFRAGUARD_MASTER_STATE_DIR:-}"
MASTER_LOG_DIR="${INFRAGUARD_MASTER_LOG_DIR:-/var/log/infraguard-master}"
MASTER_SOFTWARE_WAS_PRESENT="unknown"
MASTER_SERVICE_WAS_INSTALLED="unknown"
MASTER_SERVICE_WAS_ACTIVE="unknown"
MASTER_SERVICE_WAS_ENABLED="unknown"
MASTER_CONFIG_WAS_PRESENT="unknown"

INSTALL_LOG="$MASTER_LOG_DIR/install.log"

PACKAGE_NAME="infraguard-master-${MASTER_VERSION}.tar.gz"
MASTER_PACKAGE_URL="${MASTER_PACKAGE_URL:-}"

# How long the Master must stay running, with the same process and no
# automatic restarts, before the installation counts as successful.
# It must be longer than RestartSec=5 in the unit.
MASTER_SERVICE_SETTLE_SECONDS="${INFRAGUARD_SERVICE_SETTLE_SECONDS:-15}"
TIME_SYNC_INSTALL_DIR="/usr/local/lib/infraguard-time-sync"
# How the host keeps time, as for the Agent (installer/install.sh):
# "chrony" (default) installs and configures chrony, which replaces
# systemd-timesyncd on Debian/Ubuntu; "existing" keeps the host's own
# time service untouched. Saved in master.conf as TIME_SYNC_MODE so an
# upgrade keeps the same choice.
MASTER_TIME_SYNC_MODE="${INFRAGUARD_TIME_SYNC:-}"

# Agent-to-Master TLS (docs/architecture/agent-tls.md). The certificate
# and key are local files the owner provisioned on this host; they are
# copied to $MASTER_CONFIG_DIR/tls. Plain HTTP is an explicit lab or
# migration setting. Each value is kept by upgrades that do not set it.
MASTER_TLS_CERT_SOURCE="${INFRAGUARD_MASTER_TLS_CERT:-}"
MASTER_TLS_KEY_SOURCE="${INFRAGUARD_MASTER_TLS_KEY:-}"
MASTER_TLS_PORT_OPTION="${INFRAGUARD_MASTER_TLS_PORT:-}"
MASTER_PLAIN_HTTP_OPTION="${INFRAGUARD_MASTER_PLAIN_HTTP:-}"
MASTER_TLS_DIR="$MASTER_CONFIG_DIR/tls"

TEMP_DIR=""
STAGING_DIR=""
BACKUP_DIR=""
EXTERNAL_BACKUP_DIR=""
EXTERNAL_BACKUP_READY="false"
MASTER_RECOVERY_ROOT="${INFRAGUARD_MASTER_RECOVERY_ROOT:-/var/lib/infraguard-master-installer/recovery}"
MASTER_TIME_SYNC_SCRIPT="${INFRAGUARD_TIME_SYNC_SCRIPT_PATH:-/usr/local/lib/infraguard-time-sync/time_sync.sh}"
MASTER_TIME_SYNC_UNIT="${INFRAGUARD_TIME_SYNC_UNIT_PATH:-/etc/systemd/system/infraguard-time-sync.service}"
MASTER_SYSTEMD_UNIT="${INFRAGUARD_MASTER_UNIT_PATH:-/etc/systemd/system/infraguard-master.service}"
MASTER_LIVENESS_SERVICE_UNIT="${INFRAGUARD_LIVENESS_SERVICE_UNIT_PATH:-/etc/systemd/system/infraguard-fleet-liveness.service}"
MASTER_LIVENESS_TIMER_UNIT="${INFRAGUARD_LIVENESS_TIMER_UNIT_PATH:-/etc/systemd/system/infraguard-fleet-liveness.timer}"
# Alerting (Master 0.4.0): a timer-driven run and the admin command.
MASTER_ALERTS_SERVICE_UNIT="${INFRAGUARD_ALERTS_SERVICE_UNIT_PATH:-/etc/systemd/system/infraguard-alerts.service}"
MASTER_ALERTS_TIMER_UNIT="${INFRAGUARD_ALERTS_TIMER_UNIT_PATH:-/etc/systemd/system/infraguard-alerts.timer}"
# /usr/sbin (Master 0.4.2): on RHEL/AlmaLinux, sudo's secure_path does
# not include /usr/local/sbin, so "sudo infraguard-alerts" was not found.
MASTER_ALERTS_COMMAND="${INFRAGUARD_ALERTS_COMMAND_PATH:-/usr/sbin/infraguard-alerts}"
OLD_ALERTS_COMMAND="/usr/local/sbin/infraguard-alerts"
# Operator API (Master 0.4.5): a Master-local read-only API on a Unix
# socket and the infraguard-operator command. Members of OPERATOR_GROUP
# may use it; they get no access to the bot token or the state files.
# The command is in /usr/bin because operators are ordinary accounts.
MASTER_OPERATOR_SERVICE_UNIT="${INFRAGUARD_OPERATOR_SERVICE_UNIT_PATH:-/etc/systemd/system/infraguard-operator.service}"
MASTER_OPERATOR_COMMAND="${INFRAGUARD_OPERATOR_COMMAND_PATH:-/usr/bin/infraguard-operator}"
# Acknowledge slice: the operator API writes acknowledgements into two
# directories of the state directory (the unit's ReadWritePaths). For a
# state directory other than the default, this drop-in replaces those
# paths; for the default one it is removed.
MASTER_OPERATOR_STATE_DROPIN="${INFRAGUARD_OPERATOR_STATE_DROPIN_PATH:-$MASTER_OPERATOR_SERVICE_UNIT.d/state-paths.conf}"
# Root-side writer of the Telegram settings (panel setup). A socket the
# operator API service connects to; one root process per request.
MASTER_ALERTS_CONFIG_SOCKET_UNIT="${INFRAGUARD_ALERTS_CONFIG_SOCKET_UNIT_PATH:-/etc/systemd/system/infraguard-alerts-config.socket}"
MASTER_ALERTS_CONFIG_SERVICE_UNIT="${INFRAGUARD_ALERTS_CONFIG_SERVICE_UNIT_PATH:-/etc/systemd/system/infraguard-alerts-config@.service}"
ALERTS_CONFIG_SOCKET_WAS_ENABLED="unknown"
ALERTS_CONFIG_SOCKET_WAS_ACTIVE="unknown"
DEFAULT_MASTER_STATE_DIR="/var/lib/infraguard-master"
OPERATOR_GROUP="infraguard-operator"
OPERATOR_SOCKET="${INFRAGUARD_OPERATOR_SOCKET:-/run/infraguard-operator/operator.sock}"
# Seconds to wait for the operator API's socket after starting it.
OPERATOR_START_SECONDS="${INFRAGUARD_OPERATOR_START_SECONDS:-10}"
# Host firewall (Master 0.4.2): "auto" opens the Master's port when
# firewalld or an active ufw is running; "no" leaves the firewall alone.
MASTER_FIREWALL="${INFRAGUARD_FIREWALL:-auto}"
FIREWALL_RECORD="$MASTER_CONFIG_DIR/firewall-ports"
FIREWALL_OPENED=()
ALERTING_CONFIG_WAS_PRESENT="unknown"

# Original state of the fleet liveness and alerting timers, restored on
# rollback.
LIVENESS_TIMER_WAS_ENABLED="unknown"
LIVENESS_TIMER_WAS_ACTIVE="unknown"
ALERTS_TIMER_WAS_ENABLED="unknown"
ALERTS_TIMER_WAS_ACTIVE="unknown"
OPERATOR_SERVICE_WAS_ENABLED="unknown"
OPERATOR_SERVICE_WAS_ACTIVE="unknown"

# SELinux file-context rule for the liveness script that systemd starts
# directly. See apply_selinux_labels() for why it must be bin_t.
LIVENESS_SELINUX_ENTRYPOINT_PATTERN='/usr/local/lib/infraguard-master/master/fleet_liveness\.sh'

CURRENT_STEP=""
INSTALL_RESULT="FAILED"
BACKUP_STATUS="NOT_CREATED"
# Track the original Master installation and systemd state.
TRANSACTION_STARTED="false"
ROLLBACK_ATTEMPTED="false"
ROLLBACK_SUCCEEDED="false"

MASTER_SOFTWARE_WAS_PRESENT="unknown"
MASTER_SERVICE_WAS_INSTALLED="unknown"
MASTER_SERVICE_WAS_ACTIVE="unknown"
MASTER_SERVICE_WAS_ENABLED="unknown"
validate_recovery_ancestors() {
    # Reject symlinks in any component of an absolute recovery path.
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
validate_recovery_directory() {
    # Require a root-owned private recovery directory.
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
backup_external_runtime() {
    # Keep installer recovery data outside service-writable application state.
    local recovery_root="$MASTER_RECOVERY_ROOT"
    local recovery_parent

    recovery_parent="$(dirname -- "$recovery_root")" || return 1
    # Validate all recovery path components before creating directories.
    validate_recovery_ancestors "$recovery_root" || return 1
    # Reject symlinked recovery directories before creating backup data.
    if [[ -L "$recovery_parent" || -L "$recovery_root" ]]; then
        log_error "Recovery path contains a symlink."
        return 1
    fi
    # Reject existing recovery paths that are not directories.
    if [[ -e "$recovery_parent" && ! -d "$recovery_parent" ]]; then
        log_error "Recovery parent exists but is not a directory."
        return 1
    fi

    if [[ -e "$recovery_root" && ! -d "$recovery_root" ]]; then
        log_error "Recovery root exists but is not a directory."
        return 1
    fi
    # Protect both the recovery parent and the recovery directory.
    install -d -o root -g root -m 0700 "$recovery_parent" || return 1
    install -d -o root -g root -m 0700 "$recovery_root" || return 1
    # Verify the recovery directories before writing backup data.
    validate_recovery_directory "$recovery_parent" || return 1
    validate_recovery_directory "$recovery_root" || return 1
    EXTERNAL_BACKUP_READY="false"
    EXTERNAL_BACKUP_DIR="$(mktemp -d "$recovery_root/external.XXXXXXXX")" ||
        return 1

    chmod 0700 "$EXTERNAL_BACKUP_DIR" || return 1

    local files=(
        "$MASTER_TIME_SYNC_SCRIPT"
        "$MASTER_TIME_SYNC_UNIT"
        "$MASTER_SYSTEMD_UNIT"
        "$MASTER_LIVENESS_SERVICE_UNIT"
        "$MASTER_LIVENESS_TIMER_UNIT"
        "$MASTER_ALERTS_SERVICE_UNIT"
        "$MASTER_ALERTS_TIMER_UNIT"
        "$MASTER_ALERTS_COMMAND"
        "$MASTER_OPERATOR_SERVICE_UNIT"
        "$MASTER_OPERATOR_COMMAND"
        "$MASTER_OPERATOR_STATE_DROPIN"
        "$MASTER_CONFIG_DIR/master.conf"
        "$MASTER_CONFIG_DIR/tls/receiver.crt"
        "$MASTER_CONFIG_DIR/tls/receiver.key"
        "$MASTER_ALERTS_CONFIG_SOCKET_UNIT"
        "$MASTER_ALERTS_CONFIG_SERVICE_UNIT"
    )

    local file
    local backup_target
    local manifest="$EXTERNAL_BACKUP_DIR/files.manifest"
    local checksums="$EXTERNAL_BACKUP_DIR/files.sha256"

    : > "$manifest" || return 1
    : > "$checksums" || return 1

    for file in "${files[@]}"; do
        if [[ -f "$file" ]]; then
            backup_target="$EXTERNAL_BACKUP_DIR$file"

            mkdir -p "$(dirname "$backup_target")" || return 1
            cp -p "$file" "$backup_target" || return 1

            # Record the checksum of the preserved backup copy.
            (
                cd "$EXTERNAL_BACKUP_DIR" || exit 1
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

    EXTERNAL_BACKUP_READY="true"

    log_info "External Master runtime backup prepared: $EXTERNAL_BACKUP_DIR"
}
restore_external_runtime() {
    # Validate the backup manifest before restoring external runtime files.
    if [[ "$EXTERNAL_BACKUP_READY" != "true" ]] ||
       [[ -z "$EXTERNAL_BACKUP_DIR" ]] ||
       [[ ! -d "$EXTERNAL_BACKUP_DIR" ]]; then
        log_error "External runtime backup is unavailable."
        return 1
    fi

    local manifest="$EXTERNAL_BACKUP_DIR/files.manifest"

    if [[ ! -f "$manifest" ]]; then
        log_error "External runtime backup manifest is missing."
        return 1
    fi

    local files=(
        "$MASTER_TIME_SYNC_SCRIPT"
        "$MASTER_TIME_SYNC_UNIT"
        "$MASTER_SYSTEMD_UNIT"
        "$MASTER_LIVENESS_SERVICE_UNIT"
        "$MASTER_LIVENESS_TIMER_UNIT"
        "$MASTER_ALERTS_SERVICE_UNIT"
        "$MASTER_ALERTS_TIMER_UNIT"
        "$MASTER_ALERTS_COMMAND"
        "$MASTER_OPERATOR_SERVICE_UNIT"
        "$MASTER_OPERATOR_COMMAND"
        "$MASTER_OPERATOR_STATE_DROPIN"
        "$MASTER_CONFIG_DIR/master.conf"
        "$MASTER_CONFIG_DIR/tls/receiver.crt"
        "$MASTER_CONFIG_DIR/tls/receiver.key"
        "$MASTER_ALERTS_CONFIG_SOCKET_UNIT"
        "$MASTER_ALERTS_CONFIG_SERVICE_UNIT"
    )

    local file
    local status
    local backup_source
    local entry
    local index
    local -a statuses=()
    local -a manifest_entries=()

    # Read the complete manifest before modifying external runtime files.
    mapfile -t manifest_entries < "$manifest" || return 1

    if [[ "${#manifest_entries[@]}" -ne "${#files[@]}" ]]; then
        log_error "Unexpected number of backup manifest entries."
        return 1
    fi

    # Validate each entry against its expected file and backup copy.
    for index in "${!files[@]}"; do
        file="${files[$index]}"
        entry="${manifest_entries[$index]}"

        if [[ "$entry" == "PRESENT $file" ]]; then
            status="PRESENT"
            backup_source="$EXTERNAL_BACKUP_DIR$file"

            if [[ ! -f "$backup_source" ]] || [[ -L "$backup_source" ]]; then
                log_error "Required backup file is missing or invalid: $file"
                return 1
            fi
        elif [[ "$entry" == "ABSENT $file" ]]; then
            status="ABSENT"
        else
            log_error "Invalid backup manifest entry: $file"
            return 1
        fi

        statuses+=("$status")
    done
    # Verify backup integrity before modifying runtime files.
    local checksums="$EXTERNAL_BACKUP_DIR/files.sha256"

    if [[ ! -f "$checksums" ]] || [[ -L "$checksums" ]]; then
        log_error "External runtime backup checksums are missing or invalid."
        return 1
    fi

    local -a checksum_entries=()
    mapfile -t checksum_entries < "$checksums" || return 1

    local expected_checksum_count=0

    for status in "${statuses[@]}"; do
        if [[ "$status" == "PRESENT" ]]; then
            ((expected_checksum_count += 1))
        fi
    done

    if [[ "${#checksum_entries[@]}" -ne "$expected_checksum_count" ]]; then
        log_error "Unexpected number of backup checksum entries."
        return 1
    fi
    # Ensure checksum records reference exactly the expected backup files.
    local checksum_index=0
    local checksum_entry
    local expected_path

    for index in "${!files[@]}"; do
        if [[ "${statuses[$index]}" != "PRESENT" ]]; then
            continue
        fi

        expected_path="${files[$index]#/}"
        checksum_entry="${checksum_entries[$checksum_index]}"

        if [[ ! "$checksum_entry" =~ ^[[:xdigit:]]{64}\ \  ]] ||
           [[ "${checksum_entry:66}" != "$expected_path" ]]; then
            log_error "Invalid backup checksum entry: $expected_path"
            return 1
        fi

        ((checksum_index += 1))
    done
    # An empty checksum file is valid when all original files were absent.
    if [[ "$expected_checksum_count" -gt 0 ]]; then
        if ! (
            cd "$EXTERNAL_BACKUP_DIR" || exit 1
            sha256sum --check --status -- "$checksums"
        ); then
            log_error "External runtime backup checksum verification failed."
            return 1
        fi
    fi
    # Apply the validated backup.
    for index in "${!files[@]}"; do
        file="${files[$index]}"
        status="${statuses[$index]}"

        if [[ "$status" == "PRESENT" ]]; then
            backup_source="$EXTERNAL_BACKUP_DIR$file"

            install -d "$(dirname "$file")" || return 1
            cp -p "$backup_source" "$file" || return 1
        else
            rm -f "$file" || return 1
        fi
    done

    systemctl daemon-reload || return 1

    log_info "External Master runtime files restored."
}
# The state directory the installed services will use. receiver.py (and
# through it the operator API and alerting) reads MASTER_STATE_DIR from
# master.conf: the last such line, key and value trimmed. A missing key
# means the default; a key that is present keeps its value, even empty.
# An existing master.conf is kept on upgrade, so:
# - with master.conf: its value is used, or the default when the key is
#   absent. An empty or invalid saved value is refused, and so is an
#   explicit INFRAGUARD_MASTER_STATE_DIR that differs: the services would
#   keep using the saved directory, and the installer does not move state;
# - without (fresh install): the explicit value, else the default; it is
#   then written to the new master.conf.
# Every path must be one a systemd unit can hold as written: absolute,
# plain characters, no ".." component (see install_operator_state_dropin).
# This runs as the first step, before anything is installed or changed
# (only the installer's own log exists by then).
resolve_master_state_dir() {
    local config_file="$MASTER_CONFIG_DIR/master.conf"
    local saved
    local effective

    if [[ -L "$config_file" ]]; then
        log_error "Master configuration path is a symlink."
        return 1
    fi

    if [[ -e "$config_file" && ! -f "$config_file" ]]; then
        log_error "Unsupported Master configuration file type."
        return 1
    fi

    if [[ -f "$config_file" ]]; then
        # "found:<value>" for the last MASTER_STATE_DIR line, "missing" when none.
        saved="$(awk '
            { line = $0; sub(/^[ \t\r]+/, "", line); sub(/[ \t\r]+$/, "", line) }
            line == "" || substr(line, 1, 1) == "#" || index(line, "=") == 0 { next }
            {
                key = substr(line, 1, index(line, "=") - 1)
                value = substr(line, index(line, "=") + 1)
                sub(/[ \t]+$/, "", key); sub(/^[ \t]+/, "", value)
                if (key == "MASTER_STATE_DIR") { found = 1; last = value }
            }
            END { if (found) print "found:" last; else print "missing" }' "$config_file")" || {
            log_error "Cannot read $config_file."
            return 1
        }

        case "$saved" in
            missing)
                effective="$DEFAULT_MASTER_STATE_DIR"
                ;;
            found:)
                log_error "MASTER_STATE_DIR is empty in $config_file; the installed services would use an empty path. Set it to the state directory (default $DEFAULT_MASTER_STATE_DIR) or remove the line."
                return 1
                ;;
            found:*)
                effective="${saved#found:}"
                ;;
            *)
                log_error "Cannot read MASTER_STATE_DIR from $config_file."
                return 1
                ;;
        esac

        if [[ -n "$MASTER_STATE_DIR_OVERRIDE" && "$MASTER_STATE_DIR_OVERRIDE" != "$effective" ]]; then
            log_error "INFRAGUARD_MASTER_STATE_DIR=$MASTER_STATE_DIR_OVERRIDE differs from the state directory in $config_file ($effective). The installed services keep using $effective; the installer does not move state. Run without the override, or change master.conf first."
            return 1
        fi
    else
        effective="${MASTER_STATE_DIR_OVERRIDE:-$DEFAULT_MASTER_STATE_DIR}"
    fi

    if ! valid_state_dir "$effective"; then
        log_error "Unsupported Master state directory: '$effective' (an absolute path in canonical form: components of letters, digits, '.', '_' and '-', no '.' or '..' component, no repeated or trailing '/')."
        return 1
    fi

    # The installer runs install -d -o infraguard-master on this path, as
    # root: never on the filesystem root, under any spelling or link.
    if ! state_dir_target_safe "$effective"; then
        return 1
    fi

    MASTER_STATE_DIR="$effective"
    log_info "Master state directory: $MASTER_STATE_DIR"
}


# A state directory usable everywhere the installer writes it, including
# the operator unit's ReadWritePaths, spelled canonically: absolute, one
# or more components of [A-Za-z0-9._-], no empty component (so no "//"
# and no trailing "/"), and no "." or ".." component. Every spelling of
# the filesystem root ("/", "/.", "/./", "//", "/a/..") is therefore
# refused here, before anything is resolved.
valid_state_dir() {
    [[ "$1" =~ ^(/[A-Za-z0-9._-]+)+$ ]] || return 1
    [[ "$1/" != */./* && "$1/" != */../* ]] || return 1
}


# The state directory must not lead the installer's root-run chown and
# chmod (install -d -o ... -m 0750) anywhere else: refused when the path
# itself is a symbolic link (install -d would change the link's target),
# and when it resolves, through any link in its ancestors, to the
# filesystem root. Logs the reason.
state_dir_target_safe() {
    local resolved

    if [[ -L "$1" ]]; then
        log_error "Master state directory $1 is a symbolic link; the installer would change ownership and mode of its target. Use the real directory."
        return 1
    fi

    resolved="$(realpath -m -- "$1" 2>/dev/null)" || {
        log_error "Cannot resolve the Master state directory $1."
        return 1
    }

    if [[ -z "$resolved" || "$resolved" == "/" ]]; then
        log_error "Master state directory $1 resolves to the filesystem root."
        return 1
    fi
}


# Decide the time-sync mode: the installer option, else the mode saved
# in master.conf by an earlier install, else chrony.
resolve_time_sync_mode() {
    local saved=""
    local config_file="$MASTER_CONFIG_DIR/master.conf"

    if [[ -z "$MASTER_TIME_SYNC_MODE" && -f "$config_file" && ! -L "$config_file" ]]; then
        saved="$(grep -m1 '^TIME_SYNC_MODE=' "$config_file" 2>/dev/null)" || true
        MASTER_TIME_SYNC_MODE="${saved#TIME_SYNC_MODE=}"
    fi

    MASTER_TIME_SYNC_MODE="${MASTER_TIME_SYNC_MODE:-chrony}"

    case "$MASTER_TIME_SYNC_MODE" in
        chrony|existing)
            ;;
        *)
            log_error "INFRAGUARD_TIME_SYNC must be chrony or existing (got '$MASTER_TIME_SYNC_MODE')."
            return 1
            ;;
    esac
}


# INFRAGUARD_TIME_SYNC=existing: change nothing, but the clock must
# already be synchronised. The Master rejects Agent messages more than
# 5 minutes away from its own clock, so a wrong Master clock rejects the
# whole fleet.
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

    if [[ "$MASTER_TIME_SYNC_MODE" == "existing" ]]; then
        verify_existing_time_sync
        return $?
    fi

    log_info "Time sync: installing and configuring chrony. On Debian/Ubuntu this replaces systemd-timesyncd (they cannot run together). To keep the existing time service, install with INFRAGUARD_TIME_SYNC=existing."
    initialize_time_sync
}


# INFRAGUARD_TIME_SYNC=existing: remove InfraGuard's own time-sync unit
# and script if an earlier chrony-mode install left them. Both are in the
# external runtime backup, so a failed install restores them. chrony
# itself is not uninstalled.
remove_time_sync_runtime() {
    local file
    local removed=false

    for file in "$MASTER_TIME_SYNC_UNIT" "$MASTER_TIME_SYNC_SCRIPT"; do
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
        rmdir -- "$(dirname "$MASTER_TIME_SYNC_SCRIPT")" 2>/dev/null || true
        systemctl daemon-reload || return 1
        log_info "Removed InfraGuard's time-sync unit (time sync mode: existing). Installed packages such as chrony were left in place."
    else
        log_info "Time sync mode: existing; no InfraGuard time-sync unit installed."
    fi
}


install_time_sync_runtime() {
    if [[ "${MASTER_TIME_SYNC_MODE:-chrony}" == "existing" ]]; then
        remove_time_sync_runtime
        return $?
    fi

    local runtime_source="$MASTER_INSTALL_DIR/infraguard-time-sync/time_sync.sh"
    local runtime_target_dir="/usr/local/lib/infraguard-time-sync"
    local runtime_target="$runtime_target_dir/time_sync.sh"

    local unit_source="$MASTER_INSTALL_DIR/systemd/infraguard-time-sync.service"
    local unit_target="/etc/systemd/system/infraguard-time-sync.service"

    if [[ ! -f "$runtime_source" ]]; then
        echo "ERROR: Runtime time-sync script not found: $runtime_source" >&2
        return 1
    fi

    if [[ ! -f "$unit_source" ]]; then
        echo "ERROR: Runtime time-sync systemd unit not found: $unit_source" >&2
        return 1
    fi

    install -d \
        -o root \
        -g root \
        -m 0755 \
        "$runtime_target_dir"

    install \
        -o root \
        -g root \
        -m 0755 \
        "$runtime_source" \
        "$runtime_target"

    install \
        -o root \
        -g root \
        -m 0644 \
        "$unit_source" \
        "$unit_target"

    systemctl daemon-reload

    echo "InfraGuard runtime time-sync service installed."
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
    log_message "INFO" "$1"
}


log_error() {
    log_message "ERROR" "$1"
}


log_step() {
    log_message "STEP" "$1"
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
        "$MASTER_LOG_DIR"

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

    detect_package_manager || return 1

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
        sha256sum
        grep
        awk
        mktemp
        find
        getent
        systemctl
        flock
        jq
    )

    local command
    local missing=()

    # Tools a minimal image may lack (AlmaLinux minimal has no openssl
    # command) are installed from the distribution, as the Agent
    # installer does; anything else missing stops the installation.
    # jq: the domain monitoring backend (master/domain-backend.sh).
    local -A packages=([openssl]=openssl [curl]=curl [tar]=tar [flock]=util-linux [jq]=jq)

    for command in "${required_commands[@]}"; do
        command -v "$command" >/dev/null 2>&1 || missing+=("$command")
    done

    for command in "${missing[@]}"; do
        if [[ -z "${packages[$command]:-}" ]]; then
            echo "ERROR: Required command not found: $command" >&2
            return 1
        fi

        echo "Installing missing package: ${packages[$command]}"
        log_info "Installing missing package: ${packages[$command]}"

        if [[ "$PACKAGE_MANAGER" == "apt-get" ]]; then
            DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${packages[$command]}" >/dev/null || return 1
        else
            "$PACKAGE_MANAGER" install -y -q "${packages[$command]}" >/dev/null || return 1
        fi

        if ! command -v "$command" >/dev/null 2>&1; then
            echo "ERROR: $command still not found after installing ${packages[$command]}." >&2
            return 1
        fi
    done

    if [[ "$MASTER_FIREWALL" != "auto" && "$MASTER_FIREWALL" != "no" ]]; then
        echo "ERROR: INFRAGUARD_FIREWALL must be auto or no." >&2
        return 1
    fi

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

    # The operator API's group (Master 0.4.5). Created empty: an admin
    # adds operator accounts with usermod -aG. Like the Master user and
    # group, it is kept if an installation is rolled back.
    if getent group "$OPERATOR_GROUP" >/dev/null 2>&1; then
        echo "Operator group already exists: $OPERATOR_GROUP"
    else
        groupadd --system "$OPERATOR_GROUP" || return 1
        echo "Created operator group: $OPERATOR_GROUP"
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

    # Lock shared by the receiver and the fleet liveness timer so they
    # never rewrite the same registry record at the same time.
    if [[ ! -e "$MASTER_STATE_DIR/registry.lock" ]]; then
        install -o "$MASTER_USER" -g "$MASTER_GROUP" -m 0640 \
            /dev/null "$MASTER_STATE_DIR/registry.lock"
    fi

    install -d \
        -o "$MASTER_USER" \
        -g "$MASTER_GROUP" \
        -m 0750 \
        "$MASTER_LOG_DIR"

    provision_operator_state || return 1
}


# The alert state the operator API writes (acknowledge slice): the open
# incidents and audit directories (its only ReadWritePaths, which must
# exist before it starts) and the engine lock it takes. Created as the
# Master account, never as root: these paths are inside a directory that
# account owns, so root never follows a link placed there. An existing
# lock is kept (the engine and the API lock the same inode); a link or a
# non-directory at any of these paths stops the installation.
provision_operator_state() {
    local alerts="$MASTER_STATE_DIR/alerts"
    local enrollment="$MASTER_STATE_DIR/enrollment"
    local path

    for path in "$alerts" "$alerts/incidents" "$alerts/incidents/open" "$alerts/audit" "$alerts/tests" "$enrollment" "$enrollment/sessions"; do
        if [[ -L "$path" ]] || [[ -e "$path" && ! -d "$path" ]]; then
            log_error "Unexpected file type at $path (expected a directory)."
            return 1
        fi
    done
    if [[ -L "$alerts/run.lock" ]] || [[ -e "$alerts/run.lock" && ! -f "$alerts/run.lock" ]]; then
        log_error "Unexpected file type at $alerts/run.lock (expected a regular file)."
        return 1
    fi

    runuser -u "$MASTER_USER" -- sh -c '
        umask 027
        mkdir -p -- "$1/incidents/open" "$1/audit" "$1/tests" &&
        chmod 0750 -- "$1" "$1/incidents" "$1/incidents/open" "$1/audit" "$1/tests" &&
        { [ -e "$1/run.lock" ] || : > "$1/run.lock"; } &&
        mkdir -p -- "$2/sessions" && chmod 0750 -- "$2" && chmod 0700 -- "$2/sessions"' sh "$alerts" "$enrollment" || {
        log_error "Could not provision the operator API state in $alerts."
        return 1
    }
    log_info "Operator API state provisioned: $alerts (incidents/open, audit, run.lock)."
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
        --output "$package_file" || return 1

    # Verify the exact archive downloaded for installation.
    if [[ -n "${MASTER_PACKAGE_SHA256:-}" ]]; then
        if [[ ! "$MASTER_PACKAGE_SHA256" =~ ^[[:xdigit:]]{64}$ ]]; then
            log_error "Invalid expected Master package SHA-256."
            return 1
        fi

        if ! printf '%s  %s\n' \
            "$MASTER_PACKAGE_SHA256" "$package_file" |
            sha256sum --check --status; then

            log_error "Downloaded Master package checksum mismatch."
            return 1
        fi

        log_info "Downloaded Master package SHA-256 verified."
    else
        log_error "MASTER_PACKAGE_SHA256 is required."
        return 1
    fi
    echo "Package downloaded."

    MASTER_PACKAGE_FILE="$package_file"
}


validate_package() {
    # Validate the complete Master archive before extraction.

    local package_file="$MASTER_PACKAGE_FILE"
    local expected_root="infraguard-master-${MASTER_VERSION}"

    if [[ ! -f "$package_file" || -L "$package_file" ]]; then
        log_error "Master package is missing or invalid."
        return 1
    fi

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
            raise ValueError("Empty Master package")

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
            raise ValueError("Master VERSION file is missing")

except (tarfile.TarError, OSError, ValueError) as error:
    print(f"ERROR: Invalid Master package: {error}", file=sys.stderr)
    sys.exit(1)
PY
}


prepare_staging_install() {
    # Extract the validated Master package into a private workspace
    # before activating it.

    local extracted_dir="$TEMP_DIR/infraguard-master-${MASTER_VERSION}"
    local staging_candidate="$MASTER_INSTALL_DIR.new.$$"

    log_info "Preparing new Master installation."

    if [[ -e "$staging_candidate" || -L "$staging_candidate" ]]; then
        log_error "Master staging destination already exists."
        return 1
    fi

    if [[ -e "$extracted_dir" || -L "$extracted_dir" ]]; then
        log_error "Master extraction destination already exists."
        return 1
    fi

    tar -xzf "$MASTER_PACKAGE_FILE" \
        -C "$TEMP_DIR" || return 1

    if [[ ! -d "$extracted_dir" || -L "$extracted_dir" ]]; then
        log_error "Extracted Master directory is invalid."
        return 1
    fi

    if [[ ! -f "$extracted_dir/VERSION" ||
          -L "$extracted_dir/VERSION" ]]; then
        log_error "Master VERSION file is missing or invalid."
        return 1
    fi

    if [[ "$(cat "$extracted_dir/VERSION")" != "$MASTER_VERSION" ]]; then
        log_error "Master package version mismatch."
        return 1
    fi

    mkdir -m 0700 -- "$staging_candidate" || return 1
    STAGING_DIR="$staging_candidate"

    # Plain recursive copy, not "cp -a": archive mode would also copy
    # the SELinux label of the /tmp workspace (user_tmp_t). New files
    # take the label of their destination instead. Ownership and modes
    # are reset below.
    cp -R -- "$extracted_dir/." "$STAGING_DIR/" || return 1

    chown -R root:root -- "$STAGING_DIR" || return 1

    find "$STAGING_DIR" -type d \
        -exec chmod 755 {} + || return 1

    find "$STAGING_DIR" -type f \
        -exec chmod 644 {} + || return 1

    find "$STAGING_DIR" -type f -name '*.sh' \
        -exec chmod 755 {} + || return 1

    log_info "Master staging installation prepared."
}

begin_master_transaction() {
    # Record the original Master installation and service state
    # before modifying the installed runtime.

    local load_state
    local enable_state
    local config_file="$MASTER_CONFIG_DIR/master.conf"

    if [[ -e "$MASTER_INSTALL_DIR" || -L "$MASTER_INSTALL_DIR" ]]; then

        if [[ ! -d "$MASTER_INSTALL_DIR" ||
              -L "$MASTER_INSTALL_DIR" ]]; then
            log_error "Existing Master installation path is unsafe."
            return 1
        fi

        MASTER_SOFTWARE_WAS_PRESENT="true"
    else
        MASTER_SOFTWARE_WAS_PRESENT="false"
    fi

    # Determine whether the Master systemd unit originally existed.
    load_state="$(
        systemctl show \
            --property=LoadState \
            --value infraguard-master.service
    )" || return 1

    case "$load_state" in
        loaded)
            MASTER_SERVICE_WAS_INSTALLED="true"
            ;;
        not-found)
            MASTER_SERVICE_WAS_INSTALLED="false"
            ;;
        *)
            log_error "Unsupported original Master unit state: $load_state"
            return 1
            ;;
    esac

    if systemctl is-active --quiet infraguard-master.service; then
        MASTER_SERVICE_WAS_ACTIVE="true"
    else
        MASTER_SERVICE_WAS_ACTIVE="false"
    fi

    if [[ "$MASTER_SERVICE_WAS_INSTALLED" == "false" ]]; then
        MASTER_SERVICE_WAS_ENABLED="false"
    else
        enable_state="$(
            systemctl is-enabled infraguard-master.service 2>/dev/null
        )" || true

        case "$enable_state" in
            enabled)
                MASTER_SERVICE_WAS_ENABLED="true"
                ;;
            disabled)
                MASTER_SERVICE_WAS_ENABLED="false"
                ;;
            *)
                log_error "Unsupported original Master enable state: $enable_state"
                return 1
                ;;
        esac
    fi

    # Record the fleet liveness timer state. A timer that was never
    # installed reports neither enabled nor active, which is "false".
    if systemctl is-enabled --quiet infraguard-fleet-liveness.timer 2>/dev/null; then
        LIVENESS_TIMER_WAS_ENABLED="true"
    else
        LIVENESS_TIMER_WAS_ENABLED="false"
    fi

    if systemctl is-active --quiet infraguard-fleet-liveness.timer; then
        LIVENESS_TIMER_WAS_ACTIVE="true"
    else
        LIVENESS_TIMER_WAS_ACTIVE="false"
    fi

    # The alerting timer, the same way (absent before Master 0.4.0).
    if systemctl is-enabled --quiet infraguard-alerts.timer 2>/dev/null; then
        ALERTS_TIMER_WAS_ENABLED="true"
    else
        ALERTS_TIMER_WAS_ENABLED="false"
    fi

    if systemctl is-active --quiet infraguard-alerts.timer; then
        ALERTS_TIMER_WAS_ACTIVE="true"
    else
        ALERTS_TIMER_WAS_ACTIVE="false"
    fi

    if systemctl is-enabled --quiet infraguard-alerts-config.socket 2>/dev/null; then
        ALERTS_CONFIG_SOCKET_WAS_ENABLED="true"
    else
        ALERTS_CONFIG_SOCKET_WAS_ENABLED="false"
    fi

    if systemctl is-active --quiet infraguard-alerts-config.socket 2>/dev/null; then
        ALERTS_CONFIG_SOCKET_WAS_ACTIVE="true"
    else
        ALERTS_CONFIG_SOCKET_WAS_ACTIVE="false"
    fi

    # The operator API service (absent before Master 0.4.5).
    if systemctl is-enabled --quiet infraguard-operator.service 2>/dev/null; then
        OPERATOR_SERVICE_WAS_ENABLED="true"
    else
        OPERATOR_SERVICE_WAS_ENABLED="false"
    fi

    if systemctl is-active --quiet infraguard-operator.service; then
        OPERATOR_SERVICE_WAS_ACTIVE="true"
    else
        OPERATOR_SERVICE_WAS_ACTIVE="false"
    fi

    # alerting.conf holds the bot token: a failed fresh installation
    # removes the file it created, never one that was already there.
    if [[ -L "$MASTER_CONFIG_DIR/alerting.conf" ]]; then
        log_error "Alerting configuration is a symlink."
        return 1
    elif [[ -f "$MASTER_CONFIG_DIR/alerting.conf" ]]; then
        ALERTING_CONFIG_WAS_PRESENT="true"
    elif [[ ! -e "$MASTER_CONFIG_DIR/alerting.conf" ]]; then
        ALERTING_CONFIG_WAS_PRESENT="false"
    else
        log_error "Unsupported alerting configuration file type."
        return 1
    fi

    # Preserve the original configuration lifecycle.
    if [[ -L "$config_file" ]]; then
        log_error "Master configuration is a symlink."
        return 1
    elif [[ -f "$config_file" ]]; then
        MASTER_CONFIG_WAS_PRESENT="true"
    elif [[ ! -e "$config_file" ]]; then
        MASTER_CONFIG_WAS_PRESENT="false"
    else
        log_error "Unsupported Master configuration file type."
        return 1
    fi

    # Recovery must be available before beginning the transaction.
    if ! backup_external_runtime; then
        log_error "Master transaction preparation failed."

        if [[ -n "$EXTERNAL_BACKUP_DIR" ]]; then
            log_error "Incomplete recovery data: $EXTERNAL_BACKUP_DIR"
        fi

        return 1
    fi

    TRANSACTION_STARTED="true"

    log_info "Master installation transaction prepared."
}
restore_master_service_state() {
    # Restore the original Master service enablement and activity.

    local result=0

    systemctl daemon-reload || return 1

    if [[ "$MASTER_SERVICE_WAS_INSTALLED" == "false" ]]; then

        if systemctl is-active --quiet infraguard-master.service; then
            log_error "Master service remains active after rollback."
            return 1
        fi

        if systemctl is-enabled --quiet infraguard-master.service; then
            log_error "Master service remains enabled after rollback."
            return 1
        fi

        log_info "Original Master service was absent."
        return 0
    fi

    case "$MASTER_SERVICE_WAS_ENABLED" in
        true)
            systemctl enable infraguard-master.service || result=1
            ;;
        false)
            systemctl disable infraguard-master.service || result=1
            ;;
        *)
            log_error "Original Master enable state is unknown."
            return 1
            ;;
    esac

    case "$MASTER_SERVICE_WAS_ACTIVE" in
        true)
            systemctl restart infraguard-master.service || result=1
            ;;
        false)
            systemctl stop infraguard-master.service || result=1
            ;;
        *)
            log_error "Original Master active state is unknown."
            return 1
            ;;
    esac

    if (( result != 0 )); then
        log_error "Master service-state restoration failed."
        return 1
    fi

    log_info "Original Master service state restored."
}
rollback_installation() {
    # Restore the previous Master installation while preserving the current version.
    if [[ "$BACKUP_STATUS" != "CREATED" ]] ||
       [[ -z "$BACKUP_DIR" ]] ||
       [[ ! -d "$BACKUP_DIR" ]] ||
       [[ -L "$BACKUP_DIR" ]]; then
        log_error "No valid previous Master installation available for rollback."
        return 1
    fi

    local failed_install_dir="$MASTER_INSTALL_DIR.failed.$$"
    local current_install_moved="false"

    # Never overwrite an existing failed-install recovery directory.
    if [[ -e "$failed_install_dir" || -L "$failed_install_dir" ]]; then
        log_error "Failed-install recovery destination already exists: $failed_install_dir"
        return 1
    fi

    log_info "Restoring previous Master installation."

    # Preserve the current installation before restoring the previous version.
    if [[ -e "$MASTER_INSTALL_DIR" || -L "$MASTER_INSTALL_DIR" ]]; then
        if ! mv -- "$MASTER_INSTALL_DIR" "$failed_install_dir"; then
            log_error "Failed to preserve current Master installation."
            return 1
        fi

        current_install_moved="true"
    fi

    # Restore the previous software installation.
    if mv -- "$BACKUP_DIR" "$MASTER_INSTALL_DIR"; then
        BACKUP_DIR=""
        BACKUP_STATUS="RESTORED"

        if [[ "$current_install_moved" == "true" ]]; then
            log_info "Failed installation preserved: $failed_install_dir"
        fi

        log_info "Previous Master installation restored successfully."
        return 0
    fi

    log_error "Failed to restore previous Master installation."

    # Attempt to recover the current installation if restoration failed.
    if [[ "$current_install_moved" == "true" ]]; then
        if ! mv -- "$failed_install_dir" "$MASTER_INSTALL_DIR"; then
            log_error "CRITICAL: Current Master installation could not be recovered."
            log_error "Recovery directory: $failed_install_dir"
        fi
    fi

    return 1
}
rollback_fresh_master_installation() {
    # Remove software introduced by a failed fresh installation.

    if [[ "$MASTER_SOFTWARE_WAS_PRESENT" != "false" ]]; then
        log_error "Fresh-install rollback refused: previous software existed."
        return 1
    fi

    if [[ -L "$MASTER_INSTALL_DIR" ]]; then
        log_error "Fresh-install rollback refused: symlink detected."
        return 1
    fi

    if [[ -d "$MASTER_INSTALL_DIR" ]]; then
        rm -rf -- "$MASTER_INSTALL_DIR" || return 1
    elif [[ -e "$MASTER_INSTALL_DIR" ]]; then
        log_error "Unexpected Master installation path type."
        return 1
    fi

    log_info "Failed fresh Master installation removed."
}

rollback_master_transaction() {
    # Coordinate software, configuration, external runtime,
    # and original service-state restoration.

    local result=0
    local config_file="$MASTER_CONFIG_DIR/master.conf"

    if [[ "$TRANSACTION_STARTED" != "true" ]]; then
        log_error "Master rollback refused: transaction not started."
        return 1
    fi

    ROLLBACK_ATTEMPTED="true"

    log_info "Beginning Master installation transaction rollback."

    # Stop the timers first so no run starts during recovery.
    stop_liveness_timer || result=1
    stop_alerts_timer || result=1
    stop_operator_service || result=1

    # Stop the potentially activated new Master service.
    if [[ "$MASTER_SERVICE_WAS_INSTALLED" == "true" ]]; then
        systemctl stop infraguard-master.service || result=1
    elif [[ "$MASTER_SERVICE_WAS_INSTALLED" == "false" ]]; then
        if systemctl is-active --quiet infraguard-master.service; then
            systemctl stop infraguard-master.service || result=1
        fi
    else
        log_error "Original Master service state is unknown."
        result=1
    fi

    # Restore the previous software or remove a failed fresh installation.
    if [[ "$MASTER_SOFTWARE_WAS_PRESENT" == "true" ]]; then

        if [[ "$BACKUP_STATUS" == "CREATED" ]]; then
            rollback_installation || result=1
        elif [[ "$BACKUP_STATUS" != "NOT_CREATED" &&
                "$BACKUP_STATUS" != "RESTORED" ]]; then
            log_error "Unexpected Master software backup state."
            result=1
        fi

    elif [[ "$MASTER_SOFTWARE_WAS_PRESENT" == "false" ]]; then
        rollback_fresh_master_installation || result=1
    else
        log_error "Original Master software state is unknown."
        result=1
    fi

    # Undo enablement introduced by a failed fresh installation. When the
    # installation failed before the unit was installed, there is nothing
    # to disable: systemctl's error then is not a failed rollback.
    if [[ "$MASTER_SERVICE_WAS_INSTALLED" == "false" ]]; then
        systemctl disable infraguard-master.service 2>/dev/null ||
            [[ ! -e "$MASTER_SYSTEMD_UNIT" ]] || result=1
    fi

    # Restore the original external runtime.
    if [[ "$EXTERNAL_BACKUP_READY" == "true" ]]; then
        restore_external_runtime || result=1
    else
        log_error "External Master runtime backup is unavailable."
        result=1
    fi

    # Panel files, owners and modes (--with-panel); the source store is kept.
    if [[ "${PANEL_SETUP_STARTED:-false}" == "true" ]]; then
        panel_rollback || result=1
    fi

    # Remove configuration introduced by a failed fresh installation.
    if [[ "$MASTER_CONFIG_WAS_PRESENT" == "false" ]]; then
        if [[ -L "$config_file" ]]; then
            log_error "Refusing to remove symlinked Master configuration."
            result=1
        elif [[ -f "$config_file" ]]; then
            rm -f -- "$config_file" || result=1
        elif [[ -e "$config_file" ]]; then
            log_error "Unexpected Master configuration path type."
            result=1
        fi
    fi

    # Remove alerting configuration introduced by this installation.
    if [[ "$ALERTING_CONFIG_WAS_PRESENT" == "false" ]]; then
        if [[ -L "$MASTER_CONFIG_DIR/alerting.conf" ]]; then
            log_error "Refusing to remove symlinked alerting configuration."
            result=1
        elif [[ -f "$MASTER_CONFIG_DIR/alerting.conf" ]]; then
            rm -f -- "$MASTER_CONFIG_DIR/alerting.conf" || result=1
        fi
    fi

    # Reactivate the original service only after complete recovery.
    if (( result == 0 )); then
        restore_master_service_state || result=1
        restore_liveness_timer_state || result=1
        restore_alerts_timer_state || result=1
        restore_operator_service_state || result=1
    else
        log_error "Service restoration skipped: rollback incomplete."
    fi

    if (( result != 0 )); then
        log_error "Master rollback incomplete. Manual recovery may be required."
        return 1
    fi

    ROLLBACK_SUCCEEDED="true"

    log_info "Master installation transaction rolled back successfully."
}
install_package() {
    # Stage replacement software without modifying the current installation.
    prepare_staging_install || return $?

    BACKUP_DIR="$MASTER_INSTALL_DIR.backup.$$"

    # Never overwrite existing recovery evidence.
    if [[ -e "$BACKUP_DIR" || -L "$BACKUP_DIR" ]]; then
        log_error "Master backup destination already exists: $BACKUP_DIR"
        return 1
    fi

    log_info "Installing Master package."

    if [[ "$MASTER_SOFTWARE_WAS_PRESENT" == "true" ]]; then
        log_info "Preserving previous Master installation."

        mv -- "$MASTER_INSTALL_DIR" "$BACKUP_DIR" || return 1

        BACKUP_STATUS="CREATED"
    fi

    # Activation failure is handled by the central transaction rollback.
    if ! mv -- "$STAGING_DIR" "$MASTER_INSTALL_DIR"; then
        log_error "Failed to activate new Master installation."
        return 1
    fi

    STAGING_DIR=""

    if [[ "$BACKUP_STATUS" == "CREATED" ]]; then
        log_info "Previous Master installation retained for rollback."
    else
        log_info "Fresh Master installation activated."
    fi

    log_info "Master package installed."
}


# Earlier installers wrote MASTER_VERSION into master.conf once and never
# updated it, so after upgrades it still said 0.3.0 (finding 21). Nothing
# reads it, and systemd hands the whole file to the services as
# environment, so a stale value only misleads. The installed VERSION file
# is the one record of the version. The line is removed in place (owner,
# mode and SELinux label kept). A rollback does not put it back; no
# Master version reads it.
remove_config_version() {
    local config_file="$1"
    local staged
    local rc

    grep -q '^MASTER_VERSION=' "$config_file" || return 0

    staged="$(mktemp)" || return 1

    # grep -v exits 1 when no line is left, which is still a valid result.
    grep -v '^MASTER_VERSION=' "$config_file" > "$staged"
    rc=$?

    if (( rc > 1 )) || ! cat "$staged" > "$config_file"; then
        rm -f -- "$staged"
        log_error "Failed to update Master configuration."
        return 1
    fi

    rm -f -- "$staged"

    log_info "Removed unused MASTER_VERSION from master.conf (version is in $MASTER_INSTALL_DIR/VERSION)."
}


# Save the time-sync mode in master.conf so later upgrades keep it.
# Rewritten in place (owner, mode and SELinux label kept), only when the
# saved value differs.
save_time_sync_mode() {
    local config_file="$1"
    local staged
    local rc

    [[ -n "${MASTER_TIME_SYNC_MODE:-}" ]] || return 0
    grep -qx "TIME_SYNC_MODE=$MASTER_TIME_SYNC_MODE" "$config_file" && return 0

    staged="$(mktemp)" || return 1

    grep -v '^TIME_SYNC_MODE=' "$config_file" > "$staged"
    rc=$?

    if (( rc > 1 )) ||
       ! printf 'TIME_SYNC_MODE=%s\n' "$MASTER_TIME_SYNC_MODE" >> "$staged" ||
       ! cat "$staged" > "$config_file"; then
        rm -f -- "$staged"
        log_error "Failed to save the time-sync mode in master.conf."
        return 1
    fi

    rm -f -- "$staged"
}


# alerting.conf (Master 0.4.0) holds the alert channel settings,
# including the Telegram bot token. A fresh file has no channel, so
# nothing is sent until `infraguard-alerts setup` has run; an existing
# file is kept as it is. root:infraguard-master 0640: the alerting
# service reads it but cannot change it.
create_default_alerting_config() {
    local config_file="$MASTER_CONFIG_DIR/alerting.conf"
    local staged

    if [[ -L "$config_file" ]]; then
        log_error "Alerting configuration path is a symlink."
        return 1
    fi

    if [[ -f "$config_file" ]]; then
        log_info "Alerting configuration already exists; kept."
        return 0
    fi

    if [[ -e "$config_file" ]]; then
        log_error "Unsupported alerting configuration file type."
        return 1
    fi

    staged="$(mktemp "$MASTER_CONFIG_DIR/.alerting.conf.XXXXXXXX")" || return 1

    if ! cat > "$staged" <<'ALERTING'
# InfraGuard Master alerting (Master 0.4.0).
# Change with: sudo infraguard-alerts setup
# Holds a secret: keep owner root, group infraguard-master, mode 0640.

# telegram, or empty for no notifications
ALERT_CHANNELS=
# first word of every notification
ALERT_MASTER_NAME=
# secret, from @BotFather; set by infraguard-alerts setup
ALERT_TELEGRAM_TOKEN=
# chat or group that receives the alerts
ALERT_TELEGRAM_CHAT_ID=
# seconds a WARNING must last before it is sent
ALERT_WARNING_HOLD=600
# seconds a CRITICAL must last before it is sent
ALERT_CRITICAL_HOLD=0
# seconds between reminders of an open problem; 0 = none
ALERT_REMINDER_INTERVAL=86400
# outside monitor pinged every run (https); empty = off
ALERT_HEARTBEAT_URL=
# counts credential changes; not a secret; add 1 if you edit the token or chat by hand
ALERT_CREDENTIAL_REVISION=0
ALERTING
    then
        rm -f -- "$staged"
        log_error "Failed to create alerting configuration."
        return 1
    fi

    if ! chown "root:$MASTER_GROUP" "$staged" ||
       ! chmod 0640 "$staged" ||
       ! mv -- "$staged" "$config_file"; then
        rm -f -- "$staged"
        log_error "Failed to install alerting configuration."
        return 1
    fi

    log_info "Default alerting configuration created (no channel yet)."
}


# Onboarding is off until the owner fills the root-owned configuration.
# An existing configuration is never overwritten, including on upgrades.
create_default_onboarding_config() {
    local source="$MASTER_INSTALL_DIR/master/onboarding.conf.example"
    local target="$MASTER_CONFIG_DIR/onboarding.conf"

    if [[ -L "$target" || ( -e "$target" && ! -f "$target" ) ]]; then
        log_error "Unexpected onboarding configuration file type."
        return 1
    fi
    if [[ -f "$target" ]]; then
        log_info "Onboarding configuration already exists; kept."
        return 0
    fi
    if [[ -L "$source" || ! -f "$source" ]]; then
        log_error "Missing onboarding configuration template."
        return 1
    fi
    # Exclusive no-follow creation avoids replacing files or following links
    # in the Master-owned configuration directory. A failed partial template
    # is left in place, disabled, for inspection rather than deleting a file
    # that may have been replaced concurrently.
    python3 - "$source" "$target" <<'PYTHON' || return 1
import os
import sys
source, target = sys.argv[1:]
try:
    with open(source, 'rb') as template:
        data = template.read(8193)
    if len(data) > 8192:
        raise OSError('template too large')
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        if os.geteuid() == 0:
            os.fchown(fd, 0, 0)
        os.fchmod(fd, 0o644)
        with os.fdopen(fd, 'wb', closefd=False) as output:
            output.write(data)
            output.flush()
        os.fsync(fd)
    finally:
        os.close(fd)
    directory = os.open(os.path.dirname(target), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
except OSError as failure:
    print('Could not install onboarding configuration:', failure, file=sys.stderr)
    sys.exit(1)
PYTHON
    log_info "Disabled onboarding configuration created; owner provisioning required."
}


create_default_config() {
    # Preserve an existing regular configuration file.

    local config_file="$MASTER_CONFIG_DIR/master.conf"

    if [[ -L "$config_file" ]]; then
        log_error "Master configuration path is a symlink."
        return 1
    fi

    if [[ -f "$config_file" ]]; then
        log_info "Master configuration already exists."
        remove_config_version "$config_file" || return 1
        save_time_sync_mode "$config_file" || return 1
        return 0
    fi

    if [[ -e "$config_file" ]]; then
        log_error "Unsupported Master configuration file type."
        return 1
    fi

    # Create the default configuration on fresh installations.
    if ! cat > "$config_file" <<EOF
MASTER_BIND_ADDRESS=0.0.0.0
MASTER_PORT=8080
MASTER_STATE_DIR=$MASTER_STATE_DIR
EOF
    then
        log_error "Failed to create Master configuration."
        return 1
    fi

    save_time_sync_mode "$config_file" || return 1

    chown "$MASTER_USER:$MASTER_GROUP" "$config_file" || return 1
    chmod 0640 "$config_file" || return 1

    log_info "Default Master configuration created."
}


# Set KEY=VALUE in master.conf in place (owner, mode and SELinux label
# kept), replacing any earlier KEY line.
set_master_conf_value() {
    local config_file="$1"
    local key="$2"
    local value="$3"
    local staged
    local rc

    grep -qx "$key=$value" "$config_file" && return 0

    staged="$(mktemp)" || return 1
    grep -v "^$key=" "$config_file" > "$staged"
    rc=$?

    if (( rc > 1 )) || ! printf '%s=%s\n' "$key" "$value" >> "$staged" ||
       ! cat "$staged" > "$config_file"; then
        rm -f -- "$staged"
        log_error "Failed to update $key in Master configuration."
        return 1
    fi

    rm -f -- "$staged"
}

# Copy SOURCE to TARGET atomically, root:$MASTER_GROUP with MODE.
install_tls_file() {
    local source="$1"
    local target="$2"
    local mode="$3"
    local temp

    temp="$(mktemp "$MASTER_TLS_DIR/.tmp.XXXXXX")" || return 1

    if ! cat -- "$source" > "$temp" ||
       ! chown "root:$MASTER_GROUP" -- "$temp" ||
       ! chmod "$mode" -- "$temp" ||
       ! mv -f -T -- "$temp" "$target"; then
        rm -f -- "$temp"
        return 1
    fi
}

# Receiver TLS and the plain HTTP setting, read by master/tls_config.py.
# Never prints key material.
configure_receiver_tls() {
    local config_file="$MASTER_CONFIG_DIR/master.conf"
    local plain
    local cert_set
    local port
    local http_port
    local source

    if [[ -n "$MASTER_TLS_CERT_SOURCE" && -z "$MASTER_TLS_KEY_SOURCE" ]] ||
       [[ -z "$MASTER_TLS_CERT_SOURCE" && -n "$MASTER_TLS_KEY_SOURCE" ]]; then
        log_error "INFRAGUARD_MASTER_TLS_CERT and INFRAGUARD_MASTER_TLS_KEY must be given together."
        return 1
    fi

    if [[ -n "$MASTER_TLS_CERT_SOURCE" ]]; then
        for source in "$MASTER_TLS_CERT_SOURCE" "$MASTER_TLS_KEY_SOURCE"; do
            if [[ "$source" == *://* || ! -f "$source" || -L "$source" || ! -r "$source" ]]; then
                log_error "The TLS certificate and key must be local regular files provisioned by the owner: $source"
                return 1
            fi
        done

        if ! openssl x509 -in "$MASTER_TLS_CERT_SOURCE" -noout >/dev/null 2>&1; then
            log_error "INFRAGUARD_MASTER_TLS_CERT is not a PEM certificate."
            return 1
        fi

        if ! openssl x509 -in "$MASTER_TLS_CERT_SOURCE" -noout -checkend 0 >/dev/null 2>&1; then
            log_error "INFRAGUARD_MASTER_TLS_CERT has expired."
            return 1
        fi

        if ! openssl x509 -in "$MASTER_TLS_CERT_SOURCE" -noout -ext subjectAltName 2>/dev/null |
                grep -Eq '(DNS|IP Address):'; then
            log_error "INFRAGUARD_MASTER_TLS_CERT has no subjectAltName; Agents check the host name against it."
            return 1
        fi

        if ! openssl pkey -in "$MASTER_TLS_KEY_SOURCE" -noout >/dev/null 2>&1 ||
           [[ "$(openssl x509 -in "$MASTER_TLS_CERT_SOURCE" -noout -pubkey 2>/dev/null | sha256sum)" != \
              "$(openssl pkey -in "$MASTER_TLS_KEY_SOURCE" -pubout 2>/dev/null | sha256sum)" ]]; then
            log_error "INFRAGUARD_MASTER_TLS_KEY is not the private key of INFRAGUARD_MASTER_TLS_CERT."
            return 1
        fi

        if [[ -L "$MASTER_TLS_DIR" || ( -e "$MASTER_TLS_DIR" && ! -d "$MASTER_TLS_DIR" ) ]]; then
            log_error "$MASTER_TLS_DIR is not a directory."
            return 1
        fi

        install -d -o root -g "$MASTER_GROUP" -m 0750 "$MASTER_TLS_DIR" || return 1
        install_tls_file "$MASTER_TLS_CERT_SOURCE" "$MASTER_TLS_DIR/receiver.crt" 0644 || return 1
        install_tls_file "$MASTER_TLS_KEY_SOURCE" "$MASTER_TLS_DIR/receiver.key" 0640 || return 1
        set_master_conf_value "$config_file" MASTER_TLS_CERT_FILE "$MASTER_TLS_DIR/receiver.crt" || return 1
        set_master_conf_value "$config_file" MASTER_TLS_KEY_FILE "$MASTER_TLS_DIR/receiver.key" || return 1

        log_info "Receiver certificate: $(openssl x509 -in "$MASTER_TLS_CERT_SOURCE" -noout -subject -enddate -fingerprint -sha256 2>/dev/null | tr '\n' ' ')"
    fi

    cert_set="$(sed -n 's/^MASTER_TLS_CERT_FILE=//p' "$config_file" | tail -n 1)"

    if [[ -n "$MASTER_TLS_PORT_OPTION" ]]; then
        if [[ ! "$MASTER_TLS_PORT_OPTION" =~ ^[0-9]{1,5}$ ]] ||
           (( MASTER_TLS_PORT_OPTION < 1 || MASTER_TLS_PORT_OPTION > 65535 )); then
            log_error "INFRAGUARD_MASTER_TLS_PORT must be a port number."
            return 1
        fi
        set_master_conf_value "$config_file" MASTER_TLS_PORT "$MASTER_TLS_PORT_OPTION" || return 1
    elif [[ -n "$cert_set" ]] && ! grep -q '^MASTER_TLS_PORT=' "$config_file"; then
        set_master_conf_value "$config_file" MASTER_TLS_PORT 8444 || return 1
    fi

    plain="$(sed -n 's/^MASTER_PLAIN_HTTP=//p' "$config_file" | tail -n 1)"

    case "$MASTER_PLAIN_HTTP_OPTION" in
        "")
            if [[ -z "$plain" ]]; then
                if [[ "$MASTER_CONFIG_WAS_PRESENT" == "true" && -z "$cert_set" ]]; then
                    # A Master from before TLS: keep its Agents connected.
                    plain="yes"
                    log_info "WARNING: Existing plain HTTP receiver kept (MASTER_PLAIN_HTTP=yes). Enable TLS and migrate: docs/architecture/agent-tls.md."
                else
                    plain="no"
                fi
            fi
            ;;
        yes|no)
            plain="$MASTER_PLAIN_HTTP_OPTION"
            ;;
        *)
            log_error "INFRAGUARD_MASTER_PLAIN_HTTP must be yes or no."
            return 1
            ;;
    esac

    if [[ "$plain" != yes && -z "$cert_set" ]]; then
        log_error "The receiver needs TLS (INFRAGUARD_MASTER_TLS_CERT and INFRAGUARD_MASTER_TLS_KEY) or, for a lab or a migration, INFRAGUARD_MASTER_PLAIN_HTTP=yes."
        return 1
    fi

    port="$(sed -n 's/^MASTER_TLS_PORT=//p' "$config_file" | tail -n 1)"
    http_port="$(sed -n 's/^MASTER_PORT=//p' "$config_file" | tail -n 1)"

    if [[ -n "$cert_set" && "$plain" == yes && "${port:-8444}" == "${http_port:-8080}" ]]; then
        log_error "MASTER_TLS_PORT must differ from MASTER_PORT while plain HTTP is on."
        return 1
    fi

    set_master_conf_value "$config_file" MASTER_PLAIN_HTTP "$plain" || return 1

    log_info "Receiver: TLS $( [[ -n "$cert_set" ]] && echo "on port ${port:-8444}" || echo off); plain HTTP: $plain."
}


install_systemd_unit() {

    local unit_source="$MASTER_INSTALL_DIR/systemd/infraguard-master.service"
    local unit_target="/etc/systemd/system/infraguard-master.service"

    if [[ ! -f "$unit_source" ]]; then
        echo "ERROR: Master systemd unit not found: $unit_source" >&2
        return 1
    fi

    install \
        -o root \
        -g root \
        -m 0644 \
        "$unit_source" \
        "$unit_target" || return 1

    install_liveness_units || return 1
    install_alerting_units || return 1
    install_operator_units || return 1

    systemctl daemon-reload || return 1

    echo "Master systemd unit installed."
}


# Install the fleet liveness service and its timer.
install_liveness_units() {
    local unit_dir="$MASTER_INSTALL_DIR/systemd"
    local unit_name
    local unit_source

    for unit_name in \
        infraguard-fleet-liveness.service \
        infraguard-fleet-liveness.timer
    do
        unit_source="$unit_dir/$unit_name"

        if [[ ! -f "$unit_source" || -L "$unit_source" ]]; then
            log_error "Fleet liveness unit not found: $unit_source"
            return 1
        fi
    done

    install -o root -g root -m 0644 \
        "$unit_dir/infraguard-fleet-liveness.service" \
        "$MASTER_LIVENESS_SERVICE_UNIT" || return 1

    install -o root -g root -m 0644 \
        "$unit_dir/infraguard-fleet-liveness.timer" \
        "$MASTER_LIVENESS_TIMER_UNIT" || return 1

    log_info "Fleet liveness units installed."
}


# Install the alerting service, its timer and the infraguard-alerts
# command for admins (Master 0.4.0).
install_alerting_units() {
    local unit_dir="$MASTER_INSTALL_DIR/systemd"
    local command_source="$MASTER_INSTALL_DIR/bin/infraguard-alerts"
    local source

    for source in \
        "$unit_dir/infraguard-alerts.service" \
        "$unit_dir/infraguard-alerts.timer" \
        "$command_source"
    do
        if [[ ! -f "$source" || -L "$source" ]]; then
            log_error "Alerting file not found: $source"
            return 1
        fi
    done

    install -o root -g root -m 0644 \
        "$unit_dir/infraguard-alerts.service" \
        "$MASTER_ALERTS_SERVICE_UNIT" || return 1

    install -o root -g root -m 0644 \
        "$unit_dir/infraguard-alerts.timer" \
        "$MASTER_ALERTS_TIMER_UNIT" || return 1

    install -o root -g root -m 0755 \
        "$command_source" \
        "$MASTER_ALERTS_COMMAND" || return 1

    log_info "Alerting units and command installed."
}


# Install the operator API service and the infraguard-operator command
# (Master 0.4.5).
install_operator_units() {
    local unit_source="$MASTER_INSTALL_DIR/systemd/infraguard-operator.service"
    local command_source="$MASTER_INSTALL_DIR/bin/infraguard-operator"
    local source

    for source in "$unit_source" "$command_source"; do
        if [[ ! -f "$source" || -L "$source" ]]; then
            log_error "Operator API file not found: $source"
            return 1
        fi
    done

    install -o root -g root -m 0644 \
        "$unit_source" "$MASTER_OPERATOR_SERVICE_UNIT" || return 1

    install -o root -g root -m 0755 \
        "$command_source" "$MASTER_OPERATOR_COMMAND" || return 1

    local helper_unit
    for helper_unit in infraguard-alerts-config.socket 'infraguard-alerts-config@.service'; do
        if [[ ! -f "$MASTER_INSTALL_DIR/systemd/$helper_unit" || -L "$MASTER_INSTALL_DIR/systemd/$helper_unit" ]]; then
            log_error "Settings helper unit not found: $helper_unit"
            return 1
        fi
    done

    install -o root -g root -m 0644 \
        "$MASTER_INSTALL_DIR/systemd/infraguard-alerts-config.socket" \
        "$MASTER_ALERTS_CONFIG_SOCKET_UNIT" || return 1
    install -o root -g root -m 0644 \
        "$MASTER_INSTALL_DIR/systemd/infraguard-alerts-config@.service" \
        "$MASTER_ALERTS_CONFIG_SERVICE_UNIT" || return 1

    install_operator_state_dropin || return 1

    log_info "Operator API unit, settings helper units and command installed."
}


# For the default state directory the unit's own ReadWritePaths apply and
# no drop-in is kept. For another state directory a drop-in resets them
# to that directory's two write paths. Only plain path characters are
# accepted (no spaces, quotes or % specifiers in a unit file).
install_operator_state_dropin() {
    local dropin="$MASTER_OPERATOR_STATE_DROPIN"
    local alerts="$MASTER_STATE_DIR/alerts"
    local content

    if [[ -L "$dropin" ]] || [[ -e "$dropin" && ! -f "$dropin" ]]; then
        log_error "Unexpected file type at $dropin."
        return 1
    fi

    if [[ "$MASTER_STATE_DIR" == "$DEFAULT_MASTER_STATE_DIR" ]]; then
        rm -f -- "$dropin" || return 1
        return 0
    fi

    if ! valid_state_dir "$MASTER_STATE_DIR"; then
        log_error "State directory unsuitable for the operator unit: $MASTER_STATE_DIR"
        return 1
    fi

    content="# Written by the InfraGuard Master installer for the state directory
# $MASTER_STATE_DIR: the operator API may write only these directories.
[Service]
ReadWritePaths=
ReadWritePaths=$alerts/incidents/open
ReadWritePaths=$alerts/audit
ReadWritePaths=$MASTER_STATE_DIR/enrollment
ReadWritePaths=$alerts/tests"

    install -d -o root -g root -m 0755 "$(dirname -- "$dropin")" || return 1
    printf '%s\n' "$content" > "$dropin.new.$$" || return 1
    install -o root -g root -m 0644 "$dropin.new.$$" "$dropin" || { rm -f -- "$dropin.new.$$"; return 1; }
    rm -f -- "$dropin.new.$$"
    log_info "Operator API write paths set for $MASTER_STATE_DIR: $dropin"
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


# Give installed files the SELinux labels systemd needs.
#
# The receiver needs no custom rule: its unit starts /usr/bin/python3,
# which is already bin_t, so it runs in unconfined_service_t.
#
# fleet_liveness.sh is different: systemd starts the script itself. With
# the default /usr/local/lib label (lib_t) it would run in init_t, where
# NoNewPrivileges blocks some domain changes; the Agent hit exactly this
# (exit 126) on AlmaLinux. Registering it as bin_t makes it start in
# unconfined_service_t like the receiver. The rule is stored in the local
# policy, so it survives reinstalls and full relabels.
#
# restorecon then removes any label copied from the /tmp workspace.
apply_selinux_labels() {
    local receiver_file="$MASTER_INSTALL_DIR/master/receiver.py"
    local liveness_file="$MASTER_INSTALL_DIR/master/fleet_liveness.sh"
    local receiver_label
    local liveness_label

    if ! selinux_is_enabled; then
        log_info "SELinux is not enabled; file labeling skipped."
        return 0
    fi

    ensure_semanage || return 1

    # "-a" adds a new rule; "-m" updates the rule left by an earlier install.
    if semanage fcontext --list --locallist |
        awk '{print $1}' |
        grep -Fxq -- "$LIVENESS_SELINUX_ENTRYPOINT_PATTERN"; then

        semanage fcontext --modify --type bin_t \
            "$LIVENESS_SELINUX_ENTRYPOINT_PATTERN" || return 1
    else
        semanage fcontext --add --type bin_t \
            "$LIVENESS_SELINUX_ENTRYPOINT_PATTERN" || return 1
    fi

    local label_paths=(
        "$MASTER_INSTALL_DIR"
        "$MASTER_SYSTEMD_UNIT"
        "$MASTER_LIVENESS_SERVICE_UNIT"
        "$MASTER_LIVENESS_TIMER_UNIT"
        "$MASTER_ALERTS_SERVICE_UNIT"
        "$MASTER_ALERTS_TIMER_UNIT"
        "$MASTER_ALERTS_COMMAND"
        "$MASTER_OPERATOR_SERVICE_UNIT"
        "$MASTER_OPERATOR_COMMAND"
    )
    local time_sync_path

    [[ -f "$MASTER_OPERATOR_STATE_DROPIN" ]] && label_paths+=("$MASTER_OPERATOR_STATE_DROPIN")

    # The time-sync files exist only in chrony mode. With TIME_SYNC_MODE=
    # existing the installer has just removed them, and restorecon fails
    # on a missing path, which used to roll back every such upgrade.
    for time_sync_path in "$TIME_SYNC_INSTALL_DIR" "$MASTER_TIME_SYNC_UNIT"; do
        [[ -e "$time_sync_path" ]] && label_paths+=("$time_sync_path")
    done

    restorecon -R -F -- "${label_paths[@]}" || return 1

    receiver_label="$(stat -c '%C' -- "$receiver_file")" || return 1

    if [[ "$receiver_label" == *tmp_t* ]]; then
        log_error "Temporary SELinux label left on $receiver_file: $receiver_label"
        return 1
    fi

    liveness_label="$(stat -c '%C' -- "$liveness_file")" || return 1

    if [[ "$liveness_label" != *:bin_t:* ]]; then
        log_error "Unexpected SELinux label on $liveness_file: $liveness_label"
        return 1
    fi

    log_info "SELinux labels applied ($receiver_file is $receiver_label, $liveness_file is $liveness_label)."
}


enable_master_service() {
    # Activate the installed Master service on fresh installs and upgrades.
    if [[ ! -f "$MASTER_CONFIG_DIR/master.conf" ]]; then
        log_error "Master configuration is not available."
        return 1
    fi

    systemctl enable infraguard-master.service || return 1

    if systemctl is-active --quiet infraguard-master.service; then
        log_info "Restarting Master service to activate updated code."
        systemctl restart infraguard-master.service || return 1
    else
        log_info "Starting Master service."
        systemctl start infraguard-master.service || return 1
    fi

    # "is-active" right after start only proves systemd launched the
    # process; a crash-looping Master also passes it. Watch it for a while.
    echo "Checking that the Master stays running (${MASTER_SERVICE_SETTLE_SECONDS}s)..."

    if ! verify_master_service_stable; then
        echo "ERROR: Master service did not stay running. See $INSTALL_LOG" >&2
        return 1
    fi

    log_info "Master service activated successfully."
}


# Enable the fleet liveness timer and run one evaluation straight away.
# Runs after the receiver is confirmed stable.
enable_liveness_timer() {
    local timer="infraguard-fleet-liveness.timer"
    local service="infraguard-fleet-liveness.service"

    systemctl enable "$timer" || return 1

    # restart (not start) so an upgrade picks up a changed schedule.
    systemctl restart "$timer" || return 1

    if ! systemctl is-active --quiet "$timer"; then
        log_error "Fleet liveness timer is not active."
        return 1
    fi

    # One run now proves the script works under its unit (user, labels,
    # state directory) instead of finding out 30 s later.
    if ! systemctl start "$service"; then
        log_error "First fleet liveness run failed."
        log_service_journal "$service"
        return 1
    fi

    echo "Fleet liveness timer enabled (every 30 s)."
    log_info "Fleet liveness timer enabled and first run succeeded."
}


# Stop and disable the timer at the start of a rollback.
stop_liveness_timer() {
    local result=0

    if systemctl is-active --quiet infraguard-fleet-liveness.timer; then
        systemctl stop infraguard-fleet-liveness.timer || result=1
    fi

    if systemctl is-enabled --quiet infraguard-fleet-liveness.timer 2>/dev/null; then
        systemctl disable infraguard-fleet-liveness.timer || result=1
    fi

    return "$result"
}


# Put the timer back to how it was before the installation.
restore_liveness_timer_state() {
    local result=0

    case "$LIVENESS_TIMER_WAS_ENABLED" in
        true)
            systemctl enable infraguard-fleet-liveness.timer || result=1
            ;;
        false)
            ;;
        *)
            log_error "Original fleet liveness timer enable state is unknown."
            return 1
            ;;
    esac

    case "$LIVENESS_TIMER_WAS_ACTIVE" in
        true)
            systemctl start infraguard-fleet-liveness.timer || result=1
            ;;
        false)
            ;;
        *)
            log_error "Original fleet liveness timer active state is unknown."
            return 1
            ;;
    esac

    if (( result != 0 )); then
        log_error "Fleet liveness timer state restoration failed."
        return 1
    fi

    log_info "Original fleet liveness timer state restored."
}


# Enable the alerting timer and run it once straight away: the first run
# proves the service works under its unit (user, state directory) and
# records the problems that are open now. With no channel configured it
# sends nothing.
enable_alerts_timer() {
    local timer="infraguard-alerts.timer"
    local service="infraguard-alerts.service"

    systemctl enable "$timer" || return 1
    systemctl restart "$timer" || return 1

    if ! systemctl is-active --quiet "$timer"; then
        log_error "Alerting timer is not active."
        return 1
    fi

    if ! systemctl start "$service"; then
        log_error "First alerting run failed."
        log_service_journal "$service"
        return 1
    fi

    echo "Alerting timer enabled (every 30 s)."
    log_info "Alerting timer enabled and first run succeeded."
}


stop_alerts_timer() {
    local result=0

    if systemctl is-active --quiet infraguard-alerts.timer; then
        systemctl stop infraguard-alerts.timer || result=1
    fi

    if systemctl is-enabled --quiet infraguard-alerts.timer 2>/dev/null; then
        systemctl disable infraguard-alerts.timer || result=1
    fi

    return "$result"
}


restore_alerts_timer_state() {
    local result=0

    case "$ALERTS_TIMER_WAS_ENABLED" in
        true)  systemctl enable infraguard-alerts.timer || result=1 ;;
        false) ;;
        *)
            log_error "Original alerting timer enable state is unknown."
            return 1
            ;;
    esac

    case "$ALERTS_TIMER_WAS_ACTIVE" in
        true)  systemctl start infraguard-alerts.timer || result=1 ;;
        false) ;;
        *)
            log_error "Original alerting timer active state is unknown."
            return 1
            ;;
    esac

    if (( result != 0 )); then
        log_error "Alerting timer state restoration failed."
        return 1
    fi

    log_info "Original alerting timer state restored."
}


# Enable and (re)start the operator API, then prove it answers: the socket
# appears, belongs to the operator group with mode 0660, and the packaged
# command gets an answer through it (one fleet page, read-only). Runs
# after the receiver is confirmed stable.
enable_operator_service() {
    local service="infraguard-operator.service"
    local waited=0
    local socket_info

    systemctl enable "$service" || return 1
    # restart, not start: an upgrade must run the new code.
    systemctl restart "$service" || return 1

    # The settings helper's socket (a process starts only per request).
    systemctl enable infraguard-alerts-config.socket || return 1
    systemctl restart infraguard-alerts-config.socket || return 1

    while [[ ! -S "$OPERATOR_SOCKET" ]]; do
        if (( waited >= OPERATOR_START_SECONDS )); then
            log_error "Operator API socket did not appear: $OPERATOR_SOCKET"
            log_service_journal "$service"
            return 1
        fi
        sleep 1
        waited=$((waited + 1))
    done

    socket_info="$(stat -c '%a %G' -- "$OPERATOR_SOCKET")" || return 1

    if [[ "$socket_info" != "660 $OPERATOR_GROUP" ]]; then
        log_error "Operator API socket has unexpected access: $socket_info (expected 660 $OPERATOR_GROUP)."
        return 1
    fi

    if ! "$MASTER_OPERATOR_COMMAND" --socket "$OPERATOR_SOCKET" agents --limit 1 \
            >/dev/null 2>>"$INSTALL_LOG"; then
        log_error "The operator command got no answer from the operator API."
        log_service_journal "$service"
        return 1
    fi

    echo "Operator API enabled ($OPERATOR_SOCKET, group $OPERATOR_GROUP)."
    log_info "Operator API enabled; socket $socket_info; first request answered."
}


stop_operator_service() {
    local result=0

    if systemctl is-active --quiet infraguard-alerts-config.socket 2>/dev/null; then
        systemctl stop infraguard-alerts-config.socket || result=1
    fi

    if systemctl is-enabled --quiet infraguard-alerts-config.socket 2>/dev/null; then
        systemctl disable infraguard-alerts-config.socket || result=1
    fi

    if systemctl is-active --quiet infraguard-operator.service; then
        systemctl stop infraguard-operator.service || result=1
    fi

    if systemctl is-enabled --quiet infraguard-operator.service 2>/dev/null; then
        systemctl disable infraguard-operator.service || result=1
    fi

    return "$result"
}


restore_operator_service_state() {
    local result=0

    case "$ALERTS_CONFIG_SOCKET_WAS_ENABLED" in
        true)  systemctl enable infraguard-alerts-config.socket || result=1 ;;
        *) ;;
    esac

    case "$ALERTS_CONFIG_SOCKET_WAS_ACTIVE" in
        true)  systemctl start infraguard-alerts-config.socket || result=1 ;;
        *) ;;
    esac

    case "$OPERATOR_SERVICE_WAS_ENABLED" in
        true)  systemctl enable infraguard-operator.service || result=1 ;;
        false) ;;
        *)
            log_error "Original operator API enable state is unknown."
            return 1
            ;;
    esac

    case "$OPERATOR_SERVICE_WAS_ACTIVE" in
        true)  systemctl start infraguard-operator.service || result=1 ;;
        false) ;;
        *)
            log_error "Original operator API active state is unknown."
            return 1
            ;;
    esac

    if (( result != 0 )); then
        log_error "Operator API state restoration failed."
        return 1
    fi

    log_info "Original operator API state restored."
}


# After a successful installation, offer to set up Telegram alerts. Only
# on an interactive terminal, only when no channel is configured yet, and
# never on upgrades that already have one; INFRAGUARD_ALERT_SETUP=no
# skips it. The token is read by `infraguard-alerts setup` itself
# (hidden, never on a command line, never in install.log). A setup that
# does not finish never fails the installation.
offer_alert_setup() {
    local config_file="$MASTER_CONFIG_DIR/alerting.conf"
    local answer=""

    if grep -Eq '^ALERT_CHANNELS="?[a-z]' "$config_file" 2>/dev/null; then
        return 0
    fi

    if [[ "${INFRAGUARD_ALERT_SETUP:-}" == "no" ]] || [[ ! -t 0 || ! -t 1 ]]; then
        echo "Alerts are not set up yet. To get Telegram alerts, run: sudo infraguard-alerts setup"
        return 0
    fi

    echo
    read -r -p "Set up Telegram alerts now? [y/N] " answer || answer=""

    case "$answer" in
        y|Y|yes|YES)
            if "$MASTER_ALERTS_COMMAND" setup; then
                log_info "Telegram alert setup completed."
            else
                log_info "Telegram alert setup did not finish; alerting runs without a channel."
                echo "Alerts are not set up. Run later: sudo infraguard-alerts setup"
            fi
            ;;
        *)
            echo "Skipped. Run later: sudo infraguard-alerts setup"
            ;;
    esac

    return 0
}


# Ports Agents connect to: MASTER_PORT (8080 by default) while plain
# HTTP is on, and MASTER_TLS_PORT (8444 by default) when TLS is set up.
# A configuration from before TLS (neither key) keeps MASTER_PORT.
master_firewall_ports() {
    local config="$MASTER_CONFIG_DIR/master.conf"
    local port tls_port plain cert

    port="$(sed -n 's/^MASTER_PORT=//p' "$config" 2>/dev/null | tail -n 1)"
    port="${port:-8080}"
    plain="$(sed -n 's/^MASTER_PLAIN_HTTP=//p' "$config" 2>/dev/null | tail -n 1)"
    cert="$(sed -n 's/^MASTER_TLS_CERT_FILE=//p' "$config" 2>/dev/null | tail -n 1)"
    tls_port="$(sed -n 's/^MASTER_TLS_PORT=//p' "$config" 2>/dev/null | tail -n 1)"
    tls_port="${tls_port:-8444}"

    if [[ ! "$port" =~ ^[0-9]{1,5}$ ]] || (( port < 1 || port > 65535 )); then
        log_error "MASTER_PORT in master.conf is not a port number: $port"
        return 1
    fi

    if [[ -n "$cert" ]]; then
        if [[ ! "$tls_port" =~ ^[0-9]{1,5}$ ]] || (( tls_port < 1 || tls_port > 65535 )); then
            log_error "MASTER_TLS_PORT in master.conf is not a port number: $tls_port"
            return 1
        fi
        printf '%s/tcp\n' "$tls_port"
    fi

    if [[ "$plain" == yes || -z "$cert" ]]; then
        printf '%s/tcp\n' "$port"
    fi
}


# Close what this run opened (a failure part-way through the step).
close_opened_firewall_ports() {
    local entry tool port

    for entry in "${FIREWALL_OPENED[@]}"; do
        read -r tool port <<< "$entry"

        case "$tool" in
            firewalld-runtime)
                firewall-cmd --remove-port="$port" >/dev/null 2>&1
                ;;
            firewalld-permanent)
                firewall-cmd --permanent --remove-port="$port" >/dev/null 2>&1
                ;;
            ufw)
                ufw delete allow "$port" >/dev/null 2>&1
                ;;
        esac
    done

    FIREWALL_OPENED=()
}


# Open the Master's port for Agents when a host firewall is running:
# firewalld (RHEL/AlmaLinux), or ufw when it is active. On AlmaLinux the
# default firewalld zone blocks it, so Agents could not connect. Each
# rule goes into the running firewall and the saved configuration
# separately; there is no reload, which would also drop temporary rules
# an admin added by hand. What was opened is listed in firewall-ports,
# so an uninstall can close exactly that. Runs as the last step: if it
# fails, what it opened is closed again and the installation rolls back.
open_firewall_ports() {
    local ports=() port

    if [[ "$MASTER_FIREWALL" == "no" ]]; then
        echo "Firewall left alone (INFRAGUARD_FIREWALL=no): allow TCP $(master_firewall_ports | tr '\n' ' ')from the Agents yourself."
        return 0
    fi

    mapfile -t ports < <(master_firewall_ports) || return 1
    (( ${#ports[@]} )) || return 1

    if command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --state >/dev/null 2>&1; then
        # Only the missing half is added (the running firewall, the saved
        # configuration, or both) and recorded, so closing it again never
        # removes a rule that was already there.
        for port in "${ports[@]}"; do
            if ! firewall-cmd --query-port="$port" >/dev/null 2>&1; then
                if ! firewall-cmd --add-port="$port" >/dev/null; then
                    log_error "firewalld refused to open $port."
                    close_opened_firewall_ports
                    return 1
                fi
                FIREWALL_OPENED+=("firewalld-runtime $port")
            fi

            if ! firewall-cmd --permanent --query-port="$port" >/dev/null 2>&1; then
                if ! firewall-cmd --permanent --add-port="$port" >/dev/null; then
                    log_error "firewalld refused to save $port."
                    close_opened_firewall_ports
                    return 1
                fi
                FIREWALL_OPENED+=("firewalld-permanent $port")
            fi
        done
    elif command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q '^Status: active'; then
        for port in "${ports[@]}"; do
            if ! ufw status 2>/dev/null | grep -Eq "^${port}[[:space:]]+ALLOW"; then
                if ! ufw allow "$port" >/dev/null; then
                    log_error "ufw refused to open $port."
                    close_opened_firewall_ports
                    return 1
                fi
                FIREWALL_OPENED+=("ufw $port")
            fi
        done
    else
        log_info "No running firewalld or active ufw; nothing opened."
        echo "No host firewall (firewalld, ufw) is running; if another firewall is in use, allow TCP ${ports[*]} from the Agents."
        return 0
    fi

    if (( ${#FIREWALL_OPENED[@]} == 0 )); then
        log_info "Firewall already allows ${ports[*]}."
        echo "Firewall already allows ${ports[*]} for Agents."
        return 0
    fi

    if ! printf '%s\n' "${FIREWALL_OPENED[@]}" >> "$FIREWALL_RECORD" ||
       ! chown "root:$MASTER_GROUP" "$FIREWALL_RECORD" ||
       ! chmod 0640 "$FIREWALL_RECORD"; then
        log_error "Could not record the opened firewall ports in $FIREWALL_RECORD."
        close_opened_firewall_ports
        return 1
    fi

    log_info "Firewall opened for Agents: ${FIREWALL_OPENED[*]} (recorded in $FIREWALL_RECORD)."
    echo "Firewall opened for Agents: ${FIREWALL_OPENED[*]}"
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


# Succeed only if the Master stays active with the same main process and
# no automatic restarts for MASTER_SERVICE_SETTLE_SECONDS.
# With Restart=on-failure a crashing Master (for example port 8080
# already in use) shows up as a new MainPID, a higher NRestarts, or a
# state other than active/running.
verify_master_service_stable() {
    local unit="infraguard-master.service"
    local settle="$MASTER_SERVICE_SETTLE_SECONDS"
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
        log_error "Master service has no main process after start."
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

            log_error "Master service is not stable after ${elapsed}s: state=$state pid=$initial_pid->$pid restarts=$initial_restarts->$restarts"
            log_service_journal "$unit"
            return 1
        fi
    done

    log_info "Master service stayed running for ${settle}s (PID $pid, restarts $restarts)."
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

    if [[ "$TRANSACTION_STARTED" == "true" &&
        "$ROLLBACK_ATTEMPTED" == "false" ]]; then

        if rollback_master_transaction; then
            log_info "Automatic Master recovery completed."
        else
            log_error "Automatic Master recovery was incomplete."
        fi
    fi

    # Preserve the original installation failure code.
    return "$exit_code"
}


cleanup() {
    # Panel (--with-panel): delete a migrated source only after success.
    if [[ "${PANEL_SETUP_STARTED:-false}" == "true" ]]; then
        panel_finish "$INSTALL_RESULT"
    fi

    # Only remove staging created by this installer instance.
    local expected_staging="$MASTER_INSTALL_DIR.new.$$"
    local expected_backup="$MASTER_INSTALL_DIR.backup.$$"

    if [[ -n "$STAGING_DIR" &&
          "$STAGING_DIR" == "$expected_staging" &&
          -d "$STAGING_DIR" &&
          ! -L "$STAGING_DIR" ]]; then

        rm -rf -- "$STAGING_DIR" ||
            log_error "Failed to remove Master staging directory."
    fi

    # Remove previous software only after a successful installation.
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
                log_error "Failed to remove completed Master backup."
            fi
        else
            log_info "Preserving Master backup: $BACKUP_DIR"
        fi
    fi

    # Preserve external recovery evidence on failure.
    if [[ -n "$EXTERNAL_BACKUP_DIR" &&
          -d "$EXTERNAL_BACKUP_DIR" ]]; then

        if [[ "$INSTALL_RESULT" == "SUCCESS" &&
              "$EXTERNAL_BACKUP_READY" == "true" &&
              ! -L "$EXTERNAL_BACKUP_DIR" &&
              "$EXTERNAL_BACKUP_DIR" == "$MASTER_RECOVERY_ROOT"/external.* ]]; then

            rm -rf -- "$EXTERNAL_BACKUP_DIR" ||
                log_error "Failed to remove completed recovery data."
        else
            log_info "Preserving Master recovery data: $EXTERNAL_BACKUP_DIR"
        fi
    fi

    # Remove only a recognized private download workspace.
    if [[ -n "$TEMP_DIR" &&
          "$TEMP_DIR" == /tmp/tmp.* &&
          -d "$TEMP_DIR" &&
          ! -L "$TEMP_DIR" ]]; then

        rm -rf -- "$TEMP_DIR" ||
            log_error "Failed to remove temporary workspace."
    fi
}


usage() {
    cat <<'EOF'
Usage: install.sh [--with-panel [--panel-origin URL] [--panel-tls-cert FILE --panel-tls-key FILE]
                  [--panel-listen ADDRESS]]

Without options: install or upgrade the Master (unchanged behavior).
--with-panel         also provision the web panel (dedicated account, layout,
                     preference migration, units). The panel service is never
                     enabled or started by the installer.
--panel-origin URL   https origin of the panel; required the first time.
--panel-tls-cert/--panel-tls-key FILE
                     PEM certificate and key, copied into /etc/infraguard-panel;
                     required the first time, replaces the copies later.
--panel-listen ADDR  listen address of a new panel.json (default 127.0.0.1).
Passwords and tokens are never accepted as options: create the panel
credentials with "app.py hash-password" after installation.
EOF
}

# Strict: unknown options, missing values, repeats and panel options without
# --with-panel are refused before anything is changed.
parse_installer_args() {
    local option seen=" "
    while (( $# )); do
        option="$1"
        if [[ "$seen" == *" $option "* ]]; then
            echo "ERROR: $option given more than once." >&2
            return 2
        fi
        case "$option" in
            --with-panel)
                PANEL_ENABLED="true"
                shift
                ;;
            --panel-origin|--panel-listen|--panel-tls-cert|--panel-tls-key)
                if (( $# < 2 )) || [[ -z "$2" || "$2" == -* ]]; then
                    echo "ERROR: $option needs a value." >&2
                    return 2
                fi
                case "$option" in
                    --panel-origin) PANEL_ORIGIN="$2" ;;
                    --panel-listen) PANEL_LISTEN="$2" ;;
                    --panel-tls-cert) PANEL_TLS_CERT_SOURCE="$2" ;;
                    --panel-tls-key) PANEL_TLS_KEY_SOURCE="$2" ;;
                esac
                shift 2
                ;;
            -h|--help)
                usage
                exit 0
                ;;
            *password*|*token*|*secret*)
                echo "ERROR: $option: passwords and tokens are never accepted on the command line." >&2
                return 2
                ;;
            *)
                echo "ERROR: unknown option: $option" >&2
                usage >&2
                return 2
                ;;
        esac
        seen+="$option "
    done
    panel_validate_options || return 2
}

main() {
    trap cleanup EXIT

    require_root || return $?
    create_log_directory || return $?

    log_info "InfraGuard Master installer started."
    log_info "Version: $MASTER_VERSION"

    # First: an empty, invalid or conflicting state directory stops the
    # installation before any package is installed or anything changed.
    run_step "Resolving the Master state directory" \
        resolve_master_state_dir || return $?

    run_step "Checking prerequisites" \
        check_prerequisites || return $?

    if [[ "$PANEL_ENABLED" == "true" ]]; then
        run_step "Checking panel prerequisites" \
            panel_preflight || return $?
    fi

    run_step "Bootstrapping host time synchronization" \
        bootstrap_time_sync || return $?

    run_step "Creating Master account" \
        create_master_account || return $?

    run_step "Creating directories" \
        create_directories || return $?

    run_step "Downloading Master package" \
        download_package || return $?

    run_step "Validating Master package" \
        validate_package || return $?

    run_step "Preparing Master installation transaction" \
        begin_master_transaction || return $?

    run_step "Installing Master package" \
        install_package || return $?

    run_step "Installing runtime time synchronization" \
        install_time_sync_runtime || return $?

    run_step "Creating default configuration" \
        create_default_config || return $?

    run_step "Creating onboarding configuration" \
        create_default_onboarding_config || return $?

    run_step "Configuring receiver TLS" \
        configure_receiver_tls || return $?

    run_step "Creating alerting configuration" \
        create_default_alerting_config || return $?

    run_step "Installing Master systemd unit" \
        install_systemd_unit || return $?

    if [[ "$PANEL_ENABLED" == "true" ]]; then
        run_step "Setting up the panel" \
            panel_setup || return $?
    fi

    run_step "Applying SELinux file labels" \
        apply_selinux_labels || return $?

    run_step "Enabling Master service" \
        enable_master_service || return $?

    run_step "Enabling fleet liveness timer" \
        enable_liveness_timer || return $?

    run_step "Enabling alerting timer" \
        enable_alerts_timer || return $?

    run_step "Enabling operator API" \
        enable_operator_service || return $?

    run_step "Opening the firewall for Agents" \
        open_firewall_ports || return $?

    INSTALL_RESULT="SUCCESS"
    CURRENT_STEP=""

    log_info "InfraGuard Master installation completed successfully."

    # 0.4.0 and 0.4.1 installed the command in /usr/local/sbin. That copy
    # (only if it is ours) is removed once the installation has
    # succeeded, so a rollback never leaves the old version without it.
    if [[ -f "$OLD_ALERTS_COMMAND" && ! -L "$OLD_ALERTS_COMMAND" ]] &&
       [[ "$OLD_ALERTS_COMMAND" != "$MASTER_ALERTS_COMMAND" ]] &&
       grep -q '/usr/local/lib/infraguard-master/master/infraguard_alerts.py' "$OLD_ALERTS_COMMAND"; then
        rm -f -- "$OLD_ALERTS_COMMAND" &&
            log_info "Removed the old $OLD_ALERTS_COMMAND (now $MASTER_ALERTS_COMMAND)."
    fi

    echo
    echo "InfraGuard Master installation completed."
    echo "Version: $MASTER_VERSION"
    echo "User: $MASTER_USER"
    echo "Software: $MASTER_INSTALL_DIR"
    echo "Configuration: $MASTER_CONFIG_DIR"
    echo "State: $MASTER_STATE_DIR"
    echo "Logs: $MASTER_LOG_DIR"
    echo "Operator API: $OPERATOR_SOCKET (add an operator: sudo usermod -aG $OPERATOR_GROUP <user>)"

    offer_alert_setup
}

parse_installer_args "$@" || exit 2
main
