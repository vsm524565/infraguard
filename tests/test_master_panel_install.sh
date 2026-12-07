#!/usr/bin/env bash

# InfraGuard Master: opt-in panel installation (--with-panel, Master 0.4.10).
#
# Runs the real installer/panel_setup.sh and the installer's option parser
# against a temporary root (INFRAGUARD_PANEL_ROOT) and a package built by
# packaging/build-master.sh into a temporary directory. Accounts, groups,
# ownership, systemd, SELinux tools, process lookup and the privileged
# isolation check are stand-ins that record what they were asked to do.
# No real account, group, permission, unit or service is touched.
#
#     bash tests/test_master_panel_install.sh

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALLER="$ROOT/master-installer/install.sh"
SETUP="$ROOT/installer/panel_setup.sh"
WORK="$(mktemp -d)"
trap 'rm -rf -- "$WORK"' EXIT
RESULTS="$WORK/results"
: > "$RESULTS"

pass() { echo "PASS: $1"; echo pass >> "$RESULTS"; }
fail() { echo "FAIL: $1"; echo fail >> "$RESULTS"; }
check() {  # check NAME COMMAND...
    local name="$1"; shift
    if "$@"; then pass "$name"; else fail "$name"; fi
}

# ------------------------------------------------------------------ package

echo "=== PACKAGE ==="
mkdir -p "$WORK/build"
if INFRAGUARD_BUILD_OUTPUT_DIR="$WORK/build" bash "$ROOT/packaging/build-master.sh" > "$WORK/build.log" 2>&1; then
    tar -xzf "$WORK/build/infraguard-master-0.4.10.tar.gz" -C "$WORK/build"
    PACKAGE="$WORK/build/infraguard-master-0.4.10"
    pass "Package builds into a temporary directory (nothing published)"
else
    fail "Package build: $(tail -3 "$WORK/build.log")"
    PACKAGE="$WORK/build/missing"
fi
check "Build left packaging/ untouched" \
    test -z "$(cd "$ROOT" && git status --porcelain --untracked-files=all -- packaging/build packaging/*.tar.gz packaging/dist-master/*.tar.gz 2>/dev/null)"

missing=""
for file in installer/panel_setup.sh installer/install.sh master/panel_gateway.py \
            master/panel/app.py master/panel/auth.py master/panel/domain_writes.py \
            master/panel/domain_notifications_api.py master/panel/isolation.py \
            systemd/infraguard-panel.service systemd/infraguard-alerts.service.d/notifications.conf; do
    [[ -f "$PACKAGE/$file" ]] || missing+=" $file"
