#!/usr/bin/env bash

# InfraGuard
# Domain probe installer: set up the local domain probe on this machine.
#
#   sudo domain-monitor/install-probe.sh install --master-url http://MASTER:8080 \
#        --domain vivekshyamm.com [--marker TEXT] [--no-www] [--probe-id ID] [--timezone ZONE]
#   sudo domain-monitor/install-probe.sh uninstall [--purge]
#
# install is safe to run again: programs are replaced, while existing
# configuration, key and state are kept (options that would change them
# are then ignored, and the script says so).
#
# What it creates (separate from an InfraGuard Agent on the same machine):
#   /usr/local/lib/infraguard-domain-probe/   programs (root, 0755)
#   /etc/infraguard-domain-probe/             domains.json, domain-probe.conf,
#                                             domain-probe.key (probe user, 0600)
#   /var/lib/infraguard-domain-probe/         dispatcher state and spool
#   /etc/cron.d/infraguard-domain-probe       one dispatcher run per minute,
#                                             as the infraguard-probe user,
#                                             logged with logger (journal or syslog)
#
# --domains-dir DIR (same host as a Master installed with --with-panel):
# the dispatcher reads DIR/domains.json, the configuration the panel saves
# (/etc/infraguard-domains), instead of its own. The probe user joins
# infraguard-domain-read, the only group that may read it. The choice is
# kept in the cron entry: a later install without the option keeps it, and
# --domains-dir /etc/infraguard-domain-probe switches back. A probe on
# another host is never repointed by the Master.
#
# uninstall removes the cron entry and the programs and keeps the rest;
# --purge also removes the configuration, key, state and user.
#
# INFRAGUARD_PROBE_ROOT prefixes every path (tests only).

set -uo pipefail
export LC_ALL=C

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIX="${INFRAGUARD_PROBE_ROOT:-}"
PROGRAM_DIR="/usr/local/lib/infraguard-domain-probe"
CONFIG_DIR="/etc/infraguard-domain-probe"
STATE_DIR="/var/lib/infraguard-domain-probe"
CRON_FILE="/etc/cron.d/infraguard-domain-probe"
PROBE_USER="infraguard-probe"
DOMAIN_READ_GROUP="infraguard-domain-read"
PROGRAMS=(domain-dispatch.sh schedule.sh spool.sh domain-probe.sh domain-submit.py)

die() {
    printf 'ERROR: %s\n' "$2" >&2
    exit "$1"
}

say() {
    printf '%s\n' "$*"
}

# ---------------------------------------------------------------- checks

detect_package_manager() {
    PACKAGE_MANAGER=""
    if command -v apt-get >/dev/null 2>&1; then PACKAGE_MANAGER="apt-get"
    elif command -v dnf >/dev/null 2>&1; then PACKAGE_MANAGER="dnf"
    elif command -v yum >/dev/null 2>&1; then PACKAGE_MANAGER="yum"
    fi
}

check_prerequisites() {
    local command package missing=()
    local -a required=(bash jq curl dig openssl flock timeout python3 date logger getent useradd install)
    detect_package_manager
    # Packages for tools a minimal image may lack; dig differs by family.
    local dig_package="bind-utils"
    [[ "$PACKAGE_MANAGER" == "apt-get" ]] && dig_package="dnsutils"
    local -A packages=([jq]=jq [curl]=curl [openssl]=openssl [dig]="$dig_package")

    for command in "${required[@]}"; do
        command -v "$command" >/dev/null 2>&1 || missing+=("$command")
    done
    for command in "${missing[@]}"; do
        package="${packages[$command]:-}"
        [[ -n "$package" && -n "$PACKAGE_MANAGER" ]] || die 1 "required command not found: $command"
        say "Installing missing package: $package"
        if [[ "$PACKAGE_MANAGER" == "apt-get" ]]; then
            DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "$package" >/dev/null || die 1 "cannot install $package"
        else
            "$PACKAGE_MANAGER" install -y -q "$package" >/dev/null || die 1 "cannot install $package"
        fi
        command -v "$command" >/dev/null 2>&1 || die 1 "$command still not found after installing $package"
    done
    ((BASH_VERSINFO[0] > 4 || (BASH_VERSINFO[0] == 4 && BASH_VERSINFO[1] >= 4))) ||
        die 1 "bash 4.4 or later is required"
    [[ -d "$PREFIX/etc/cron.d" ]] || die 1 "no /etc/cron.d: install cron (Debian, Ubuntu) or cronie (AlmaLinux) first"
}

