#!/bin/bash

# InfraGuard
# Host Time Synchronization Bootstrap

set -o errexit
set -o nounset
set -o pipefail

TIME_SYNC_STATE_DIR="${INFRAGUARD_STATE_DIR:-/var/lib/infraguard}"
TIME_SYNC_MARKER="$TIME_SYNC_STATE_DIR/time-sync-bootstrap-v1"

CHRONY_CONFIG=""
CHRONY_SERVICE=""

# Optional internal time servers (installer option), for networks that
# cannot reach the distribution's public NTP pool (finding 9). They are
# added alongside the existing sources, inside a marked block that a
# later install replaces; an install without the option leaves the block
# as it is.
TIME_SYNC_SERVERS="${INFRAGUARD_TIME_SERVERS:-}"
TIME_SYNC_BLOCK_BEGIN="# BEGIN InfraGuard time servers"
TIME_SYNC_BLOCK_END="# END InfraGuard time servers"

log_time_sync() {
    local message="$1"
    printf '[TIME-SYNC] %s\n' "$message"
}

detect_chrony_configuration() {

    if [[ -f /etc/chrony/chrony.conf ]]; then
        CHRONY_CONFIG="/etc/chrony/chrony.conf"
        CHRONY_SERVICE="chrony"
        return 0
    fi

    if [[ -f /etc/chrony.conf ]]; then
        CHRONY_CONFIG="/etc/chrony.conf"
        CHRONY_SERVICE="chronyd"
        return 0
    fi

    if [[ "$PACKAGE_MANAGER" == "apt-get" ]]; then
        CHRONY_CONFIG="/etc/chrony/chrony.conf"
        CHRONY_SERVICE="chrony"
    else
        CHRONY_CONFIG="/etc/chrony.conf"
        CHRONY_SERVICE="chronyd"
    fi
}

install_chrony() {

    if command -v chronyc >/dev/null 2>&1; then
        log_time_sync "chrony is already installed."
        return 0
    fi

    log_time_sync "Installing chrony."

    case "$PACKAGE_MANAGER" in
        apt-get)
            apt-get install -y chrony
            ;;

        dnf|yum)
            "$PACKAGE_MANAGER" install -y chrony
            ;;

        *)
            echo "ERROR: Unsupported package manager: $PACKAGE_MANAGER" >&2
            return 1
            ;;
    esac
}

ensure_chrony_setting() {

    local pattern="$1"
    local setting="$2"

    if grep -Eq "$pattern" "$CHRONY_CONFIG"; then
        return 0
    fi

    printf '%s\n' "$setting" >> "$CHRONY_CONFIG"
}

configure_chrony() {

    detect_chrony_configuration

    if [[ ! -f "$CHRONY_CONFIG" ]]; then
        echo "ERROR: Chrony configuration file not found: $CHRONY_CONFIG" >&2
        return 1
    fi

    log_time_sync "Using configuration: $CHRONY_CONFIG"
    log_time_sync "Using service: $CHRONY_SERVICE"

    ensure_chrony_setting \
        '^[[:space:]]*driftfile[[:space:]]+' \
        'driftfile /var/lib/chrony/chrony.drift'

    ensure_chrony_setting \
        '^[[:space:]]*rtcsync([[:space:]]|$)' \
        'rtcsync'

    ensure_chrony_setting \
        '^[[:space:]]*makestep[[:space:]]+1([.]0)?[[:space:]]+3([[:space:]]|$)' \
        'makestep 1 3'

    configure_time_servers || return 1
}

# Host names or IPv4/IPv6 addresses separated by single spaces. Each one
# starts with a letter, digit or ":" so it cannot be read as an option.
# read -a splits without glob expansion, so "*" is checked as written.
valid_time_servers() {

    local servers=()
    local server
    local LC_ALL=C

    # Printable ASCII words and single spaces only: no tabs or newlines.
    [[ "$1" =~ ^[!-~]+(\ [!-~]+)*$ ]] || return 1

    read -r -a servers <<< "$1"

    for server in "${servers[@]}"; do
        [[ "$server" =~ ^[A-Za-z0-9:][A-Za-z0-9.:-]{0,252}$ ]] || return 1
    done
}