done
for file in "$ROOT"/master/panel/static/*; do
    [[ -f "$PACKAGE/master/panel/static/${file##*/}" ]] || missing+=" static/${file##*/}"
    cmp -s "$file" "$PACKAGE/master/panel/static/${file##*/}" || missing+=" differs:static/${file##*/}"
done
check "Package holds the panel code, every static asset, the templates and the setup script${missing:+ (missing:$missing)}" \
    test -z "$missing"

closure="$(cd "$PACKAGE" && python3 -I -c '
import os, sys
root = os.getcwd()
sys.path[:0] = [root + "/master/panel", root + "/master"]
before = set(sys.modules)
import app
print(" ".join(sorted(os.path.relpath(m.__file__, root) for n, m in sys.modules.items()
      if n not in before and getattr(m, "__file__", None) and m.__file__.startswith(root))))' 2>&1)"
check "The packaged panel imports from the package only ($closure)" \
    grep -q "master/panel/app.py" <<< "$closure"
check "VERSION is 0.4.10 in the package, builder, installer and bootstrap" bash -c "
    [[ \"\$(cat '$PACKAGE/VERSION')\" == 0.4.10 ]] &&
    grep -qx 'MASTER_VERSION=\"0.4.10\"' '$ROOT/packaging/build-master.sh' &&
    grep -qx 'MASTER_VERSION=\"\${MASTER_VERSION:-0.4.10}\"' '$INSTALLER' &&
    grep -qx 'MASTER_VERSION=\"0.4.10\"' '$ROOT/packaging/install-master.sh'"
check "Bootstrap forwards its options; published copy identical" bash -c "
    grep -q 'installer/install.sh\" \"\\\$@\"' '$ROOT/packaging/install-master.sh' &&
    cmp -s '$ROOT/packaging/install-master.sh' '$ROOT/packaging/dist-master/install-master.sh'"

# ------------------------------------------------------------ consistency

echo
echo "=== LAYOUT CONSISTENCY ==="
consistency="$(bash -c "source '$SETUP'; printf '%s\n' \"\$PANEL_LAYOUT\"" | python3 -I -c '
import sys
sys.path[:0] = [sys.argv[1] + "/master/panel", sys.argv[1] + "/master"]
import isolation
table = {}
for line in sys.stdin.read().splitlines():
    path, kind, owner, group, mode, match = line.split("|")
    table[path] = (kind, owner, group, int(mode, 8), match == "exact")
problems = []
for e in isolation.PRODUCTION.entries:
    got = table.pop(e.path, None)
    want = (e.kind, e.owner, e.group, e.mode, e.exact)
    if got != want:
        problems.append(f"{e.path}: installer {got} isolation {want}")
# Installer-only entries: configuration files isolation.py does not check.
extra = sorted(table)
expected_extra = ["/etc/infraguard-panel/credentials.json", "/etc/infraguard-panel/panel.json",
                  "/etc/infraguard-panel/tls.crt", "/etc/infraguard-panel/tls.key"]
if extra != expected_extra:
    problems.append(f"extra installer entries {extra}")
p = isolation.PRODUCTION
if (p.domain_config, p.domain_state) != ("/etc/infraguard-domains/domains.json",
                                         "/var/lib/infraguard-panel/domain-setup"):
    problems.append("isolation fixed paths")
print("; ".join(problems) or "ok")' "$ROOT")"
check "Installer layout equals isolation.py entries (owner, group, mode, exactness): $consistency" \
    test "$consistency" = ok
check "Units name the layout: drop-in store, unit writable paths, panel.json path" bash -c "
    grep -Fxq 'Environment=INFRAGUARD_DOMAIN_NOTIFICATIONS_DIR=/var/lib/infraguard-panel/domain-setup/notifications' '$ROOT/packaging/panel/infraguard-alerts.service.d/notifications.conf' &&
    grep -Fxq 'ReadWritePaths=/var/lib/infraguard-panel/domain-setup' '$ROOT/packaging/panel/infraguard-panel.service' &&
    grep -Fxq 'ReadWritePaths=/etc/infraguard-domains' '$ROOT/packaging/panel/infraguard-panel.service' &&
    grep -q 'serve --config /etc/infraguard-panel/panel.json' '$ROOT/packaging/panel/infraguard-panel.service'"
if command -v systemd-analyze >/dev/null 2>&1; then
    mkdir -p "$WORK/units/infraguard-alerts.service.d"
    cp "$ROOT/packaging/panel/infraguard-panel.service" "$WORK/units/"
    cp "$ROOT/packaging/panel/infraguard-alerts.service.d/notifications.conf" "$WORK/units/infraguard-alerts.service.d/"
    cp "$ROOT/packaging/systemd/infraguard-alerts.service" "$WORK/units/"
    if out="$(SYSTEMD_LOG_LEVEL=err systemd-analyze verify --man=no --recursive-errors=no \
            "$WORK/units/infraguard-panel.service" "$WORK/units/infraguard-alerts.service" 2>&1)" &&
       ! grep -qiE 'unknown|invalid|bad' <<< "$out"; then
        pass "systemd-analyze verify (offline): panel unit and alerts unit with the drop-in"
    else
        fail "systemd-analyze verify: $out"
    fi
else
    echo "SKIP: systemd-analyze not installed; offline unit verification not run"
fi

# ---------------------------------------------------------------- options

echo
echo "=== OPTIONS ==="
parser="$(sed -n '/^usage() {/,/^}/p; /^parse_installer_args() {/,/^}/p' "$INSTALLER")"
parse() {  # parse ARGS... -> "rc|enabled|origin|listen|cert|key" (stderr in $WORK/parse.err)
    bash -c "source '$SETUP'; $parser
             parse_installer_args \"\$@\"; rc=\$?
             echo \"\$rc|\$PANEL_ENABLED|\$PANEL_ORIGIN|\$PANEL_LISTEN|\$PANEL_TLS_CERT_SOURCE|\$PANEL_TLS_KEY_SOURCE\"" \
        parse "$@" 2> "$WORK/parse.err"
}
check "No options: panel disabled (default installation)" test "$(parse)" = "0|false||||"
check "--with-panel with all values" test \
    "$(parse --with-panel --panel-origin https://p.example.com:8443 --panel-tls-cert /c --panel-tls-key /k --panel-listen 0.0.0.0)" = \
    "0|true|https://p.example.com:8443|0.0.0.0|/c|/k"
refusals=(
    "unknown option:--bogus"
    "unknown option:--panel-origin=https://p.example.com"
    "needs a value:--with-panel --panel-origin"
    "needs a value:--with-panel --panel-origin --panel-listen 1.2.3.4"
    "more than once:--with-panel --with-panel"
    "more than once:--with-panel --panel-listen a --panel-listen b"
    "need --with-panel:--panel-origin https://p.example.com"
    "given together:--with-panel --panel-tls-cert /c"
    "never accepted on the command line:--with-panel --panel-password x"
    "never accepted on the command line:--bot-token x"
    "must look like https:--with-panel --panel-origin http://p.example.com"
    "must look like https:--with-panel --panel-origin https://p.example.com/path"
    "must be absolute:--with-panel --panel-tls-cert c --panel-tls-key /k"
    "address or host name:--with-panel --panel-listen a/b"
)
for case in "${refusals[@]}"; do
    message="${case%%:*}"
    read -r -a args <<< "${case#*:}"
    result="$(parse "${args[@]}")"
    if [[ "${result%%|*}" == 2 ]] && grep -q -- "$message" "$WORK/parse.err"; then
        pass "Refused: ${case#*:}"
    else
        fail "Refused: ${case#*:} -> $result $(cat "$WORK/parse.err")"
    fi
done
check "--help prints usage and exits 0" bash -c "source '$SETUP'; $parser
    out=\$(parse_installer_args --help); [[ \$? -eq 0 ]]" 2>/dev/null

main_body="$(sed -n '/^main() {/,/^}/p' "$INSTALLER")"
default_steps="$(grep -v 'PANEL_ENABLED' <<< "$main_body" | python3 -c '
import re, sys
body = sys.stdin.read()
# Drop the opt-in blocks: if [[ "$PANEL_ENABLED" ... ]]; then ... fi
print("|".join(re.findall(r"run_step \"([^\"]+)\"", body)))')"
expected_default="Resolving the Master state directory|Checking prerequisites|Checking panel prerequisites|Bootstrapping host time synchronization|Creating Master account|Creating directories|Downloading Master package|Validating Master package|Preparing Master installation transaction|Installing Master package|Installing runtime time synchronization|Creating default configuration|Creating onboarding configuration|Configuring receiver TLS|Creating alerting configuration|Installing Master systemd unit|Setting up the panel|Applying SELinux file labels|Enabling Master service|Enabling fleet liveness timer|Enabling alerting timer|Enabling operator API|Opening the firewall for Agents"
check "Step order: panel preflight after prerequisites, setup after the units, before labels and services" \
    test "$default_steps" = "$expected_default"
check "Both panel steps run only inside --with-panel blocks" bash -c '
    body="$1"
    python3 -c "
import re, sys
body = sys.argv[1]
blocks = re.findall(r\"if \[\[ \\\"\\\$PANEL_ENABLED\\\" == \\\"true\\\" \]\]; then\s*run_step \\\"([^\\\"]+)\\\"\", body)
sys.exit(blocks != [\"Checking panel prerequisites\", \"Setting up the panel\"])" "$body"' _ "$main_body"
check "Installer entry: options parsed before main; rollback and cleanup hooks are guarded" bash -c "
    tail -3 '$INSTALLER' | grep -qx 'parse_installer_args \"\\\$@\" || exit 2' &&
    sed -n '/^rollback_master_transaction() {/,/^}/p' '$INSTALLER' | grep -q 'PANEL_SETUP_STARTED:-false' &&
    sed -n '/^cleanup() {/,/^}/p' '$INSTALLER' | grep -q 'PANEL_SETUP_STARTED:-false'"

# ------------------------------------------------------------- scenarios

openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 30 -subj /CN=panel \
    -keyout "$WORK/key.pem" -out "$WORK/cert.pem" >/dev/null 2>&1
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 30 -subj /CN=other \
    -keyout "$WORK/key2.pem" -out "$WORK/cert2.pem" >/dev/null 2>&1

# One scenario: a fresh temporary root and the stand-ins, in a subshell.
# Usage: scenario NAME; then the body runs in "( ... )" by the caller.
prepare() {
    S="$WORK/s.$1"
    rm -rf -- "$S"
    mkdir -p "$S/root/etc" "$S/root/var/lib" "$S/systemd" "$S/recovery" "$S/log" "$S/active"
    : > "$S/owners"; : > "$S/calls"
    export INFRAGUARD_PANEL_ROOT="$S/root"
    export INFRAGUARD_PANEL_UNIT_PATH="$S/systemd/infraguard-panel.service"
    export INFRAGUARD_PANEL_ALERTS_DROPIN_PATH="$S/systemd/infraguard-alerts.service.d/notifications.conf"
    export INFRAGUARD_PANEL_SETUP_LOCK="$S/lock/panel-setup.lock"
    export INFRAGUARD_PANEL_LOCK_WAIT=1 INFRAGUARD_PANEL_ALERTS_WAIT=2
    MASTER_INSTALL_DIR="$PACKAGE"
    MASTER_STATE_DIR="$S/root/var/lib/infraguard-master"
    MASTER_RECOVERY_ROOT="$S/recovery"
    mkdir -p "$MASTER_STATE_DIR"
    # shellcheck source=/dev/null
    source "$SETUP"
    PANEL_ENABLED="true"
}

# Stand-ins (defined once; they read $S).
log_info() { printf 'INFO %s\n' "$1" >> "$S/log/install.log"; }
log_error() { printf 'ERROR %s\n' "$1" >> "$S/log/install.log"; }
sleep() { :; }
pgrep() { [[ -f "$S/running-panel" ]]; }
selinux_is_enabled() { [[ -f "$S/selinux" ]]; }
restorecon() { echo "restorecon $*" >> "$S/calls"; }
systemctl() {
    echo "systemctl $*" >> "$S/calls"
    case "$1" in
        is-active) [[ -f "$S/active/${*: -1}" ]] ;;
        stop) rm -f -- "$S/active/$2" ;;
        daemon-reload) [[ ! -f "$S/fail-daemon-reload" ]] ;;
        *) return 0 ;;
    esac
}
getent() { grep -qx "$1:$2" "$S/accounts" 2>/dev/null; }
groupadd() { echo "groupadd $*" >> "$S/calls"; echo "group:${*: -1}" >> "$S/accounts"; }
useradd() { echo "useradd $*" >> "$S/calls"; echo "passwd:${*: -1}" >> "$S/accounts"; }
id() {
    case "$1" in
        -gn) cat "$S/primary-$2" 2>/dev/null || echo "infraguard-panel" ;;
        -Gn) cat "$S/groups-$2" 2>/dev/null || echo "infraguard-panel" ;;
        *) command id "$@" ;;
    esac
}
chown() {
    local owner="" path
    [[ "$1" == "--" ]] && shift
    owner="$1"; shift
    [[ "${1:-}" == "--" ]] && shift
    for path in "$@"; do
        [[ -e "$path" ]] || return 1
        printf '%s\t%s\n' "$path" "$owner" >> "$S/owners"
    done
}
panel_owner_of_stub() {
    local owner
    owner="$(awk -F'\t' -v p="$1" '$1 == p {o = $2} END {print o}' "$S/owners")"
    printf '%s' "${owner:-root:root}"
}
isolation_stub() { echo "isolation-check" >> "$S/calls"; [[ ! -f "$S/fail-isolation" ]]; }
install_stubs() {
    panel_owner_of() { panel_owner_of_stub "$@"; }
    panel_isolation_check() { isolation_stub; }
    # The read check opens the files for real, as the test's own user.
    panel_as_panel() { echo "as-panel ${*: -4}" >> "$S/calls"; "$@"; }
}

