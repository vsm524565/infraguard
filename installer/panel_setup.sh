#!/bin/bash
# shellcheck disable=SC2034  # variables are read by master-installer/install.sh

# InfraGuard Master: opt-in panel provisioning (--with-panel).
#
# Sourced by the Master installer (installer/install.sh in the package).
# Sourcing only defines variables and functions; nothing runs unless the
# installer was given --with-panel. Contract: docs/architecture/panel-isolation.md.
#
# What --with-panel does, inside the Master installation transaction:
#   preflight   panel_preflight: platform, existing services and layout,
#               paths, TLS inputs and every migration source. Refuses an
#               active or running panel, and ambiguous or colliding stores.
#   setup       panel_setup, after the package is installed:
#                 provisioning lock -> backups (contents, owner, group, mode)
#                 -> alert engine quiesced -> identity and groups -> layout
#                 -> TLS copied -> panel.json written or updated -> store
#                 migrated under its locks (staged, checksummed, renamed)
#                 -> units installed (never enabled or started) -> labels
#                 -> verification.
#   rollback    panel_rollback, from the Master rollback: restores every
#               recorded file, owner and mode, removes what it created,
#               and keeps the source store and the backup.
#   finish      panel_finish, at exit. After a successful migration the
#               backup (a verified snapshot of the source store, the old
#               configuration, owners and modes) is kept, and the source is
#               deleted only if, under its locks again, it still matches the
#               snapshot; otherwise it is kept and reported. Without a
#               migration the backup is removed. On failure all is kept.
# This is a sequence of individually backed-up changes, not one atomic step.
#
# INFRAGUARD_PANEL_ROOT prefixes every panel path (tests only). panel.json
# always names the production paths.

PANEL_ENABLED="false"
PANEL_ORIGIN=""
PANEL_LISTEN=""
PANEL_TLS_CERT_SOURCE=""
PANEL_TLS_KEY_SOURCE=""

PANEL_ROOT="${INFRAGUARD_PANEL_ROOT:-}"
PANEL_USER="infraguard-panel"
PANEL_GROUP="infraguard-panel"
PANEL_NOTIFY_GROUP="infraguard-notify-read"
PANEL_DOMAIN_GROUP="infraguard-domain-read"
PANEL_MASTER_GROUP="infraguard-master"
PANEL_OPERATOR_GROUP="infraguard-operator"
PANEL_DEFAULT_LISTEN="127.0.0.1"
PANEL_DEFAULT_PORT=8443

# Production paths (what panel.json, the units and isolation.py name).
PANEL_CONFIG_DIR="/etc/infraguard-panel"
PANEL_JSON="$PANEL_CONFIG_DIR/panel.json"
PANEL_TLS_CERT="$PANEL_CONFIG_DIR/tls.crt"
PANEL_TLS_KEY="$PANEL_CONFIG_DIR/tls.key"
PANEL_CREDENTIALS="$PANEL_CONFIG_DIR/credentials.json"
PANEL_STATE_ROOT="/var/lib/infraguard-panel"
PANEL_SETUP_DIR="$PANEL_STATE_ROOT/domain-setup"
PANEL_NOTIFY_DIR="$PANEL_SETUP_DIR/notifications"
PANEL_DOMAINS_DIR="/etc/infraguard-domains"
PANEL_DOMAINS_FILE="$PANEL_DOMAINS_DIR/domains.json"

PANEL_UNIT_PATH="${INFRAGUARD_PANEL_UNIT_PATH:-/etc/systemd/system/infraguard-panel.service}"
PANEL_ALERTS_DROPIN_PATH="${INFRAGUARD_PANEL_ALERTS_DROPIN_PATH:-/etc/systemd/system/infraguard-alerts.service.d/notifications.conf}"
PANEL_SETUP_LOCK="${INFRAGUARD_PANEL_SETUP_LOCK:-/var/lib/infraguard-master-installer/panel-setup.lock}"
# Trees the panel unit cannot see (ProtectHome, PrivateTmp, InaccessiblePaths
# in infraguard-panel.service): a credentials or TLS file named there by an
# existing panel.json would be unreadable at start.
PANEL_HIDDEN_PATHS="/root /home /run/user /tmp /var/tmp /etc/infraguard-master /var/lib/infraguard-master"
PANEL_LOCK_WAIT="${INFRAGUARD_PANEL_LOCK_WAIT:-10}"          # seconds, store locks
PANEL_ALERTS_WAIT="${INFRAGUARD_PANEL_ALERTS_WAIT:-60}"      # seconds, running alert pass

# The layout, one entry per line: path|kind|owner|group|mode|match.
# match: exact; mask (no permission bit beyond mode; a stricter existing
# mode is kept); or read (mask, and owner and group can read: a file the
# panel opens at start, so a stricter root-only mode is not kept).
# Must agree with master/panel/isolation.py (tests/test_master_panel_install.sh
# checks); panel.json, the TLS pair and the credentials are installer-only.
PANEL_LAYOUT="$PANEL_CONFIG_DIR|dir|root|$PANEL_GROUP|0750|exact
$PANEL_JSON|file|root|$PANEL_GROUP|0640|exact
$PANEL_TLS_CERT|file|root|$PANEL_GROUP|0644|read
$PANEL_TLS_KEY|file|root|$PANEL_GROUP|0640|exact
$PANEL_CREDENTIALS|file|root|$PANEL_GROUP|0640|exact
$PANEL_STATE_ROOT|dir|$PANEL_USER|$PANEL_NOTIFY_GROUP|0710|exact
$PANEL_SETUP_DIR|dir|$PANEL_USER|$PANEL_NOTIFY_GROUP|0710|exact
$PANEL_SETUP_DIR/domain-setup.lock|file|$PANEL_USER|$PANEL_GROUP|0600|mask
$PANEL_SETUP_DIR/domain-setup-audit.jsonl|file|$PANEL_USER|$PANEL_GROUP|0640|mask
$PANEL_NOTIFY_DIR|dir|$PANEL_USER|$PANEL_NOTIFY_GROUP|2750|exact
$PANEL_NOTIFY_DIR/domain-notifications.json|file|$PANEL_USER|$PANEL_NOTIFY_GROUP|0640|exact
$PANEL_NOTIFY_DIR/notifications.lock|file|$PANEL_USER|$PANEL_NOTIFY_GROUP|0600|mask
$PANEL_NOTIFY_DIR/notifications-audit.jsonl|file|$PANEL_USER|$PANEL_NOTIFY_GROUP|0640|mask
$PANEL_DOMAINS_DIR|dir|$PANEL_USER|$PANEL_DOMAIN_GROUP|2750|exact
$PANEL_DOMAINS_FILE|file|$PANEL_USER|$PANEL_DOMAIN_GROUP|0644|mask"

# Files a store directory may hold. Leftover temporary files of an
# interrupted save (.<name>.save-*) are not migrated; anything else stops.
PANEL_SETUP_FILES="domain-setup.lock domain-setup-audit.jsonl"
PANEL_NOTIFY_FILES="domain-notifications.json notifications.lock notifications-audit.jsonl"