# --------------------------------------------------------------- install

write_if_missing() {
    local file="$1" mode="$2" owner="$3" content="$4"
    if [[ -e "$file" ]]; then
        say "Kept existing $file"
        return 1
    fi
    install -m "$mode" /dev/null "$file" || die 1 "cannot create $file"
    printf '%s' "$content" >"$file" || die 1 "cannot write $file"
    chown "$owner" "$file" || die 1 "cannot set the owner of $file"
    say "Created $file"
}

cmd_install() {
    local master_url="" probe_id="local-1" domain="" marker="" include_www=true zone="UTC" marker_set=0
    local domains_dir="" zone_set=0 www_set=0
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --master-url) [[ $# -ge 2 ]] || die 2 "--master-url needs a value"; master_url="$2"; shift 2 ;;
            --probe-id) [[ $# -ge 2 ]] || die 2 "--probe-id needs a value"; probe_id="$2"; shift 2 ;;
            --domain) [[ $# -ge 2 ]] || die 2 "--domain needs a value"; domain="${2,,}"; shift 2 ;;
            --marker) [[ $# -ge 2 ]] || die 2 "--marker needs a value"; marker="$2"; marker_set=1; shift 2 ;;
            --no-www) include_www=false; www_set=1; shift ;;
            --timezone) [[ $# -ge 2 ]] || die 2 "--timezone needs a value"; zone="$2"; zone_set=1; shift 2 ;;
            --domains-dir) [[ $# -ge 2 ]] || die 2 "--domains-dir needs a value"; domains_dir="$2"; shift 2 ;;
            *) die 2 "unknown option: $1" ;;
        esac
    done

    if [[ -n "$domains_dir" ]]; then
        [[ "$domains_dir" =~ ^(/[A-Za-z0-9._-]+)+$ && "$domains_dir" != *"/."* ]] ||
            die 2 "--domains-dir must be an absolute, normalized directory path"
    elif [[ -f "$PREFIX$CRON_FILE" ]]; then
        domains_dir="$(sed -n 's/^INFRAGUARD_CONFIG_DIR=//p' "$PREFIX$CRON_FILE")"
        [[ -z "$domains_dir" || "$domains_dir" == "$CONFIG_DIR" ]] ||
            say "Kept INFRAGUARD_CONFIG_DIR=$domains_dir (use --domains-dir to change it)"
    fi
    domains_dir="${domains_dir:-$CONFIG_DIR}"
    local shared=0
    [[ "$domains_dir" != "$CONFIG_DIR" ]] && shared=1
    if ((shared)) && [[ -n "$domain$marker" || $zone_set -eq 1 || $www_set -eq 1 ]]; then
        die 2 "--domain, --marker, --no-www and --timezone apply to the probe's own domains.json; with --domains-dir the panel manages the domains"
    fi

    local first_install=1
    if [[ -e "$PREFIX$CONFIG_DIR/domain-probe.conf" ]] &&
       { ((shared)) || [[ -e "$PREFIX$CONFIG_DIR/domains.json" ]]; }; then
        first_install=0
    fi
    if ((first_install)); then
        if ((shared)); then
            [[ -n "$master_url" ]] || die 2 "first install needs --master-url"
        else
            [[ -n "$master_url" && -n "$domain" ]] ||
                die 2 "first install needs --master-url and --domain (or --domains-dir on a Master with the panel)"
        fi
    fi
    [[ -z "$master_url" || "$master_url" =~ ^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?$ ]] ||
        die 2 "--master-url must look like http://host:8080 (no path)"
    [[ "$probe_id" =~ ^[a-z0-9][a-z0-9-]{0,31}$ ]] || die 2 "--probe-id: 1-32 lowercase letters, digits or dashes"
    [[ -z "$domain" || "$domain" =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.com$ ]] ||
        die 2 "--domain must be a registered .com name"
    if ((marker_set)); then
        [[ -n "$marker" && ${#marker} -le 1024 && "$marker" != *$'\n'* ]] ||
            die 2 "--marker must be one line of 1-1024 characters"
    fi

    check_prerequisites

    if ! getent passwd "$PROBE_USER" >/dev/null 2>&1; then
        useradd --system --no-create-home --home-dir "$STATE_DIR" --shell /usr/sbin/nologin \
            "$PROBE_USER" || die 1 "cannot create user $PROBE_USER"
        say "Created user $PROBE_USER"
    fi

    local file
    install -d -m 0755 "$PREFIX$PROGRAM_DIR" || die 1 "cannot create $PROGRAM_DIR"
    for file in "${PROGRAMS[@]}"; do
        [[ -f "$SOURCE_DIR/$file" ]] || die 1 "missing program next to this script: $file"
        install -m 0755 "$SOURCE_DIR/$file" "$PREFIX$PROGRAM_DIR/$file" || die 1 "cannot install $file"
    done
    say "Installed programs in $PROGRAM_DIR"

    install -d -m 0750 "$PREFIX$CONFIG_DIR" && chown "root:$PROBE_USER" "$PREFIX$CONFIG_DIR" ||
        die 1 "cannot create $CONFIG_DIR"
    install -d -m 0750 "$PREFIX$STATE_DIR" && chown "$PROBE_USER:$PROBE_USER" "$PREFIX$STATE_DIR" ||
        die 1 "cannot create $STATE_DIR"

    local config
    if ((shared)); then
        getent group "$DOMAIN_READ_GROUP" >/dev/null 2>&1 ||
            die 1 "group $DOMAIN_READ_GROUP not found: install the Master with --with-panel first"
        [[ -f "$PREFIX$domains_dir/domains.json" && ! -L "$PREFIX$domains_dir/domains.json" ]] ||
            die 1 "$domains_dir/domains.json not found: save a domain in the panel first"
        if [[ " $(id -nG "$PROBE_USER" 2>/dev/null) " != *" $DOMAIN_READ_GROUP "* ]]; then
            usermod -a -G "$DOMAIN_READ_GROUP" "$PROBE_USER" ||
                die 1 "cannot add $PROBE_USER to $DOMAIN_READ_GROUP"
            say "Added $PROBE_USER to $DOMAIN_READ_GROUP (reads $domains_dir)"
        fi
    else
        config="$(jq -n --arg d "$domain" --arg tz "$zone" --arg m "$marker" --argjson www "$include_www" '
            {schema: "infraguard.domain-config", schema_version: 1, revision: 1, timezone: $tz,
             probe_label: "local",
             domains: [{domain: $d, include_www: $www} + (if $m == "" then {} else {marker: $m} end)]}')"
        if write_if_missing "$PREFIX$CONFIG_DIR/domains.json" 0640 "root:$PROBE_USER" "$config"$'\n'; then
            :
        elif [[ -n "$domain$marker" || "$zone" != UTC || "$include_www" == false ]]; then
            say "  (--domain, --marker, --no-www and --timezone apply to a new domains.json only; edit it to change them)"
        fi
    fi
    INFRAGUARD_CONFIG_DIR="$PREFIX$domains_dir" "$PREFIX$PROGRAM_DIR/domain-dispatch.sh" validate ||
        die 1 "$domains_dir/domains.json is not valid; fix it and run install again"

    write_if_missing "$PREFIX$CONFIG_DIR/domain-probe.conf" 0640 "root:$PROBE_USER" \
        "MASTER_URL=$master_url"$'\n'"PROBE_ID=$probe_id"$'\n'"PRIVATE_KEY=$CONFIG_DIR/domain-probe.key"$'\n' ||
        { [[ -n "$master_url" ]] && say "  (--master-url and --probe-id apply to a new domain-probe.conf only)"; }

    local key="$PREFIX$CONFIG_DIR/domain-probe.key"
    if [[ ! -e "$key" ]]; then
        (umask 077 && openssl genpkey -algorithm ED25519 -out "$key" 2>/dev/null) ||
            die 1 "cannot create $CONFIG_DIR/domain-probe.key"
        say "Created the probe key pair"
    fi
    chown "$PROBE_USER:$PROBE_USER" "$key" && chmod 0600 "$key" || die 1 "cannot protect the probe key"
    openssl pkey -in "$key" -pubout -out "${key%.key}.pub" 2>/dev/null && chmod 0644 "${key%.key}.pub" ||
        die 1 "cannot write the public key"

    local cron
    cron="# InfraGuard domain probe: one dispatcher run a minute (install-probe.sh).
# The dispatcher decides which checks are due from domains.json.
SHELL=/bin/bash
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
INFRAGUARD_CONFIG_DIR=$domains_dir
INFRAGUARD_STATE_DIR=$STATE_DIR
INFRAGUARD_DOMAIN_PROBE_CONF=$CONFIG_DIR/domain-probe.conf
INFRAGUARD_DOMAIN_SUBMITTER=$PROGRAM_DIR/domain-submit.py
* * * * * $PROBE_USER $PROGRAM_DIR/domain-dispatch.sh run 2>&1 | logger -t infraguard-domain-probe
"
    local temp
    temp="$(mktemp "$PREFIX/etc/cron.d/.infraguard-domain-probe.XXXXXX")" || die 1 "cannot write in /etc/cron.d"
    printf '%s' "$cron" >"$temp" && chmod 0644 "$temp" && mv -f -- "$temp" "$PREFIX$CRON_FILE" ||
        { rm -f -- "$temp"; die 1 "cannot write $CRON_FILE"; }
    say "Installed $CRON_FILE (runs every minute as $PROBE_USER)"

    say ""
    say "Probe public key ($CONFIG_DIR/domain-probe.pub):"
    cat -- "${key%.key}.pub"
    local id
    id="$(sed -n 's/^PROBE_ID=//p' "$PREFIX$CONFIG_DIR/domain-probe.conf")"
    say ""
    say "Register it on the Master (copy the .pub file there first):"
    say "  sudo -u infraguard-master /usr/local/lib/infraguard-master/master/domain-probes.sh add $id --public-key domain-probe.pub --domain $(jq -r '[.domains[].domain] | join(" --domain ")' "$PREFIX$domains_dir/domains.json")"
    say "Until then the Master refuses its results (403); they stay in the spool for up to 24 hours."
    say "Logs: journalctl -t infraguard-domain-probe (or /var/log/syslog, /var/log/messages)"
}

cmd_uninstall() {
    local purge=0
    [[ "${1:-}" == "--purge" ]] && purge=1 && shift
    [[ $# -eq 0 ]] || die 2 "uninstall takes only --purge"
    rm -f -- "$PREFIX$CRON_FILE" && say "Removed $CRON_FILE"
    rm -rf -- "$PREFIX$PROGRAM_DIR" && say "Removed $PROGRAM_DIR"
    if ((purge)); then
        rm -rf -- "$PREFIX$CONFIG_DIR" "$PREFIX$STATE_DIR" && say "Removed $CONFIG_DIR and $STATE_DIR"
        if getent passwd "$PROBE_USER" >/dev/null 2>&1; then
            userdel "$PROBE_USER" && say "Removed user $PROBE_USER"
        fi
    else
        say "Kept $CONFIG_DIR (configuration and key) and $STATE_DIR (state, spool); --purge removes them"
    fi
}

main() {
    if [[ -z "$PREFIX" && "$(id -u)" -ne 0 ]]; then
        die 2 "run as root: sudo $0 $*"
    fi
    case "${1:-}" in
        install) shift; cmd_install "$@" ;;
        uninstall) shift; cmd_uninstall "$@" ;;
        *) die 2 "usage: install-probe.sh install --master-url URL (--domain NAME [...] | --domains-dir DIR) | uninstall [--purge]" ;;
    esac
}

main "$@"