# Everything below the temporary root and the unit directory: type, mode,
# recorded owner, contents.
snapshot() {
    (cd "$S" && find root systemd -mindepth 1 -printf '%p %y %m\n' | sort | while read -r path type mode; do
        printf '%s %s %s %s' "$path" "$type" "$mode" "$(panel_owner_of_stub "$S/$path")"
        [[ "$type" == f ]] && printf ' %s' "$(sha256sum < "$path" | cut -c1-16)"
        echo
    done)
}

new_install() {  # first installation inputs
    PANEL_ORIGIN="https://panel.example.com:8443"
    PANEL_TLS_CERT_SOURCE="$WORK/cert.pem"
    PANEL_TLS_KEY_SOURCE="$WORK/key.pem"
}

run_install() {  # preflight + setup; on failure the rollback, as the Master installer does
    panel_preflight > "$S/log/out" 2>&1 || return 10
    if ! panel_setup >> "$S/log/out" 2>&1; then
        panel_rollback >> "$S/log/out" 2>&1 || return 12
        panel_finish FAILED >> "$S/log/out" 2>&1
        return 11
    fi
    panel_finish SUCCESS >> "$S/log/out" 2>&1
}

mode_of() { stat -c '%a' -- "$S/root$1"; }
owner_of() { panel_owner_of_stub "$S/root$1"; }

legacy_store() {  # a store left by an unpackaged panel: journals, locks, an open intent
    local store="$MASTER_STATE_DIR/domain-setup"
    mkdir -p "$store/notifications" "$S/root/etc/old"
    printf '{"schema":"infraguard.domain-config","schema_version":1,"revision":2,"timezone":"UTC","domains":[{"domain":"example.com"}]}\n' \
        > "$S/root/etc/old/domains.json"
    local hash
    hash="$(sha256sum < "$S/root/etc/old/domains.json" | cut -d' ' -f1)"
    : > "$store/domain-setup.lock"
    printf '{"v":1,"event":"intent","request_id":"r1","config_sha256":"%s"}\n' "$hash" > "$store/domain-setup-audit.jsonl"
    printf '{"schema":"infraguard.domain-notifications","schema_version":1,"domains":{}}\n' \
        > "$store/notifications/domain-notifications.json"
    printf '{"v":1,"event":"committed","request_id":"n1"}\n' > "$store/notifications/notifications-audit.jsonl"
    : > "$store/notifications/notifications.lock"
    printf 'partial' > "$store/notifications/.domain-notifications.json.save-abc123"
    chmod 0640 "$store/domain-setup-audit.jsonl" "$store/notifications/"*.json*
    mkdir -p "$S/root/etc/infraguard-panel"
    python3 -c 'import json, sys
json.dump({"origin": "https://old.example.com", "credentials": "/etc/infraguard-panel/credentials.json",
           "tls_cert": "/etc/infraguard-panel/tls.crt", "tls_key": "/etc/infraguard-panel/tls.key",
           "port": 9443, "idle_timeout": 600,
           "domain_config": sys.argv[1], "domain_state_dir": sys.argv[2]}, open(sys.argv[3], "w"))' \
        "$S/root/etc/old/domains.json" "$store" "$S/root/etc/infraguard-panel/panel.json"
    cp "$WORK/cert.pem" "$S/root/etc/infraguard-panel/tls.crt"
    cp "$WORK/key.pem" "$S/root/etc/infraguard-panel/tls.key"
    printf '{"username":"admin","password_hash":"x"}\n' > "$S/root/etc/infraguard-panel/credentials.json"
}