# Transaction state.
PANEL_SETUP_STARTED="false"
PANEL_BACKUP_DIR=""
PANEL_LOCK_FD=""
PANEL_STORE_SOURCE=""        # store directory to migrate, from preflight
PANEL_CONFIG_SOURCE=""       # domains.json to migrate, from preflight
PANEL_EXISTING_JSON="false"
PANEL_STORE_INSTALLED="false"
PANEL_STAGING=""
PANEL_ALERTS_STOPPED="false"

panel_path() {   # the actual path of a production path
    printf '%s%s' "$PANEL_ROOT" "$1"
}

panel_fail() {
    log_error "Panel: $1"
    echo "ERROR: $1" >&2
    return 1
}

panel_owner_of() {   # owner:group of an existing path (tests replace this)
    stat -c '%U:%G' -- "$1"
}

# ------------------------------------------------------------------ options

panel_validate_options() {
    if [[ "$PANEL_ENABLED" != "true" ]]; then
        if [[ -n "$PANEL_ORIGIN$PANEL_LISTEN$PANEL_TLS_CERT_SOURCE$PANEL_TLS_KEY_SOURCE" ]]; then
            echo "ERROR: --panel-* options need --with-panel." >&2
            return 1
        fi
        return 0
    fi
    if [[ -n "$PANEL_TLS_CERT_SOURCE" && -z "$PANEL_TLS_KEY_SOURCE" ]] ||
       [[ -z "$PANEL_TLS_CERT_SOURCE" && -n "$PANEL_TLS_KEY_SOURCE" ]]; then
        echo "ERROR: --panel-tls-cert and --panel-tls-key must be given together." >&2
        return 1
    fi
    if [[ -n "$PANEL_ORIGIN" &&
          ! "$PANEL_ORIGIN" =~ ^https://[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?(:[0-9]{1,5})?$ ]]; then
        echo "ERROR: --panel-origin must look like https://panel.example.com:8443 (lowercase, no path)." >&2
        return 1
    fi
    if [[ -n "$PANEL_LISTEN" && ! "$PANEL_LISTEN" =~ ^[A-Za-z0-9.:-]{1,253}$ ]]; then
        echo "ERROR: --panel-listen must be an address or host name." >&2
        return 1
    fi
    local source
    for source in "$PANEL_TLS_CERT_SOURCE" "$PANEL_TLS_KEY_SOURCE"; do
        if [[ -n "$source" && "$source" != /* ]]; then
            echo "ERROR: TLS file paths must be absolute: $source" >&2
            return 1
        fi
    done
}

# -------------------------------------------------------------- python helper

# Runs the packaged code (never the caller's environment: -I).
panel_py() {
    python3 -I - "$MASTER_INSTALL_DIR" "$@" <<'PY'
import hashlib, json, os, sys
install, command, args = sys.argv[1], sys.argv[2], sys.argv[3:]
sys.path[:0] = [os.path.join(install, "master", "panel"), os.path.join(install, "master")]

def read_json(path):
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    return data

if command == "get":            # FILE KEY -> value (empty when absent)
    value = read_json(args[0]).get(args[1])
    print("" if value is None else value)
elif command == "write":        # OLD|- NEW origin listen cert key creds domains state
    old, new, origin, listen, cert, key, creds, domains, state = args
    data = read_json(old) if old != "-" else {}
    if old == "-":
        data = {"origin": origin, "listen": listen or "127.0.0.1", "port": 8443,
                "credentials": creds, "tls_cert": cert, "tls_key": key}
    elif cert != "-":
        data["tls_cert"], data["tls_key"] = cert, key
    data["domain_config"], data["domain_state_dir"] = domains, state
    with open(new, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
elif command == "validate":     # FILE: the panel's own checks, fixed paths
    import app, isolation
    config = app.load_config(args[0])
    failure = isolation.check_config(config)
    if failure:
        raise SystemExit(f"{failure[0]}: {failure[1]}")
elif command == "store":        # DIR: store and journals readable, open intents
    import domain_notifications
    directory = args[0]
    notes = os.path.join(directory, "notifications")
    store = os.path.join(notes, "domain-notifications.json")
    if os.path.exists(store):
        with open(store, "rb") as handle:
            domain_notifications.load(handle.read())   # the engine's own schema check
    for journal in (os.path.join(directory, "domain-setup-audit.jsonl"),
                    os.path.join(notes, "notifications-audit.jsonl")):
        if not os.path.exists(journal):
            continue
        last = None
        with open(journal, "rb") as handle:
            for number, line in enumerate(handle, 1):
                try:
                    last = json.loads(line)
                except ValueError:
                    raise SystemExit(f"{journal}: line {number} is not a record")
        if isinstance(last, dict) and last.get("event") == "intent":
            print(f"open intent carried over: {os.path.basename(journal)}")
elif command == "hash":         # FILE...
    for path in args:
        with open(path, "rb") as handle:
            print(hashlib.sha256(handle.read()).hexdigest(), path)
else:
    raise SystemExit(f"unknown helper command {command}")
PY
}

# ---------------------------------------------------------------- preflight

panel_existing_value() {   # KEY from an existing panel.json (empty when absent)
    local file
    file="$(panel_path "$PANEL_JSON")"
    [[ -f "$file" ]] || return 0
    python3 -I -c 'import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
if not isinstance(data, dict): raise SystemExit("panel.json is not a JSON object")
value = data.get(sys.argv[2])
print("" if value is None else value)' "$file" "$1"
}

panel_store_populated() {   # DIR holds saved state (a journal or a store)
    local dir="$1"
    [[ -s "$dir/domain-setup-audit.jsonl" || -s "$dir/notifications/domain-notifications.json" ||
       -s "$dir/notifications/notifications-audit.jsonl" ]]
}

panel_check_store_files() {   # DIR: only known files, no links
    local dir="$1" entry name
    [[ -d "$dir" && ! -L "$dir" ]] || { panel_fail "store is not a directory: $dir"; return 1; }
    for entry in "$dir"/* "$dir"/.[!.]*; do
        [[ -e "$entry" || -L "$entry" ]] || continue
        name="${entry##*/}"
        if [[ "$name" == "notifications" && -d "$entry" && ! -L "$entry" ]]; then
            continue
        fi
        [[ -f "$entry" && ! -L "$entry" && " $PANEL_SETUP_FILES " == *" $name "* ]] && continue
        panel_fail "unexpected file in the store $dir: $name (move it away and run again)"
        return 1
    done
    [[ -d "$dir/notifications" ]] || return 0
    for entry in "$dir/notifications"/* "$dir/notifications"/.[!.]*; do
        [[ -e "$entry" || -L "$entry" ]] || continue
        name="${entry##*/}"
        [[ -f "$entry" && ! -L "$entry" ]] || { panel_fail "not a regular file: $entry"; return 1; }
        [[ " $PANEL_NOTIFY_FILES " == *" $name "* || "$name" == .domain-notifications.json.save-* ]] && continue
        panel_fail "unexpected file in the store $dir/notifications: $name (move it away and run again)"
        return 1
    done
}

# Decide what to migrate. Two different source stores, or a source and an
# already populated destination, are refused: nothing is chosen silently.
panel_detect_sources() {
    local dest old_state old_config legacy candidate
    local -a sources=()
    dest="$(panel_path "$PANEL_SETUP_DIR")"
    PANEL_STORE_SOURCE=""
    PANEL_CONFIG_SOURCE=""

    old_state="$(panel_existing_value domain_state_dir)" || { panel_fail "panel.json cannot be read"; return 1; }
    old_config="$(panel_existing_value domain_config)" || { panel_fail "panel.json cannot be read"; return 1; }
    legacy="$MASTER_STATE_DIR/domain-setup"

    for candidate in "$old_state" "$legacy"; do
        [[ -n "$candidate" && "$candidate" != "$PANEL_SETUP_DIR" ]] || continue
        [[ -e "$candidate" || -L "$candidate" ]] || continue
        [[ -d "$candidate" && ! -L "$candidate" ]] || { panel_fail "store source is not a directory: $candidate"; return 1; }
        candidate="$(cd "$candidate" && pwd -P)"
        [[ " ${sources[*]} " == *" $candidate "* ]] || sources+=("$candidate")
    done
    if (( ${#sources[@]} > 1 )); then
        panel_fail "two preference stores exist (${sources[*]}); keep one, move the other away, and run again"
        return 1
    fi

    if (( ${#sources[@]} == 1 )); then
        panel_check_store_files "${sources[0]}" || return 1
        if [[ -d "$dest" ]] && panel_store_populated "$dest"; then
            panel_fail "both ${sources[0]} and $PANEL_SETUP_DIR hold preferences; resolve this by hand"
            return 1
        fi
        PANEL_STORE_SOURCE="${sources[0]}"
    fi

    if [[ -n "$old_config" && "$old_config" != "$PANEL_DOMAINS_FILE" ]]; then
        if [[ -L "$old_config" ]] || { [[ -e "$old_config" ]] && [[ ! -f "$old_config" ]]; }; then
            panel_fail "domain configuration source is not a regular file: $old_config"
            return 1
        fi
        if [[ -f "$old_config" ]]; then
            if [[ -f "$(panel_path "$PANEL_DOMAINS_FILE")" ]] &&
               ! cmp -s -- "$old_config" "$(panel_path "$PANEL_DOMAINS_FILE")"; then
                panel_fail "both $old_config and $PANEL_DOMAINS_FILE exist with different contents; resolve this by hand"
                return 1
            fi
            PANEL_CONFIG_SOURCE="$old_config"
        fi
    fi

    # Saves recorded in a journal were made against one configuration file.
    # Without it the journal's intents could not be resolved.
    if [[ -n "$PANEL_STORE_SOURCE" && -s "$PANEL_STORE_SOURCE/domain-setup-audit.jsonl" &&
          -z "$PANEL_CONFIG_SOURCE" && ! -f "$(panel_path "$PANEL_DOMAINS_FILE")" ]]; then
        panel_fail "$PANEL_STORE_SOURCE has saves but the domains.json they wrote is unknown (no domain_config in panel.json)"
        return 1
    fi
}

panel_check_tls_inputs() {
    local cert="$PANEL_TLS_CERT_SOURCE" key="$PANEL_TLS_KEY_SOURCE" file
    if [[ -z "$cert" ]]; then
        cert="$(panel_existing_value tls_cert)" || return 1
        key="$(panel_existing_value tls_key)" || return 1
        cert="${cert:-$PANEL_TLS_CERT}"
        key="${key:-$PANEL_TLS_KEY}"
        # Installed paths are under the panel root in tests.
        [[ "$cert" == "$PANEL_TLS_CERT" ]] && cert="$(panel_path "$cert")"
        [[ "$key" == "$PANEL_TLS_KEY" ]] && key="$(panel_path "$key")"
        if [[ ! -f "$cert" || ! -f "$key" ]]; then
            panel_fail "no panel TLS certificate yet: give --panel-tls-cert and --panel-tls-key"
            return 1
        fi
    fi
    for file in "$cert" "$key"; do
        [[ -f "$file" && ! -L "$file" && -r "$file" ]] ||
            { panel_fail "TLS file missing, unreadable or a link: $file"; return 1; }
    done
    openssl x509 -noout -in "$cert" 2>/dev/null || { panel_fail "not a PEM certificate: $cert"; return 1; }
    openssl pkey -noout -in "$key" 2>/dev/null || { panel_fail "not a PEM private key: $key"; return 1; }
    # The key must belong to the certificate (compared by public key).
    if [[ "$(openssl x509 -noout -pubkey -in "$cert" 2>/dev/null | sha256sum)" != \
          "$(openssl pkey -pubout -in "$key" 2>/dev/null | sha256sum)" ]]; then
        panel_fail "the TLS key does not match the certificate"
        return 1
    fi
}

# Credentials and TLS files an existing panel.json names outside the packaged
# paths are used where they are: never moved, never re-owned or widened.
# They must be regular files the panel unit can see; whether its identity
# can read them is checked by panel_read_check before the installation ends.
panel_check_read_inputs() {
    local key value default hidden
    for key in credentials tls_cert tls_key; do
        value="$(panel_existing_value "$key")" || { panel_fail "panel.json cannot be read"; return 1; }
        case "$key" in
            credentials) default="$PANEL_CREDENTIALS" ;;
            tls_cert) default="$PANEL_TLS_CERT" ;;
            tls_key) default="$PANEL_TLS_KEY" ;;
        esac
        [[ -n "$value" && "$value" != "$default" ]] || continue
        # New TLS options replace the configured pair with the packaged copies.
        [[ "$key" != tls_* || -z "$PANEL_TLS_CERT_SOURCE" ]] || continue
        if [[ "$value" != /* || "$value" == *"/../"* || "$value" == *"/./"* || "$value" == */.. ]]; then
            panel_fail "panel.json $key must be an absolute, normalized path: $value"
            return 1
        fi
        for hidden in $PANEL_HIDDEN_PATHS; do
            if [[ "$value" == "$hidden" || "$value" == "$hidden"/* ]]; then
                panel_fail "panel.json $key is under $hidden, which infraguard-panel.service cannot see; move it below $PANEL_CONFIG_DIR (root:$PANEL_GROUP 0640) and edit panel.json"
                return 1
            fi
        done
        if [[ -L "$value" ]] || { [[ -e "$value" ]] && [[ ! -f "$value" ]]; }; then
            panel_fail "panel.json $key is not a regular file: $value"
            return 1
        fi
        if [[ ! -e "$value" && "$key" != credentials ]]; then
            panel_fail "panel.json $key does not exist: $value"
            return 1
        fi
        log_info "Panel: $key kept at $value (not changed by the installer)"
    done
}

# The files the panel opens at start, as panel.json names them (production
# paths under the panel root in tests). Credentials only once they exist.
panel_read_inputs() {
    local key value
    printf '%s\n' "$(panel_path "$PANEL_JSON")"
    for key in tls_cert tls_key credentials; do
        value="$(panel_existing_value "$key")" || return 1
        case "$value" in
            "$PANEL_TLS_CERT"|"$PANEL_TLS_KEY"|"$PANEL_CREDENTIALS") value="$(panel_path "$value")" ;;
        esac
        [[ -n "$value" ]] || continue
        [[ "$key" == credentials && ! -e "$value" ]] && continue
        printf '%s\n' "$value"
    done
}

panel_as_panel() {   # COMMAND...: under the panel's identity (tests replace this)
    setpriv --reuid="$PANEL_USER" --regid="$PANEL_GROUP" --groups="$PANEL_OPERATOR_GROUP" \
        --bounding-set=-all --no-new-privs "$@"
}

# Every file the panel reads at start is opened (read-only, not read) under
# its identity, so an unreadable key or credentials file fails the
# installation instead of the first start.
panel_read_check() {
    local -a files=()
    mapfile -t files < <(panel_read_inputs) || { panel_fail "panel.json cannot be read"; return 1; }
    panel_as_panel python3 -I -c '
import os, sys
bad = []
for path in sys.argv[1:]:
    try:
        os.close(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY))
    except OSError as error:
        bad.append(f"{path} ({os.strerror(error.errno)})")
if bad:
    print("not readable by the panel: " + ", ".join(bad), file=sys.stderr)
    raise SystemExit(1)' "${files[@]}" ||
        { panel_fail "infraguard-panel cannot read every file it opens at start (see above)"; return 1; }
}

panel_check_account() {
    getent passwd "$PANEL_USER" >/dev/null 2>&1 || return 0
    local primary groups
    primary="$(id -gn "$PANEL_USER")" || { panel_fail "cannot read $PANEL_USER's group"; return 1; }
    groups=" $(id -Gn "$PANEL_USER") " || { panel_fail "cannot read $PANEL_USER's groups"; return 1; }
    [[ "$primary" == "$PANEL_GROUP" ]] ||
        { panel_fail "$PANEL_USER exists with primary group $primary (expected $PANEL_GROUP)"; return 1; }
    if [[ "$groups" == *" $PANEL_MASTER_GROUP "* ]]; then
        panel_fail "$PANEL_USER is in $PANEL_MASTER_GROUP, which can read the bot token; remove it first"
        return 1
    fi
}

panel_preflight() {
    local tool path kind line
    for tool in python3 openssl systemctl flock setpriv sha256sum cmp stat; do
        command -v "$tool" >/dev/null 2>&1 || { panel_fail "required command not found: $tool"; return 1; }
    done
    python3 -I -c 'import sys; raise SystemExit(sys.version_info < (3, 8))' ||
        { panel_fail "the panel needs Python 3.8 or later"; return 1; }

    if systemctl is-active --quiet infraguard-panel.service; then
        panel_fail "infraguard-panel.service is running; stop it before installing the panel"
        return 1
    fi
    if pgrep -f 'master/panel/app\.py serve' >/dev/null 2>&1; then
        panel_fail "a panel process is running; stop it before installing the panel"
        return 1
    fi

    while IFS='|' read -r path kind _; do
        path="$(panel_path "$path")"
        [[ -e "$path" || -L "$path" ]] || continue
        if [[ -L "$path" ]] || { [[ "$kind" == dir ]] && [[ ! -d "$path" ]]; } ||
           { [[ "$kind" == file ]] && [[ ! -f "$path" ]]; }; then
            panel_fail "unexpected type or link at $path"
            return 1
        fi
    done <<< "$PANEL_LAYOUT"

    if [[ -f "$(panel_path "$PANEL_JSON")" ]]; then
        PANEL_EXISTING_JSON="true"
        local current
        for line in "origin:$PANEL_ORIGIN" "listen:$PANEL_LISTEN"; do
            [[ -n "${line#*:}" ]] || continue
            current="$(panel_existing_value "${line%%:*}")" || { panel_fail "panel.json cannot be read"; return 1; }
            if [[ "$current" != "${line#*:}" && ! ( "${line%%:*}" == listen && -z "$current" &&
                  "${line#*:}" == "$PANEL_DEFAULT_LISTEN" ) ]]; then
                panel_fail "panel.json keeps ${line%%:*} $current; edit panel.json to change it"
                return 1
            fi
        done
    else
        PANEL_EXISTING_JSON="false"
        [[ -n "$PANEL_ORIGIN" ]] || { panel_fail "the first panel installation needs --panel-origin"; return 1; }
    fi

    panel_check_tls_inputs || return 1
    panel_check_read_inputs || return 1
    panel_check_account || return 1
    panel_detect_sources || return 1

    echo "Panel prerequisites: OK"
    [[ -n "$PANEL_STORE_SOURCE" ]] && echo "  Preferences to migrate: $PANEL_STORE_SOURCE"
    [[ -n "$PANEL_CONFIG_SOURCE" ]] && echo "  Domain configuration to migrate: $PANEL_CONFIG_SOURCE"
    return 0
}

# ------------------------------------------------------------------ backups

# One line per path, recorded before the first change to it:
#   absent PATH | dir PATH OWNER:GROUP MODE | file PATH OWNER:GROUP MODE COPY
panel_record() {
    local path="$1" copy
    grep -Fq -- "	$path	" "$PANEL_BACKUP_DIR/manifest" 2>/dev/null && return 0
    if [[ -L "$path" ]]; then
        panel_fail "refusing to change a link: $path"
        return 1
    elif [[ -d "$path" ]]; then
        printf 'dir\t%s\t%s\t%s\n' "$path" "$(panel_owner_of "$path")" \
            "$(stat -c '%a' -- "$path")" >> "$PANEL_BACKUP_DIR/manifest" || return 1
    elif [[ -f "$path" ]]; then
        copy="$PANEL_BACKUP_DIR/files/$(wc -l < "$PANEL_BACKUP_DIR/manifest")"
        cp -p -- "$path" "$copy" || return 1
        printf 'file\t%s\t%s\t%s\t%s\n' "$path" "$(panel_owner_of "$path")" \
            "$(stat -c '%a' -- "$path")" "$copy" >> "$PANEL_BACKUP_DIR/manifest" || return 1
    elif [[ -e "$path" ]]; then
        panel_fail "unsupported file type: $path"
        return 1
    else
        printf 'absent\t%s\t\n' "$path" >> "$PANEL_BACKUP_DIR/manifest" || return 1
    fi
}

panel_begin_backup() {
    # A new directory every time: an earlier failed run's backup is kept.
    mkdir -p -m 0700 -- "$MASTER_RECOVERY_ROOT" &&
        PANEL_BACKUP_DIR="$(mktemp -d "$MASTER_RECOVERY_ROOT/panel.XXXXXXXX")" &&
        mkdir -m 0700 -- "$PANEL_BACKUP_DIR/files" &&
        : > "$PANEL_BACKUP_DIR/manifest" || { panel_fail "cannot create a panel backup in $MASTER_RECOVERY_ROOT"; return 1; }

    local path entry
    while IFS='|' read -r path _; do
        panel_record "$(panel_path "$path")" || return 1
    done <<< "$PANEL_LAYOUT"
    for path in "$PANEL_UNIT_PATH" "${PANEL_ALERTS_DROPIN_PATH%/*}" "$PANEL_ALERTS_DROPIN_PATH"; do
        panel_record "$path" || return 1
    done
    # Every existing file below the destination store (a rerun changes
    # only owners and modes there, but rollback restores them exactly).
    if [[ -d "$(panel_path "$PANEL_SETUP_DIR")" ]]; then
        while IFS= read -r -d '' entry; do
            panel_record "$entry" || return 1
        done < <(find "$(panel_path "$PANEL_SETUP_DIR")" -mindepth 1 -print0)
    fi
    log_info "Panel backup prepared: $PANEL_BACKUP_DIR"
}

# ----------------------------------------------------------------- the steps

panel_take_lock() {
    mkdir -p -- "$(dirname -- "$PANEL_SETUP_LOCK")" || return 1
    exec {PANEL_LOCK_FD}>>"$PANEL_SETUP_LOCK" || { PANEL_LOCK_FD=""; return 1; }
    if ! flock -n "$PANEL_LOCK_FD"; then
        exec {PANEL_LOCK_FD}>&-
        PANEL_LOCK_FD=""
        panel_fail "another panel installation holds $PANEL_SETUP_LOCK"
        return 1
    fi
}

panel_release_lock() {
    if [[ -n "$PANEL_LOCK_FD" ]]; then
        exec {PANEL_LOCK_FD}>&-
        PANEL_LOCK_FD=""
    fi
}

# The alert engine reads the store being moved: no pass may run meanwhile.
# The timer is restored by the Master installer (enabled again on success,
# its recorded state on rollback).
panel_quiesce_alerts() {
    local waited=0
    if systemctl is-active --quiet infraguard-alerts.timer; then
        systemctl stop infraguard-alerts.timer || return 1
        PANEL_ALERTS_STOPPED="true"
    fi
    while systemctl is-active --quiet infraguard-alerts.service; do
        (( waited < PANEL_ALERTS_WAIT )) || { panel_fail "an alert pass is still running"; return 1; }
        sleep 1
        waited=$((waited + 1))
    done
}

panel_provision_identity() {
    local group
    for group in "$PANEL_GROUP" "$PANEL_NOTIFY_GROUP" "$PANEL_DOMAIN_GROUP"; do
        if ! getent group "$group" >/dev/null 2>&1; then
            groupadd --system "$group" || { panel_fail "cannot create group $group"; return 1; }
            log_info "Panel: created group $group"
        fi
    done
    if ! getent passwd "$PANEL_USER" >/dev/null 2>&1; then
        useradd --system --gid "$PANEL_GROUP" --no-create-home --home-dir /nonexistent \
            --shell /usr/sbin/nologin "$PANEL_USER" || { panel_fail "cannot create user $PANEL_USER"; return 1; }
        log_info "Panel: created user $PANEL_USER"
    fi
    panel_check_account
}

panel_apply() {   # PATH KIND OWNER GROUP MODE: create a missing directory, set owner and mode
    local path="$1" kind="$2" owner="$3" group="$4" mode="$5"
    if [[ ! -e "$path" ]]; then
        [[ "$kind" == dir ]] || return 0
        mkdir -m 0700 -- "$path" || return 1
    fi
    chown "$owner:$group" -- "$path" && chmod "$mode" -- "$path"
}

panel_apply_layout() {
    local path kind owner group mode match current
    while IFS='|' read -r path kind owner group mode match; do
        path="$(panel_path "$path")"
        if [[ "$kind" == file && "$match" != exact && -f "$path" ]]; then
            # Keep a stricter mode the file already has; a file the panel
            # reads keeps it only while owner and group can still read.
            current="$(stat -c '%a' -- "$path")" || return 1
            if (( (8#$current & ~8#$mode) == 0 )); then
                if [[ "$match" == mask ]] || (( (8#$current & 8#440) == 8#440 )); then
                    mode="$current"
                fi
            fi
        fi
        panel_apply "$path" "$kind" "$owner" "$group" "$mode" ||
            { panel_fail "cannot set up $path"; return 1; }
    done <<< "$PANEL_LAYOUT"
}

panel_install_file() {   # SOURCE DEST OWNER:GROUP MODE, through a temporary file beside DEST
    local source="$1" dest="$2" owner="$3" mode="$4" temp
    temp="$(mktemp "${dest%/*}/.panel-install.XXXXXX")" || return 1
    if ! { cat -- "$source" > "$temp" && chown "$owner" -- "$temp" && chmod "$mode" -- "$temp" &&
           cmp -s -- "$source" "$temp" && mv -f -- "$temp" "$dest"; }; then
        rm -f -- "$temp"
        return 1
    fi
}

panel_install_tls() {
    [[ -n "$PANEL_TLS_CERT_SOURCE" ]] || return 0
    panel_install_file "$PANEL_TLS_CERT_SOURCE" "$(panel_path "$PANEL_TLS_CERT")" "root:$PANEL_GROUP" 0644 &&
        panel_install_file "$PANEL_TLS_KEY_SOURCE" "$(panel_path "$PANEL_TLS_KEY")" "root:$PANEL_GROUP" 0640 ||
        { panel_fail "cannot install the TLS files"; return 1; }
    log_info "Panel: TLS certificate and key installed."
}

panel_write_config() {
    local file temp old="-" cert="-" key="-"
    file="$(panel_path "$PANEL_JSON")"
    [[ -f "$file" ]] && old="$file"
    if [[ "$old" == "-" || -n "$PANEL_TLS_CERT_SOURCE" ]]; then
        cert="$PANEL_TLS_CERT"
        key="$PANEL_TLS_KEY"
    fi
    temp="$(mktemp "${file%/*}/.panel-json.XXXXXX")" || return 1
    if ! panel_py write "$old" "$temp" "$PANEL_ORIGIN" "${PANEL_LISTEN:-$PANEL_DEFAULT_LISTEN}" \
            "$cert" "$key" "$PANEL_CREDENTIALS" "$PANEL_DOMAINS_FILE" "$PANEL_SETUP_DIR" ||
       ! panel_py validate "$temp" ||
       ! chown "root:$PANEL_GROUP" -- "$temp" || ! chmod 0640 -- "$temp"; then
        rm -f -- "$temp"
        panel_fail "panel.json could not be written or is invalid"
        return 1
    fi
    if [[ "$old" != "-" ]] && cmp -s -- "$temp" "$file"; then
        rm -f -- "$temp"
        return 0
    fi
    mv -f -- "$temp" "$file" || { rm -f -- "$temp"; return 1; }
    log_info "Panel: panel.json written (domain paths fixed to the packaged layout)."
}

# Copies the source store into a staging directory next to the destination
# with both store locks held, verifies every byte, sets owners and modes, and
# renames it into place. The source is left untouched; panel_finish deletes it
# only after the whole installation succeeded.
panel_migrate_store() {
    local source="$PANEL_STORE_SOURCE" dest root name file setup_fd="" notify_fd="" result=0
    dest="$(panel_path "$PANEL_SETUP_DIR")"
    root="$(panel_path "$PANEL_STATE_ROOT")"

    # Leftovers of an interrupted migration: the provisioning lock is held,
    # so no live installer owns them.
    for file in "$root"/.domain-setup.migrating.*; do
        [[ -d "$file" && ! -L "$file" ]] || continue
        log_info "Panel: removing an interrupted migration: $file"
        rm -rf -- "$file" || return 1
    done

    if [[ -z "$source" ]]; then
        panel_copy_config || return 1
        panel_apply "$dest" dir "$PANEL_USER" "$PANEL_NOTIFY_GROUP" 0710 &&
            panel_apply "$dest/notifications" dir "$PANEL_USER" "$PANEL_NOTIFY_GROUP" 2750 || return 1
        return 0
    fi

    # Writers of the source store take these locks for every save.
    exec {setup_fd}>>"$source/domain-setup.lock" || return 1
    if ! flock -w "$PANEL_LOCK_WAIT" "$setup_fd"; then
        exec {setup_fd}>&-
        panel_fail "the source store is locked by a running save: $source"
        return 1
    fi
    if [[ -d "$source/notifications" ]]; then
        if ! { exec {notify_fd}>>"$source/notifications/notifications.lock" &&
               flock -w "$PANEL_LOCK_WAIT" "$notify_fd"; }; then
            exec {setup_fd}>&-
            [[ -n "$notify_fd" ]] && exec {notify_fd}>&-
            panel_fail "the source notifications store is locked: $source/notifications"
            return 1
        fi
    fi

    PANEL_STAGING="$root/.domain-setup.migrating.$$"
    if panel_check_store_files "$source" &&
       panel_snapshot_source "$source" &&
       panel_copy_store "$source" "$PANEL_STAGING" &&
       panel_py store "$PANEL_STAGING" &&
       panel_verify_copy "$source" "$PANEL_STAGING" &&
       panel_copy_config &&
       panel_stage_modes "$PANEL_STAGING" &&
       panel_verify_copy "$source" "$PANEL_STAGING" &&
       panel_place_store "$PANEL_STAGING" "$dest"; then
        PANEL_STORE_INSTALLED="true"
        sync || result=1
    else
        result=1
    fi

    exec {setup_fd}>&-
    [[ -n "$notify_fd" ]] && exec {notify_fd}>&-

    if (( result != 0 )); then
        panel_fail "the preference store could not be migrated from $source (the source is unchanged)"
        return 1
    fi
    PANEL_STAGING=""
    log_info "Panel: preferences migrated from $source to $PANEL_SETUP_DIR."
}

# Type, mode and path of every entry, then the SHA-256 of every regular file:
# any write, new, removed or re-moded file changes it.
panel_tree_manifest() {   # DIR
    (cd -- "$1" && find . -mindepth 1 -printf '%y %m %p\n' | LC_ALL=C sort &&
        find . -type f -print0 | LC_ALL=C sort -z | xargs -0r sha256sum)
}

# The whole source store (leftover temporary files included) and the old
# domain configuration, copied into the restricted backup while the store
# locks are held, and verified against the manifest taken under the same
# locks. This backup is kept after a successful installation.
panel_snapshot_source() {   # SOURCE
    local source="$1" snapshot="$PANEL_BACKUP_DIR/source"
    if ! { mkdir -m 0700 -- "$snapshot" &&
           cp -a -- "$source/." "$snapshot/" &&
           panel_tree_manifest "$source" > "$PANEL_BACKUP_DIR/source.manifest" &&
           [[ "$(panel_tree_manifest "$snapshot")" == "$(cat -- "$PANEL_BACKUP_DIR/source.manifest")" ]]; }; then
        panel_fail "the source store could not be copied into the backup and verified"
        return 1
    fi
    if [[ -n "$PANEL_CONFIG_SOURCE" ]]; then
        mkdir -m 0700 -- "$PANEL_BACKUP_DIR/config" &&
            cp -p -- "$PANEL_CONFIG_SOURCE" "$PANEL_BACKUP_DIR/config/domains.json" &&
            cmp -s -- "$PANEL_CONFIG_SOURCE" "$PANEL_BACKUP_DIR/config/domains.json" ||
            { panel_fail "the old domain configuration could not be backed up"; return 1; }
    fi
    printf 'source=%s\nsource_owner=%s\nsource_mode=%s\nconfig=%s\n' "$source" \
        "$(panel_owner_of "$source")" "$(stat -c '%a' -- "$source")" "$PANEL_CONFIG_SOURCE" \
        > "$PANEL_BACKUP_DIR/migration" || return 1
}

panel_copy_store() {   # SOURCE STAGING: the known files only (never temporary leftovers)
    local source="$1" staging="$2" name
    mkdir -m 0700 -- "$staging" "$staging/notifications" || return 1
    for name in $PANEL_SETUP_FILES; do
        [[ -f "$source/$name" ]] || continue
        cp -p -- "$source/$name" "$staging/$name" || return 1
    done
    [[ -d "$source/notifications" ]] || return 0
    for name in $PANEL_NOTIFY_FILES; do
        [[ -f "$source/notifications/$name" ]] || continue
        cp -p -- "$source/notifications/$name" "$staging/notifications/$name" || return 1
    done
}

# The old domain_config, when the packaged file does not exist yet. Done
# under the store locks when a store is migrated: saves write both.
panel_copy_config() {
    local dest
    dest="$(panel_path "$PANEL_DOMAINS_FILE")"
    [[ -n "$PANEL_CONFIG_SOURCE" && ! -f "$dest" ]] || return 0
    panel_install_file "$PANEL_CONFIG_SOURCE" "$dest" "$PANEL_USER:$PANEL_DOMAIN_GROUP" 0640 ||
        { panel_fail "cannot copy $PANEL_CONFIG_SOURCE"; return 1; }
    log_info "Panel: domain configuration copied from $PANEL_CONFIG_SOURCE (the original is kept)."
}

panel_place_store() {   # STAGING DEST: rename; an existing DEST must hold nothing
    local staging="$1" dest="$2"
    if [[ -d "$dest" ]]; then
        [[ ! -d "$dest/notifications" ]] || rmdir -- "$dest/notifications" || return 1
        rmdir -- "$dest" || return 1
    fi
    mv -T -- "$staging" "$dest"
}

panel_verify_copy() {   # SOURCE COPY: every migrated file has the same bytes
    local source="$1" copy="$2" relative
    while IFS= read -r -d '' relative; do
        relative="${relative#"$copy"/}"
        cmp -s -- "$source/$relative" "$copy/$relative" ||
            { panel_fail "copy differs from the source: $relative"; return 1; }
    done < <(find "$copy" -type f -print0)
}

panel_stage_modes() {   # STAGING: the layout's owners and modes, before the rename
    local staging="$1" path kind owner group mode match current relative
    while IFS='|' read -r path kind owner group mode match; do
        [[ "$path" == "$PANEL_SETUP_DIR"* ]] || continue
        relative="${path#"$PANEL_SETUP_DIR"}"
        path="$staging$relative"
        if [[ "$kind" == file && "$match" == mask && -f "$path" ]]; then
            current="$(stat -c '%a' -- "$path")" || return 1
            (( (8#$current & ~8#$mode) == 0 )) && mode="$current"
        fi
        panel_apply "$path" "$kind" "$owner" "$group" "$mode" || return 1
    done <<< "$PANEL_LAYOUT"
}

panel_install_units() {
    local unit_source="$MASTER_INSTALL_DIR/systemd/infraguard-panel.service"
    local dropin_source="$MASTER_INSTALL_DIR/systemd/infraguard-alerts.service.d/notifications.conf"
    [[ -f "$unit_source" && -f "$dropin_source" ]] || { panel_fail "panel units missing from the package"; return 1; }
    mkdir -p -- "${PANEL_ALERTS_DROPIN_PATH%/*}" && chmod 0755 -- "${PANEL_ALERTS_DROPIN_PATH%/*}" &&
        panel_install_file "$unit_source" "$PANEL_UNIT_PATH" root:root 0644 &&
        panel_install_file "$dropin_source" "$PANEL_ALERTS_DROPIN_PATH" root:root 0644 ||
        { panel_fail "cannot install the panel units"; return 1; }
    # Loaded, so the next alert pass reads the panel's store. The panel unit
    # itself is neither enabled nor started.
    systemctl daemon-reload || { panel_fail "systemctl daemon-reload failed"; return 1; }
    log_info "Panel: units installed (infraguard-panel.service not enabled, not started)."
}

panel_apply_labels() {
    selinux_is_enabled || return 0
    local path label
    restorecon -R -F -- "$(panel_path "$PANEL_CONFIG_DIR")" "$(panel_path "$PANEL_STATE_ROOT")" \
        "$(panel_path "$PANEL_DOMAINS_DIR")" "$PANEL_UNIT_PATH" "${PANEL_ALERTS_DROPIN_PATH%/*}" ||
        { panel_fail "restorecon failed on the panel paths"; return 1; }
    for path in "$(panel_path "$PANEL_JSON")" "$PANEL_UNIT_PATH"; do
        label="$(stat -c '%C' -- "$path")" || return 1
        [[ "$label" != *tmp_t* && "$label" != *user_home_t* ]] ||
            { panel_fail "unexpected SELinux label on $path: $label"; return 1; }
    done
}

# Under the panel's own identity, the packaged startup check must pass:
# token unreadable (EACCES), layout and ACLs as documented.
panel_isolation_check() {
    setpriv --reuid="$PANEL_USER" --regid="$PANEL_GROUP" --groups="$PANEL_OPERATOR_GROUP" \
        --bounding-set=-all --no-new-privs \
        python3 -I "$MASTER_INSTALL_DIR/master/panel/isolation.py"
}

panel_verify() {
    local path kind owner group mode match current problems=""
    while IFS='|' read -r path kind owner group mode match; do
        path="$(panel_path "$path")"
        if [[ ! -e "$path" ]]; then
            case "$path" in
                *.lock|*.jsonl|*/domain-notifications.json|*/domains.json|*/tls.crt|*/tls.key|*/credentials.json) continue ;;
            esac
            problems+=" missing:$path"
            continue
        fi
        { [[ "$kind" == dir && -d "$path" ]] || [[ "$kind" == file && -f "$path" ]]; } &&
            [[ ! -L "$path" ]] || { problems+=" type:$path"; continue; }
        [[ "$(panel_owner_of "$path")" == "$owner:$group" ]] || problems+=" owner:$path"
        current="$(stat -c '%a' -- "$path")"
        if [[ "$match" == exact ]]; then
            (( 8#$current == 8#$mode )) || problems+=" mode:$path($current)"
        else
            (( (8#$current & ~8#$mode) == 0 )) || problems+=" mode:$path($current)"
            [[ "$match" != read ]] || (( (8#$current & 8#440) == 8#440 )) || problems+=" mode:$path($current)"
        fi
    done <<< "$PANEL_LAYOUT"
    [[ -z "$problems" ]] || { panel_fail "layout check failed:$problems"; return 1; }

    panel_py validate "$(panel_path "$PANEL_JSON")" || { panel_fail "panel.json does not match the layout"; return 1; }
    grep -Fxq "Environment=INFRAGUARD_DOMAIN_NOTIFICATIONS_DIR=$PANEL_NOTIFY_DIR" "$PANEL_ALERTS_DROPIN_PATH" &&
        grep -Fxq "ReadWritePaths=$PANEL_SETUP_DIR" "$PANEL_UNIT_PATH" &&
        grep -Fxq "ReadWritePaths=$PANEL_DOMAINS_DIR" "$PANEL_UNIT_PATH" ||
        { panel_fail "the installed units do not name the panel layout"; return 1; }

    panel_isolation_check || { panel_fail "the panel isolation check failed (see above)"; return 1; }
    panel_read_check
}

# The credentials are created by the administrator (passwords are never
# options). hash-password writes a private 0600 file; the panel reads it as
# infraguard-panel, so the steps end with its owner, mode and a read check.
panel_credentials_steps() {
    local creds
    creds="$(panel_existing_value credentials)" || creds=""
    creds="${creds:-$PANEL_CREDENTIALS}"
    echo "  Next: create the sign-in credentials (the password is asked for, never given as an option):"
    echo "    sudo python3 $MASTER_INSTALL_DIR/master/panel/app.py hash-password --credentials $creds"
    echo "    sudo chown root:$PANEL_GROUP $creds && sudo chmod 0640 $creds"
    echo "    sudo setpriv --reuid=$PANEL_USER --regid=$PANEL_GROUP --clear-groups --no-new-privs test -r $creds && echo 'credentials readable by the panel'"
}

panel_setup() {
    PANEL_SETUP_STARTED="true"
    panel_take_lock || return 1
    panel_detect_sources || return 1
    panel_begin_backup || return 1
    panel_quiesce_alerts || return 1
    panel_provision_identity || return 1
    panel_apply_layout || return 1
    panel_install_tls || return 1
    panel_write_config || return 1
    panel_migrate_store || return 1
    panel_apply_layout || return 1
    panel_install_units || return 1
    panel_apply_labels || return 1
    panel_verify || return 1

    echo "Panel installed (infraguard-panel.service is not enabled or started)."
    local creds
    creds="$(panel_existing_value credentials)" || creds=""
    [[ -z "$creds" || "$creds" == "$PANEL_CREDENTIALS" ]] && creds="$(panel_path "$PANEL_CREDENTIALS")"
    [[ -f "$creds" ]] || panel_credentials_steps
    echo "  Local domain probe: sudo install-probe.sh install --domains-dir $PANEL_DOMAINS_DIR"
    echo "  Start it when ready: sudo systemctl enable --now infraguard-panel.service"
}

# ---------------------------------------------------------------- rollback

panel_rollback() {
    local result=0 kind path owner mode copy dest
    [[ "$PANEL_SETUP_STARTED" == "true" ]] || return 0
    log_info "Panel: rolling back."
    dest="$(panel_path "$PANEL_SETUP_DIR")"

    if [[ -n "$PANEL_STAGING" && -d "$PANEL_STAGING" && ! -L "$PANEL_STAGING" ]]; then
        rm -rf -- "$PANEL_STAGING" || result=1
    fi

    if [[ -n "$PANEL_BACKUP_DIR" && -f "$PANEL_BACKUP_DIR/manifest" ]]; then
        # A migrated store is removed before its directory's entry is restored.
        if [[ "$PANEL_STORE_INSTALLED" == "true" && -d "$dest" && ! -L "$dest" ]]; then
            find "$dest" -mindepth 1 -delete || result=1
        fi
        # Reverse order: files before the directories that hold them.
        while IFS=$'\t' read -r kind path owner mode copy; do
            case "$kind" in
                absent)
                    if [[ -L "$path" || -f "$path" ]]; then
                        rm -f -- "$path" || result=1
                    elif [[ -d "$path" ]]; then
                        rm -rf -- "$path" || result=1
                    fi
                    ;;
                dir)
                    [[ -d "$path" ]] || mkdir -p -- "$path" || result=1
                    chown "$owner" -- "$path" && chmod "$mode" -- "$path" || result=1
                    ;;
                file)
                    mkdir -p -- "${path%/*}" && cp -p -- "$copy" "$path" &&
                        chown "$owner" -- "$path" && chmod "$mode" -- "$path" || result=1
                    ;;
            esac
        done < <(tac -- "$PANEL_BACKUP_DIR/manifest")
        systemctl daemon-reload || result=1
    fi

    panel_release_lock
    if (( result != 0 )); then
        log_error "Panel rollback incomplete; backup kept: $PANEL_BACKUP_DIR"
        return 1
    fi
    [[ -n "$PANEL_STORE_SOURCE" ]] && log_info "Panel: source store kept: $PANEL_STORE_SOURCE"
    log_info "Panel rolled back; backup kept: $PANEL_BACKUP_DIR (created accounts and groups are kept)."
}

# --------------------------------------------------------------------- finish

panel_warn() {
    log_error "Panel: $1"
    echo "WARNING: $1" >&2
}

# The migrated source is deleted only when, with its locks taken again, it
# still matches the manifest of the copy and the backup still verifies. A
# write after the copy, a held lock or anything unverifiable keeps the source
# (and the backup) and says so: nothing written after the copy is discarded.
panel_retire_source() {
    local source="$PANEL_STORE_SOURCE" manifest="$PANEL_BACKUP_DIR/source.manifest"
    local setup_fd="" notify_fd="" result=0
    if [[ ! -f "$manifest" ]] ||
       [[ "$(panel_tree_manifest "$PANEL_BACKUP_DIR/source")" != "$(cat -- "$manifest")" ]]; then
        panel_warn "the migration backup does not verify; the source store is kept: $source"
        return 1
    fi
    if [[ ! -d "$source" || -L "$source" || ! -f "$source/domain-setup.lock" || -L "$source/domain-setup.lock" ]]; then
        panel_warn "the source store changed type after the migration; it is kept: $source"
        return 1
    fi
    exec {setup_fd}>>"$source/domain-setup.lock" || return 1
    if ! flock -w "$PANEL_LOCK_WAIT" "$setup_fd"; then
        exec {setup_fd}>&-
        panel_warn "the source store is locked by a writer; it is kept: $source"
        return 1
    fi
    if [[ -d "$source/notifications" ]]; then
        if [[ ! -f "$source/notifications/notifications.lock" || -L "$source/notifications/notifications.lock" ]] ||
           ! { exec {notify_fd}>>"$source/notifications/notifications.lock" &&
               flock -w "$PANEL_LOCK_WAIT" "$notify_fd"; }; then
            exec {setup_fd}>&-
            [[ -n "$notify_fd" ]] && exec {notify_fd}>&-
            panel_warn "the source notifications store is locked or changed; it is kept: $source"
            return 1
        fi
    fi
    if [[ "$(panel_tree_manifest "$source")" != "$(cat -- "$manifest")" ]]; then
        panel_warn "the source store changed after it was migrated; it is kept for you to reconcile: $source (migrated copy: $PANEL_SETUP_DIR, backup: $PANEL_BACKUP_DIR)"
        result=1
    elif rm -rf -- "$source"; then
        printf 'source_deleted=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >> "$PANEL_BACKUP_DIR/migration"
        log_info "Panel: migrated source store verified unchanged and deleted: $source"
    else
        panel_warn "the migrated source store could not be deleted: $source"
        result=1
    fi
    exec {setup_fd}>&-
    [[ -n "$notify_fd" ]] && exec {notify_fd}>&-
    return "$result"
}

panel_finish() {   # INSTALL_RESULT
    [[ "$PANEL_SETUP_STARTED" == "true" ]] || return 0
    local backup_ok="false"
    [[ -n "$PANEL_BACKUP_DIR" && "$PANEL_BACKUP_DIR" == "$MASTER_RECOVERY_ROOT"/panel.* &&
       -d "$PANEL_BACKUP_DIR" && ! -L "$PANEL_BACKUP_DIR" ]] && backup_ok="true"
    if [[ "$1" == "SUCCESS" && "$PANEL_STORE_INSTALLED" == "true" && -n "$PANEL_STORE_SOURCE" ]]; then
        # A migration: the backup (source snapshot, journals, old configuration,
        # owners and modes) is kept, restricted, whatever happens to the source.
        [[ "$backup_ok" == "true" ]] && chmod 0700 -- "$PANEL_BACKUP_DIR"
        panel_retire_source || true
        echo "Panel: migration backup kept: $PANEL_BACKUP_DIR (source snapshot, journals, old configuration, owners and modes; remove it when no longer needed)"
        log_info "Panel: migration backup kept: $PANEL_BACKUP_DIR"
    elif [[ "$1" == "SUCCESS" && "$backup_ok" == "true" ]]; then
        rm -rf -- "$PANEL_BACKUP_DIR" || log_error "Panel: could not remove $PANEL_BACKUP_DIR"
    elif [[ -n "$PANEL_BACKUP_DIR" ]]; then
        log_info "Panel: preserving backup: $PANEL_BACKUP_DIR"
    fi
    panel_release_lock
}
