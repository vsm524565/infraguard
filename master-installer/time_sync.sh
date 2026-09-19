#!/bin/bash

# InfraGuard
# Master Host Time Synchronization Bootstrap

set -o errexit
set -o nounset
set -o pipefail

TIME_SYNC_STATE_DIR="${INFRAGUARD_MASTER_STATE_DIR:-/var/lib/infraguard-master}"
TIME_SYNC_MARKER="$TIME_SYNC_STATE_DIR/time-sync-bootstrap-v1"

CHRONY_CONFIG=""
CHRONY_SERVICE=""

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

    log_time_sync "Added chrony setting: $setting"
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
}

activate_chrony() {

    log_time_sync "Enabling chrony service."

    systemctl enable "$CHRONY_SERVICE"

    log_time_sync "Starting chrony service."

    systemctl restart "$CHRONY_SERVICE"
}

verify_time_sync() {

    log_time_sync "Waiting for time synchronization."

    if ! chronyc waitsync 10; then
        echo "ERROR: Chrony did not synchronize within the expected time." >&2
        chronyc tracking >&2 || true
        chronyc sources -v >&2 || true
        return 1
    fi

    log_time_sync "Time synchronization verified."

    chronyc tracking
}

initialize_time_sync() {

    if [[ -f "$TIME_SYNC_MARKER" ]]; then
        log_time_sync "Time-sync bootstrap already completed."
        return 0
    fi

    install_chrony
    configure_chrony
    activate_chrony
    verify_time_sync

    install -d \
        -o root \
        -g root \
        -m 0750 \
        "$TIME_SYNC_STATE_DIR"

    printf '%s\n' \
        "InfraGuard Master time-sync bootstrap completed." \
        > "$TIME_SYNC_MARKER"

    chmod 0640 "$TIME_SYNC_MARKER"

    log_time_sync "Time-sync bootstrap completed."
}