echo
echo "=== FRESH INSTALLATION ==="
(
    prepare fresh; install_stubs; new_install
    touch "$S/active/infraguard-alerts.timer"
    run_install; rc=$?
    check "Fresh opt-in installation succeeds (rc $rc: $(tail -2 "$S/log/out" | tr '\n' ' '))" test "$rc" = 0
    check "Groups and the system account created" bash -c "
        grep -qx 'groupadd --system infraguard-panel' '$S/calls' &&
        grep -qx 'groupadd --system infraguard-notify-read' '$S/calls' &&
        grep -qx 'groupadd --system infraguard-domain-read' '$S/calls' &&
        grep -qx 'useradd --system --gid infraguard-panel --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin infraguard-panel' '$S/calls'"
    check "No group membership is changed by the Master installer" \
        bash -c "! grep -qE '^(usermod|gpasswd)' '$S/calls'"
    layout_ok=""
    for spec in "/etc/infraguard-panel 750 root:infraguard-panel" \
                "/etc/infraguard-panel/panel.json 640 root:infraguard-panel" \
                "/etc/infraguard-panel/tls.crt 644 root:infraguard-panel" \
                "/etc/infraguard-panel/tls.key 640 root:infraguard-panel" \
                "/var/lib/infraguard-panel 710 infraguard-panel:infraguard-notify-read" \
                "/var/lib/infraguard-panel/domain-setup 710 infraguard-panel:infraguard-notify-read" \
                "/var/lib/infraguard-panel/domain-setup/notifications 2750 infraguard-panel:infraguard-notify-read" \
                "/etc/infraguard-domains 2750 infraguard-panel:infraguard-domain-read"; do
        read -r path mode owner <<< "$spec"
        [[ "$(mode_of "$path")" == "$mode" && "$(owner_of "$path")" == "$owner" ]] ||
            layout_ok+=" $path($(mode_of "$path") $(owner_of "$path"))"
    done
    check "Exact modes and owners of the layout${layout_ok:+:$layout_ok}" test -z "$layout_ok"
    check "TLS copied byte for byte" bash -c "cmp -s '$WORK/cert.pem' '$S/root/etc/infraguard-panel/tls.crt' &&
        cmp -s '$WORK/key.pem' '$S/root/etc/infraguard-panel/tls.key'"
    check "panel.json: origin, loopback, fixed domain paths, no secrets" python3 -c '
import json, sys
d = json.load(open(sys.argv[1]))
assert d == {"origin": "https://panel.example.com:8443", "listen": "127.0.0.1", "port": 8443,
             "credentials": "/etc/infraguard-panel/credentials.json",
             "tls_cert": "/etc/infraguard-panel/tls.crt", "tls_key": "/etc/infraguard-panel/tls.key",
             "domain_config": "/etc/infraguard-domains/domains.json",
             "domain_state_dir": "/var/lib/infraguard-panel/domain-setup"}, d' "$S/root/etc/infraguard-panel/panel.json"
    check "Units installed from the package, daemon reloaded" bash -c "
        cmp -s '$PACKAGE/systemd/infraguard-panel.service' '$INFRAGUARD_PANEL_UNIT_PATH' &&
        cmp -s '$PACKAGE/systemd/infraguard-alerts.service.d/notifications.conf' '$INFRAGUARD_PANEL_ALERTS_DROPIN_PATH' &&
        [[ \$(stat -c %a '$INFRAGUARD_PANEL_UNIT_PATH') == 644 ]] && grep -qx 'systemctl daemon-reload' '$S/calls'"
    check "The panel unit is never enabled or started" \
        bash -c "! grep -E '^systemctl (enable|start|restart|reenable)' '$S/calls' | grep -q panel"
    check "Running alert timer stopped for the migration (restarted by the Master's own step)" \
        bash -c "grep -qx 'systemctl stop infraguard-alerts.timer' '$S/calls' && ! grep -qE '^systemctl (start|enable)' '$S/calls'"
    check "Isolation check run under the panel identity" grep -qx isolation-check "$S/calls"
    check "Backup and lock released after success" bash -c "[[ -z \$(ls -A '$S/recovery') ]] && [[ -z '$PANEL_LOCK_FD' ]]"
    check "Next steps: hash-password, then root:infraguard-panel 0640 and a read check as the panel, and the local probe" bash -c "
        grep -q 'hash-password --credentials /etc/infraguard-panel/credentials.json' '$S/log/out' &&
        grep -qF 'sudo chown root:infraguard-panel /etc/infraguard-panel/credentials.json && sudo chmod 0640 /etc/infraguard-panel/credentials.json' '$S/log/out' &&
        grep -qF 'sudo setpriv --reuid=infraguard-panel --regid=infraguard-panel --clear-groups --no-new-privs test -r /etc/infraguard-panel/credentials.json' '$S/log/out' &&
        grep -q 'install-probe.sh install --domains-dir /etc/infraguard-domains' '$S/log/out'"

    # Idempotent rerun: no option needed, nothing changes.
    before="$(snapshot)"
    source "$SETUP"; PANEL_ENABLED="true"; install_stubs
    : > "$S/calls"
    run_install; rc=$?
    after="$(snapshot)"
    check "Rerun without options succeeds (rc $rc)" test "$rc" = 0
    check "Rerun changes nothing (contents, modes, owners)" test "$before" = "$after"
    check "Rerun creates no account or group" bash -c "! grep -qE '^(groupadd|useradd)' '$S/calls'"
)