# Write the InfraGuard block of server lines into the chrony config.
configure_time_servers() {

    local servers=()
    local server
    local staged

    [[ -n "$TIME_SYNC_SERVERS" ]] || return 0

    if ! valid_time_servers "$TIME_SYNC_SERVERS"; then
        echo "ERROR: INFRAGUARD_TIME_SERVERS must be host names or IP addresses separated by single spaces." >&2
        return 1
    fi

    read -r -a servers <<< "$TIME_SYNC_SERVERS"

    staged="$(mktemp)" || return 1

    # Everything except a previous InfraGuard block, then the new block.
    if ! {
        awk -v begin="$TIME_SYNC_BLOCK_BEGIN" -v end="$TIME_SYNC_BLOCK_END" '
            $0 == begin { skip = 1; next }
            $0 == end   { skip = 0; next }
            !skip
        ' "$CHRONY_CONFIG" &&
        printf '%s\n' "$TIME_SYNC_BLOCK_BEGIN" &&
        printf 'server %s iburst\n' "${servers[@]}" &&
        printf '%s\n' "$TIME_SYNC_BLOCK_END"
    } > "$staged"; then
        rm -f -- "$staged"
        return 1
    fi

    # Rewrite in place so the file keeps its owner, mode and SELinux label.
    if ! cat "$staged" > "$CHRONY_CONFIG"; then
        rm -f -- "$staged"
        return 1
    fi

    rm -f -- "$staged"

    log_time_sync "Time servers configured: ${servers[*]}"
}

activate_chrony() {

    log_time_sync "Enabling chrony service."

    systemctl enable "$CHRONY_SERVICE"

    log_time_sync "Starting chrony service."

    systemctl restart "$CHRONY_SERVICE"
}

is_time_synchronized() {

    if [[ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null || true)" == "yes" ]]; then
        return 0
    fi

    return 1
}

verify_time_sync() {

    log_time_sync "Waiting for time synchronization."

    if chronyc waitsync 10; then
        if is_time_synchronized; then
            log_time_sync "Time synchronization verified."
            chronyc tracking
            return 0
        fi
    fi

    log_time_sync "Chrony did not report synchronized system time."
    log_time_sync "If public NTP is blocked, set INFRAGUARD_TIME_SERVERS to an internal time server."

    chronyc tracking >&2 || true
    chronyc sources -v >&2 || true

    return 1
}

synchronize_time() {

    if is_time_synchronized; then
        log_time_sync "System clock is already synchronized."
        return 0
    fi

    log_time_sync "System clock is not synchronized."

    if ! chronyc makestep; then
        echo "ERROR: Failed to step system clock using chrony." >&2
        return 1
    fi

    verify_time_sync
}

ensure_time_synchronized() {
    if is_time_synchronized; then
        log_time_sync "System clock is synchronized."
        return 0
    fi

    log_time_sync "System clock is not synchronized."
    log_time_sync "Attempting time synchronization."

    if ! chronyc makestep; then
        echo "ERROR: Time synchronization failed." >&2
        return 1
    fi

    log_time_sync "Waiting for chrony to confirm synchronization."

    if ! chronyc waitsync 10; then
        echo "ERROR: Chrony did not reach synchronization state." >&2
        chronyc tracking >&2 || true
        chronyc sources -v >&2 || true
        return 1
    fi

    if is_time_synchronized; then
        log_time_sync "Time synchronization verified."
        return 0
    fi

    echo "ERROR: System clock is still not synchronized." >&2
    chronyc tracking >&2 || true
    chronyc sources -v >&2 || true
    return 1
}

# Bootstrap host time synchronization before Agent installation.
initialize_time_sync() {
    # Reject unsafe bootstrap state paths.
    if [[ -L "$TIME_SYNC_STATE_DIR" ||
          -L "$TIME_SYNC_MARKER" ]]; then
        log_time_sync "ERROR: Bootstrap state path contains a symlink."
        return 1
    fi

    # Every prerequisite operation must report its failure.
    install_chrony || return 1
    configure_chrony || return 1
    activate_chrony || return 1

    if [[ -f "$TIME_SYNC_MARKER" ]]; then
        log_time_sync "Existing bootstrap marker found; checking synchronization."
    else
        log_time_sync "First-time synchronization bootstrap."
    fi

    synchronize_time || return 1

    # Validate state paths again before writing the marker.
    if [[ -L "$TIME_SYNC_STATE_DIR" ||
          -L "$TIME_SYNC_MARKER" ]]; then
        log_time_sync "ERROR: Unsafe bootstrap state path."
        return 1
    fi

    install -d \
        -o root \
        -g root \
        -m 0700 \
        "$TIME_SYNC_STATE_DIR" || return 1

    printf '%s\n' \
        "InfraGuard time-sync bootstrap completed." \
        > "$TIME_SYNC_MARKER" || return 1

    chmod 0640 "$TIME_SYNC_MARKER" || return 1

    log_time_sync "Time-sync bootstrap completed."
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
    case "${1:-}" in
        runtime)
            ensure_time_synchronized
            ;;

        install)
            initialize_time_sync
            ;;

        *)
            echo "ERROR: Usage: $0 {install|runtime}" >&2
            exit 1
            ;;
    esac
fi