echo
echo "=== EXISTING SETTINGS AND INPUTS ==="
(
    prepare keep; install_stubs; new_install
    run_install >/dev/null
    printf '{"username":"admin","password_hash":"secret-hash"}\n' > "$S/root/etc/infraguard-panel/credentials.json"
    python3 - "$S/root/etc/infraguard-panel/panel.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1])); d["port"] = 9443; d["idle_timeout"] = 600
json.dump(d, open(sys.argv[1], "w"))
PY
    creds="$(sha256sum < "$S/root/etc/infraguard-panel/credentials.json")"
    source "$SETUP"; PANEL_ENABLED="true"; install_stubs
    run_install; rc=$?
    check "Rerun keeps credentials, port and timeout (rc $rc)" python3 -c '
import json, sys
d = json.load(open(sys.argv[1]))
assert (d["port"], d["idle_timeout"], d["origin"]) == (9443, 600, "https://panel.example.com:8443"), d' \
        "$S/root/etc/infraguard-panel/panel.json"
    check "Credentials file untouched" test "$creds" = "$(sha256sum < "$S/root/etc/infraguard-panel/credentials.json")"

    source "$SETUP"; PANEL_ENABLED="true"; install_stubs; PANEL_ORIGIN="https://other.example.com"
    run_install; rc=$?
    check "A different --panel-origin is refused, panel.json kept (rc $rc)" bash -c "
        [[ $rc == 10 ]] && grep -q 'panel.json keeps origin' '$S/log/out'"
    source "$SETUP"; PANEL_ENABLED="true"; install_stubs; PANEL_LISTEN="0.0.0.0"
    run_install; rc=$?
    check "A different --panel-listen is refused (rc $rc)" test "$rc" = 10

    source "$SETUP"; PANEL_ENABLED="true"; install_stubs
    PANEL_TLS_CERT_SOURCE="$WORK/cert2.pem"; PANEL_TLS_KEY_SOURCE="$WORK/key2.pem"
    run_install; rc=$?
    check "New TLS files replace the copies on request (rc $rc)" bash -c "
        [[ $rc == 0 ]] && cmp -s '$WORK/cert2.pem' '$S/root/etc/infraguard-panel/tls.crt' &&
        cmp -s '$WORK/key2.pem' '$S/root/etc/infraguard-panel/tls.key'"
)
(
    prepare inputs; install_stubs
    PANEL_TLS_CERT_SOURCE="$WORK/cert.pem"; PANEL_TLS_KEY_SOURCE="$WORK/key.pem"
    run_install; rc=$?
    check "First installation without --panel-origin refused (rc $rc)" bash -c "[[ $rc == 10 ]] && grep -q 'needs --panel-origin' '$S/log/out'"
    source "$SETUP"; PANEL_ENABLED="true"; install_stubs; PANEL_ORIGIN="https://panel.example.com"
    run_install; rc=$?
    check "First installation without TLS refused (rc $rc)" bash -c "[[ $rc == 10 ]] && grep -q 'give --panel-tls-cert' '$S/log/out'"
    source "$SETUP"; PANEL_ENABLED="true"; install_stubs; new_install; PANEL_TLS_KEY_SOURCE="$WORK/key2.pem"
    run_install; rc=$?
    check "A key that does not match the certificate is refused (rc $rc)" bash -c "[[ $rc == 10 ]] && grep -q 'does not match' '$S/log/out'"
    ln -s "$WORK/cert.pem" "$WORK/cert-link.pem"
    source "$SETUP"; PANEL_ENABLED="true"; install_stubs; new_install; PANEL_TLS_CERT_SOURCE="$WORK/cert-link.pem"
    run_install; rc=$?
    check "A linked TLS file is refused (rc $rc)" test "$rc" = 10
    echo "not pem" > "$WORK/bad.pem"
    source "$SETUP"; PANEL_ENABLED="true"; install_stubs; new_install; PANEL_TLS_CERT_SOURCE="$WORK/bad.pem"
    run_install; rc=$?
    check "A file that is not a certificate is refused (rc $rc)" test "$rc" = 10
    check "Refused installations changed nothing" \
        test -z "$(find "$S/root/etc" "$S/root/var/lib/infraguard-master" "$S/systemd" "$S/recovery" -mindepth 1)"
    check "No key material in any output" bash -c "! grep -q 'PRIVATE KEY' '$S/log/out' '$S/log/install.log'"
)
(
    prepare running; install_stubs; new_install
    touch "$S/active/infraguard-panel.service"
    run_install; rc=$?
    check "An active panel service is refused (rc $rc)" bash -c "[[ $rc == 10 ]] && grep -q 'infraguard-panel.service is running' '$S/log/out'"
    rm "$S/active/infraguard-panel.service"; touch "$S/running-panel"
    source "$SETUP"; PANEL_ENABLED="true"; install_stubs; new_install
    run_install; rc=$?
    check "A running panel process is refused (rc $rc)" test "$rc" = 10
    rm "$S/running-panel"
    echo "passwd:infraguard-panel" >> "$S/accounts"
    echo "infraguard-panel infraguard-master" > "$S/groups-infraguard-panel"
    source "$SETUP"; PANEL_ENABLED="true"; install_stubs; new_install
    run_install; rc=$?
    check "An existing panel account in infraguard-master is refused (rc $rc)" bash -c "[[ $rc == 10 ]] && grep -q 'can read the bot token' '$S/log/out'"
    rm "$S/groups-infraguard-panel"; echo users > "$S/primary-infraguard-panel"
    source "$SETUP"; PANEL_ENABLED="true"; install_stubs; new_install
    run_install; rc=$?
    check "An existing panel account with another primary group is refused (rc $rc)" test "$rc" = 10
    rm "$S/primary-infraguard-panel"
    mkdir -p "$S/root/etc/elsewhere"; ln -s "$S/root/etc/elsewhere" "$S/root/etc/infraguard-domains"
    source "$SETUP"; PANEL_ENABLED="true"; install_stubs; new_install
    run_install; rc=$?
    check "A link at a layout path is refused (rc $rc)" bash -c "[[ $rc == 10 ]] && grep -q 'unexpected type or link' '$S/log/out'"
)

echo
echo "=== MIGRATION ==="
(
    prepare migrate; install_stubs; legacy_store
    source_before="$(cd "$MASTER_STATE_DIR/domain-setup" && find . -type f -exec sha256sum {} + | sort)"
    tree_before="$(panel_tree_manifest "$MASTER_STATE_DIR/domain-setup")"
    run_install; rc=$?
    dest="$S/root/var/lib/infraguard-panel/domain-setup"
    check "Migration from the old store succeeds (rc $rc: $(tail -1 "$S/log/out"))" test "$rc" = 0
    same=""
    for file in domain-setup.lock domain-setup-audit.jsonl notifications/domain-notifications.json \
                notifications/notifications-audit.jsonl notifications/notifications.lock; do
        cmp -s <(printf '%s\n' "$source_before" | awk -v f="./$file" '$2 == f {print $1}') \
               <(sha256sum < "$dest/$file" | cut -d' ' -f1) || same+=" $file"
    done
    check "Store, journals and locks migrated together, byte for byte${same:+ (differs:$same)}" test -z "$same"
    check "Interrupted-save leftovers are not migrated" test ! -e "$dest/notifications/.domain-notifications.json.save-abc123"
    check "The open intent is carried over and reported" grep -q 'open intent carried over: domain-setup-audit.jsonl' "$S/log/out"
    check "Its configuration came along: the intent still resolves to committed" python3 -I -c '
import hashlib, json, sys
last = json.loads(open(sys.argv[1]).read().splitlines()[-1])
data = open(sys.argv[2], "rb").read()
assert last["event"] == "intent" and hashlib.sha256(data).hexdigest() == last["config_sha256"]' \
        "$dest/domain-setup-audit.jsonl" "$S/root/etc/infraguard-domains/domains.json"
    check "Migrated file modes and owners" bash -c "
        [[ \$(stat -c %a '$dest/notifications/domain-notifications.json') == 640 &&
           \$(stat -c %a '$dest/domain-setup.lock') == 600 ]]"
    check "Migrated owners follow the layout" bash -c "
        [[ '$(owner_of /var/lib/infraguard-panel/domain-setup/notifications/domain-notifications.json)' == infraguard-panel:infraguard-notify-read &&
           '$(owner_of /var/lib/infraguard-panel/domain-setup/domain-setup-audit.jsonl)' == infraguard-panel:infraguard-panel &&
           '$(owner_of /etc/infraguard-domains/domains.json)' == infraguard-panel:infraguard-domain-read ]]"
    check "panel.json repointed to the packaged paths, other settings kept" python3 -c '
import json, sys
d = json.load(open(sys.argv[1]))
assert d["domain_config"] == "/etc/infraguard-domains/domains.json"
assert d["domain_state_dir"] == "/var/lib/infraguard-panel/domain-setup"
assert (d["origin"], d["port"], d["idle_timeout"]) == ("https://old.example.com", 9443, 600)' \
        "$S/root/etc/infraguard-panel/panel.json"
    check "Old store deleted only after the successful installation" test ! -e "$MASTER_STATE_DIR/domain-setup"
    check "Old domains.json kept (other readers)" test -f "$S/root/etc/old/domains.json"

    backups=("$S"/recovery/panel.*)
    backup="${backups[0]}"
    check "Successful migration keeps exactly one backup, mode 0700" bash -c "
        [[ ${#backups[@]} == 1 && -d '$backup' && \$(stat -c %a '$backup') == 700 ]]"
    check "Backup holds the whole source (leftovers too), verified against the manifest taken under the locks" bash -c '
        source "$1"
        [[ "$(cat "$2/source.manifest")" == "$3" && "$(panel_tree_manifest "$2/source")" == "$3" ]] &&
        [[ -f "$2/source/notifications/.domain-notifications.json.save-abc123" ]]' _ "$SETUP" "$backup" "$tree_before"
    check "Backup holds the old configuration, the owner/mode records and the migration record" bash -c "
        cmp -s '$S/root/etc/old/domains.json' '$backup/config/domains.json' &&
        grep -q $'^dir\t' '$backup/manifest' && grep -q '^source=$MASTER_STATE_DIR/domain-setup\$' '$backup/migration' &&
        grep -q '^source_mode=' '$backup/migration' && grep -q '^source_deleted=' '$backup/migration'"
    check "The kept backup is announced" grep -q "migration backup kept: $backup" "$S/log/out"
    # Recoverability after the source was deleted: put the snapshot back.
    cp -a "$backup/source" "$S/restored"
    check "Restored source is identical to the original store" \
        test "$(panel_tree_manifest "$S/restored")" = "$tree_before"
    check "Restored store validates and its open intent resolves with the backed-up configuration" bash -c '
        source "$1"; MASTER_INSTALL_DIR="$2"
        panel_py store "$3" >/dev/null &&
        python3 -I -c "
import hashlib, json, sys
last = json.loads(open(sys.argv[1]).read().splitlines()[-1])
assert hashlib.sha256(open(sys.argv[2], \"rb\").read()).hexdigest() == last[\"config_sha256\"]" \
            "$3/domain-setup-audit.jsonl" "$4/config/domains.json"' _ "$SETUP" "$PACKAGE" "$S/restored" "$backup"

    source "$SETUP"; PANEL_ENABLED="true"; install_stubs
    run_install; rc=$?
    check "Rerun after migration succeeds and migrates nothing (rc $rc)" bash -c "
        [[ $rc == 0 ]] && ! grep -q 'Preferences to migrate' '$S/log/out'"
)
(
    prepare post-copy; install_stubs; legacy_store
    store="$MASTER_STATE_DIR/domain-setup"
    tree_before="$(panel_tree_manifest "$store")"
    eval "original_panel_install_units() $(declare -f panel_install_units | tail -n +2)"
    panel_install_units() {   # a writer appends after the copy was taken
        printf '{"v":1,"event":"committed","request_id":"late"}\n' >> "$store/domain-setup-audit.jsonl"
        original_panel_install_units "$@"
    }
    run_install; rc=$?
    backup="$(ls -d "$S"/recovery/panel.*)"
    check "A write after the copy does not fail the installation (rc $rc)" test "$rc" = 0
    check "...the changed source is kept with the late write" grep -q '"request_id":"late"' "$store/domain-setup-audit.jsonl"
    check "...and reported for reconciliation" grep -q "WARNING: the source store changed after it was migrated; it is kept" "$S/log/out"
    check "...the backup is kept and still holds the copy as migrated" bash -c '
        source "$1"; [[ "$(panel_tree_manifest "$2/source")" == "$3" ]] && ! grep -q "^source_deleted=" "$2/migration"' \
        _ "$SETUP" "$backup" "$tree_before"
)
(
    prepare finish-locked; install_stubs; legacy_store
    store="$MASTER_STATE_DIR/domain-setup"
    panel_preflight > "$S/log/out" 2>&1 && panel_setup >> "$S/log/out" 2>&1; rc=$?
    ( flock 9; touch "$S/held"; while [[ ! -f "$S/release" ]]; do command sleep 0.05; done ) 9>> "$store/notifications/notifications.lock" &
    holder=$!
    while [[ ! -f "$S/held" ]]; do command sleep 0.05; done
    panel_finish SUCCESS >> "$S/log/out" 2>&1
    touch "$S/release"; wait "$holder"
    check "A writer holding a source lock at the end keeps the source (setup rc $rc)" bash -c "
        [[ $rc == 0 && -d '$store' ]] && grep -q 'locked or changed; it is kept' '$S/log/out'"
    check "...the backup is kept" test -n "$(ls -d "$S"/recovery/panel.* 2>/dev/null)"
    check "...and the provisioning lock is released" test -z "$PANEL_LOCK_FD"
)
(
    prepare finish-corrupt; install_stubs; legacy_store
    store="$MASTER_STATE_DIR/domain-setup"
    panel_preflight > "$S/log/out" 2>&1 && panel_setup >> "$S/log/out" 2>&1; rc=$?
    echo tampered >> "$PANEL_BACKUP_DIR/source/domain-setup-audit.jsonl"
    panel_finish SUCCESS >> "$S/log/out" 2>&1
    check "A backup that no longer verifies keeps the source (setup rc $rc)" bash -c "
        [[ $rc == 0 && -d '$store' ]] && grep -q 'backup does not verify; the source store is kept' '$S/log/out'"
)
(
    prepare finish-no-migration; install_stubs; new_install
    run_install; rc=$?
    check "Without a migration the backup is removed after success (rc $rc)" \
        test -z "$(find "$S/recovery" -mindepth 1)"
)
(
    prepare interrupted; install_stubs; legacy_store
    mkdir -p "$S/root/var/lib/infraguard-panel/.domain-setup.migrating.99999/notifications"
    echo junk > "$S/root/var/lib/infraguard-panel/.domain-setup.migrating.99999/domain-setup-audit.jsonl"
    run_install; rc=$?
    check "An interrupted migration's staging is removed and the migration completes (rc $rc)" bash -c "
        [[ $rc == 0 ]] && [[ ! -e '$S/root/var/lib/infraguard-panel/.domain-setup.migrating.99999' ]] &&
        grep -q 'removing an interrupted migration' '$S/log/install.log'"
)
(
    prepare locked; install_stubs; legacy_store
    store="$MASTER_STATE_DIR/domain-setup"
    before="$(cd "$store" && find . -type f -exec sha256sum {} + | sort)"
    ( flock 9; touch "$S/held"; while [[ ! -f "$S/release" ]]; do command sleep 0.05; done ) 9>> "$store/domain-setup.lock" &
    holder=$!
    while [[ ! -f "$S/held" ]]; do command sleep 0.05; done
    run_install; rc=$?
    touch "$S/release"; wait "$holder"
    check "A save holding the source lock stops the migration (rc $rc)" bash -c "
        [[ $rc == 11 ]] && grep -q 'locked by a running save' '$S/log/out'"
    check "...and the source store is unchanged and kept" \
        test "$before" = "$(cd "$store" && find . -type f -exec sha256sum {} + | sort)"
    check "...and nothing was left in the destination" test ! -e "$S/root/var/lib/infraguard-panel"
)
(
    prepare collide; install_stubs; legacy_store
    mkdir -p "$S/root/var/lib/infraguard-panel/domain-setup"
    echo '{"v":1}' > "$S/root/var/lib/infraguard-panel/domain-setup/domain-setup-audit.jsonl"
    run_install; rc=$?
    check "A populated destination and a source are refused (collision, rc $rc)" bash -c "
        [[ $rc == 10 ]] && grep -q 'resolve this by hand' '$S/log/out'"
)
(
    prepare ambiguous; install_stubs; legacy_store
    mkdir -p "$S/root/var/lib/other-store"
    python3 - "$S/root/etc/infraguard-panel/panel.json" "$S/root/var/lib/other-store" <<'PY'
import json, sys
d = json.load(open(sys.argv[1])); d["domain_state_dir"] = sys.argv[2]
json.dump(d, open(sys.argv[1], "w"))
PY
    run_install; rc=$?
    check "Two source stores are refused (ambiguous, rc $rc)" bash -c "
        [[ $rc == 10 ]] && grep -q 'two preference stores exist' '$S/log/out'"
)
(
    prepare unknown-config; install_stubs; legacy_store
    python3 - "$S/root/etc/infraguard-panel/panel.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1])); del d["domain_config"]
json.dump(d, open(sys.argv[1], "w"))
PY
    run_install; rc=$?
    check "Saves without a known domains.json are refused (rc $rc)" bash -c "
        [[ $rc == 10 ]] && grep -q 'domains.json they wrote is unknown' '$S/log/out'"
)
(
    prepare strange; install_stubs; legacy_store
    echo x > "$MASTER_STATE_DIR/domain-setup/notes.txt"
    run_install; rc=$?
    check "An unexpected file in the source store is refused (rc $rc)" bash -c "
        [[ $rc == 10 ]] && grep -q 'unexpected file in the store' '$S/log/out'"
)
(
    prepare config-collision; install_stubs; legacy_store
    mkdir -p "$S/root/etc/infraguard-domains"
    echo '{"different": true}' > "$S/root/etc/infraguard-domains/domains.json"
    run_install; rc=$?
    check "Two different domains.json files are refused (rc $rc)" bash -c "
        [[ $rc == 10 ]] && grep -q 'different contents' '$S/log/out'"
)

echo
echo "=== FAILURE AT EVERY STAGE, ROLLBACK ==="
stages=(panel_take_lock panel_detect_sources panel_begin_backup panel_quiesce_alerts
        panel_provision_identity panel_apply_layout panel_install_tls panel_write_config
        panel_snapshot_source panel_migrate_store panel_install_units panel_apply_labels panel_verify)
for stage in "${stages[@]}"; do
    for when in before after; do
    (
        prepare "fail-$stage-$when"; install_stubs; legacy_store
        touch "$S/selinux"
        store="$MASTER_STATE_DIR/domain-setup"
        source_before="$(cd "$store" && find . -type f -exec sha256sum {} + | sort)"
        panel_preflight > "$S/log/out" 2>&1 || { fail "$stage: preflight"; exit 0; }
        before="$(snapshot)"
        eval "original_$stage() $(declare -f "$stage" | tail -n +2)"
        if [[ "$when" == before ]]; then
            eval "$stage() { return 1; }"
        else
            eval "$stage() { original_$stage \"\$@\" >> '$S/log/out' 2>&1; return 1; }"
        fi
        panel_setup >> "$S/log/out" 2>&1 && { fail "$stage ($when): setup did not fail"; exit 0; }
        panel_rollback >> "$S/log/out" 2>&1; rb=$?
        panel_finish FAILED
        after="$(snapshot)"
        problems=""
        [[ $rb == 0 ]] || problems+=" rollback-rc=$rb"
        [[ "$before" == "$after" ]] || problems+=" state:$(diff <(echo "$before") <(echo "$after") | grep '^[<>]' | head -3 | tr '\n' ';')"
        [[ "$source_before" == "$(cd "$store" && find . -type f -exec sha256sum {} + | sort)" ]] || problems+=" source-changed"
        [[ -z "$PANEL_LOCK_FD" ]] || problems+=" lock-held"
        if [[ "$stage" != panel_take_lock && "$stage" != panel_detect_sources &&
              ! ( "$stage" == panel_begin_backup && "$when" == before ) ]]; then
            [[ -f "$PANEL_BACKUP_DIR/manifest" ]] || problems+=" backup-missing"
        fi
        if [[ -z "$problems" ]]; then
            pass "Failure $when $stage: everything restored, source and backup kept"
        else
            fail "Failure $when $stage:$problems"
        fi
    )
    done
done
(
    prepare isolation-fails; install_stubs; legacy_store; touch "$S/fail-isolation"
    before="$(snapshot)"
    run_install; rc=$?
    check "A failing isolation check rolls everything back (rc $rc)" bash -c "
        [[ $rc == 11 ]] && [[ -d '$MASTER_STATE_DIR/domain-setup' ]]"
    check "...to the exact earlier state" test "$before" = "$(snapshot)"
)
(
    prepare lock-held; install_stubs; new_install
    mkdir -p "$S/lock"
    ( flock 9; touch "$S/held"; while [[ ! -f "$S/release" ]]; do command sleep 0.05; done ) 9>> "$INFRAGUARD_PANEL_SETUP_LOCK" &
    holder=$!
    while [[ ! -f "$S/held" ]]; do command sleep 0.05; done
    run_install; rc=$?
    touch "$S/release"; wait "$holder"
    check "A second concurrent panel installation is refused (provisioning lock, rc $rc)" bash -c "
        [[ $rc == 11 ]] && grep -q 'another panel installation holds' '$S/log/out'"
)
(
    prepare selinux; install_stubs; new_install; touch "$S/selinux"
    run_install; rc=$?
    check "SELinux hosts: restorecon on every panel path (rc $rc)" bash -c "
        [[ $rc == 0 ]] && grep -q 'restorecon -R -F -- $S/root/etc/infraguard-panel $S/root/var/lib/infraguard-panel $S/root/etc/infraguard-domains' '$S/calls'"
)

echo
echo "=== FILES THE PANEL READS (credentials, TLS) ==="
CONF=/etc/infraguard-panel
(
    prepare creds; install_stubs; new_install
    run_install; rc=$?
    creds="$S/root$CONF/credentials.json"
    printf 'a long test password\n' | python3 -I "$PACKAGE/master/panel/app.py" hash-password --credentials "$creds" >/dev/null
    check "hash-password itself still writes a private 0600 file (rc $rc)" bash -c "[[ $rc == 0 && \$(stat -c %a '$creds') == 600 ]]"
    panel_verify > "$S/log/verify" 2>&1; rc=$?
    check "...which the layout check refuses as root:root 0600 (rc $rc)" bash -c "
        [[ $rc != 0 ]] && grep -q 'owner:$creds' '$S/log/verify' && grep -qF 'mode:$creds(600)' '$S/log/verify'"
    # The printed steps, as printed (chown is the stand-in; chmod is real).
    while read -r line; do
        eval "${line//sudo /}"
    done < <(grep -E '^    sudo (chown|chmod) ' "$S/log/out" | sed "s|$CONF|$S/root$CONF|g")
    check "Both documents give the printed credential steps" bash -c "
        for doc in '$ROOT/docs/08-installation-and-deployment.md' '$ROOT/docs/architecture/panel-isolation.md'; do
            grep -qF 'sudo chown root:infraguard-panel /etc/infraguard-panel/credentials.json' \"\$doc\" &&
            grep -qF 'sudo chmod 0640 /etc/infraguard-panel/credentials.json' \"\$doc\" &&
            grep -qF 'test -r /etc/infraguard-panel/credentials.json' \"\$doc\" || exit 1
        done"
    check "The printed steps end with root:infraguard-panel 0640" bash -c "
        [[ \$(stat -c %a '$creds') == 640 && '$(owner_of $CONF/credentials.json)' == root:infraguard-panel ]]"
    : > "$S/calls"
    panel_verify > "$S/log/verify" 2>&1; rc=$?
    check "Layout and read check as the panel pass, opening the credentials and the key (rc $rc)" bash -c "
        [[ $rc == 0 ]] && grep -q 'credentials.json' '$S/calls' && grep -q 'tls.key' '$S/calls'"
    chmod 000 "$creds"
    panel_read_check > "$S/log/read" 2>&1; rc=$?
    chmod 640 "$creds"
    check "An unreadable credentials file fails the read check, naming it (rc $rc)" bash -c "
        [[ $rc != 0 ]] && grep -qF 'not readable by the panel: $creds' '$S/log/read'"

    # A rerun repairs a hand-made root-only file at the packaged path.
    chmod 600 "$creds"; printf '%s\t%s\n' "$creds" root:root >> "$S/owners"
    sum="$(sha256sum < "$creds")"
    source "$SETUP"; PANEL_ENABLED="true"; install_stubs
    run_install; rc=$?
    check "Rerun normalizes root-only credentials to root:infraguard-panel 0640, contents kept (rc $rc)" bash -c "
        [[ $rc == 0 && \$(stat -c %a '$creds') == 640 && '$(owner_of $CONF/credentials.json)' == root:infraguard-panel ]] &&
        [[ '$sum' == \"\$(sha256sum < '$creds')\" ]]"
)
legacy_root_only() {   # the hand-installed panel's files, root-only
    chmod 600 "$S/root$CONF/tls.crt" "$S/root$CONF/tls.key" "$S/root$CONF/credentials.json" "$S/root$CONF/panel.json"
}
(
    prepare legacy-0600; install_stubs; legacy_store; legacy_root_only
    run_install; rc=$?
    modes=""
    for spec in "tls.key 640" "credentials.json 640" "panel.json 640" "tls.crt 644"; do
        read -r name mode <<< "$spec"
        [[ "$(mode_of "$CONF/$name")" == "$mode" && "$(owner_of "$CONF/$name")" == root:infraguard-panel ]] ||
            modes+=" $name($(mode_of "$CONF/$name") $(owner_of "$CONF/$name"))"
    done
    check "Upgrade over root-only 0600 TLS/credentials: panel-read files normalized (rc $rc)${modes:+:$modes}" \
        bash -c "[[ $rc == 0 ]] && [[ -z '$modes' ]]"
    check "...and opened by the read check as the panel" grep -q 'as-panel' "$S/calls"
    chmod 640 "$S/root$CONF/tls.crt"
    source "$SETUP"; PANEL_ENABLED="true"; install_stubs
    run_install; rc=$?
    check "A group-readable certificate at 0640 is kept (rc $rc)" bash -c "[[ $rc == 0 && \$(stat -c %a '$S/root$CONF/tls.crt') == 640 ]]"
    chmod 604 "$S/root$CONF/tls.crt"
    source "$SETUP"; PANEL_ENABLED="true"; install_stubs
    run_install; rc=$?
    check "A certificate the group cannot read (0604) goes to 0644 (rc $rc)" bash -c "[[ $rc == 0 && \$(stat -c %a '$S/root$CONF/tls.crt') == 644 ]]"
)
for failure in isolation read-check; do
(
    prepare "legacy-0600-$failure"; install_stubs; legacy_store; legacy_root_only
    if [[ $failure == isolation ]]; then touch "$S/fail-isolation"; else panel_as_panel() { return 1; }; fi
    before="$(snapshot)"
    run_install; rc=$?
    after="$(snapshot)"
    check "Upgrade over root-only files failing at the $failure check rolls back (rc $rc)" bash -c "
        [[ $rc == 11 ]] && [[ -d '$MASTER_STATE_DIR/domain-setup' ]]"
    check "...to the exact earlier state: 0600 modes, root:root owners, contents" bash -c "
        [[ '$before' == '$after' ]] &&
        [[ \$(stat -c %a '$S/root$CONF/tls.key') == 600 && \$(stat -c %a '$S/root$CONF/credentials.json') == 600 ]] &&
        [[ '$(owner_of $CONF/tls.key)' == root:root && '$(owner_of $CONF/credentials.json)' == root:root ]]"
)
done
set_creds() {   # credentials path in panel.json
    python3 -c 'import json, sys
d = json.load(open(sys.argv[1])); d["credentials"] = sys.argv[2]; json.dump(d, open(sys.argv[1], "w"))' \
        "$S/root$CONF/panel.json" "$1"
}
(
    prepare custom-creds; install_stubs; new_install
    run_install >/dev/null
    custom="$S/custom/credentials.json"; mkdir -p "$S/custom"
    printf '{"username":"admin","password_hash":"x"}\n' > "$custom"; chmod 640 "$custom"
    for hidden in /root/credentials.json /etc/infraguard-master/panel-credentials.json /tmp/creds.json; do
        set_creds "$hidden"; before="$(snapshot)"
        source "$SETUP"; PANEL_ENABLED="true"; install_stubs
        run_install; rc=$?
        check "Credentials the unit cannot see are refused before any change: $hidden (rc $rc)" bash -c "
            [[ $rc == 10 ]] && grep -q 'infraguard-panel.service cannot see' '$S/log/out' && [[ '$before' == '$(snapshot)' ]]"
    done
    # The test root is under /tmp: only /root and /home stay hidden below.
    set_creds "$custom"; sum="$(sha256sum < "$custom")"
    source "$SETUP"; PANEL_ENABLED="true"; install_stubs; PANEL_HIDDEN_PATHS="/root /home"
    run_install; rc=$?
    check "Readable custom credentials are used in place (rc $rc): not moved, re-owned or widened" bash -c "
        [[ $rc == 0 && \$(stat -c %a '$custom') == 640 && '$sum' == \"\$(sha256sum < '$custom')\" ]] &&
        ! grep -q '^$custom	' '$S/owners' && [[ ! -e '$S/root$CONF/credentials.json' ]] &&
        grep -q '$custom' '$S/root$CONF/panel.json' && grep -q '$custom' '$S/calls'"
    chmod 000 "$custom"
    source "$SETUP"; PANEL_ENABLED="true"; install_stubs; PANEL_HIDDEN_PATHS="/root /home"
    run_install; rc=$?
    check "Unreadable custom credentials fail the installation, named, and stay 000 (rc $rc)" bash -c "
        [[ $rc == 11 ]] && grep -qF 'not readable by the panel: $custom' '$S/log/out' && [[ \$(stat -c %a '$custom') == 0 ]]"
    chmod 640 "$custom"; ln -sf "$custom" "$S/custom/link.json"; set_creds "$S/custom/link.json"
    source "$SETUP"; PANEL_ENABLED="true"; install_stubs; PANEL_HIDDEN_PATHS="/root /home"
    run_install; rc=$?
    check "Linked custom credentials are refused (rc $rc)" bash -c "[[ $rc == 10 ]] && grep -q 'not a regular file' '$S/log/out'"
)

echo
echo "=== RESULTS ==="
passed="$(grep -c pass "$RESULTS")"
failed="$(grep -c fail "$RESULTS")"
echo "Passed: $passed"
echo "Failed: $failed"
(( failed == 0 ))
