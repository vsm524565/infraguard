#!/bin/bash

# Interactive enrollment of an installed (but stopped) Agent.
set +x
set +a
set -euo pipefail

ENROLL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$ENROLL_DIR/enrollment.sh"

AGENT_CONFIG_DIR=/etc/infraguard
AGENT_CONFIG_FILE="$AGENT_CONFIG_DIR/agent.conf"
AGENT_PUBLIC_KEY="$AGENT_CONFIG_DIR/agent.pub"
ENROLL_FENCE=/etc/infraguard-tls/enrollment-pending
ENROLL_UNIT=infraguard-agent.service
ENROLL_UNIT_PATH=/etc/systemd/system/$ENROLL_UNIT
ENROLL_INSTALL_DIR=/usr/local/lib/infraguard-agent
ENROLL_LOCK=/run/infraguard-enrollment.lock

enroll_identity() {
    [[ -f "$AGENT_CONFIG_FILE" && ! -L "$AGENT_CONFIG_FILE" &&
       -f "$AGENT_PUBLIC_KEY" && ! -L "$AGENT_PUBLIC_KEY" &&
       -f "$AGENT_CONFIG_DIR/agent.key" && ! -L "$AGENT_CONFIG_DIR/agent.key" ]] ||
        return 1
    local public_key fingerprint
    ENROLL_AGENT_ID="$(runuser -u infraguard -- awk -F= '$1 == "AGENT_ID" {print $2; exit}' "$AGENT_CONFIG_FILE")" ||
        return 1
    [[ "$ENROLL_AGENT_ID" =~ ^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$ ]] ||
        return 1
    # Match the exact string sent by enrollment.sh, which strips trailing
    # newlines when reading agent.pub.
    public_key="$(runuser -u infraguard -- cat -- "$AGENT_PUBLIC_KEY")" || return 1
    fingerprint="$(printf '%s' "$public_key" | sha256sum)" || return 1
    ENROLL_FINGERPRINT="${fingerprint%% *}"
}

enroll_set_config_marker() {
    # Modify the Agent-owned configuration as the Agent, never as root.
    runuser -u infraguard -- sed -i '/^ENROLLMENT_PENDING=/d' "$AGENT_CONFIG_FILE" || return 1
    if [[ "$1" == pending ]]; then
        printf '\nENROLLMENT_PENDING=1\n' |
            runuser -u infraguard -- tee -a "$AGENT_CONFIG_FILE" >/dev/null || return 1
    fi
    sync -f "$AGENT_CONFIG_DIR"
}

enroll_write_fence() {
    local temp
    temp="$(mktemp -- "${ENROLL_FENCE}.XXXXXX")" || return 1
    if ! printf '%s %s %s\n' "$1" "$ENROLL_AGENT_ID" "$ENROLL_FINGERPRINT" > "$temp" ||
       ! sync -f "$temp" || ! mv -fT -- "$temp" "$ENROLL_FENCE" ||
       ! sync -f "$(dirname -- "$ENROLL_FENCE")"; then
        rm -f -- "$temp"
        return 1
    fi
}

enroll_read_fence() {
    local id fingerprint extra
    [[ -f "$ENROLL_FENCE" && ! -L "$ENROLL_FENCE" ]] || return 1
    read -r ENROLL_PHASE id fingerprint extra < "$ENROLL_FENCE" || return 1
    [[ ( "$ENROLL_PHASE" == pending || "$ENROLL_PHASE" == confirmed ) &&
       "$id" == "$ENROLL_AGENT_ID" && "$fingerprint" == "$ENROLL_FINGERPRINT" &&
       -z "$extra" ]]
}

enroll_report_identity() {
    printf 'Agent ID: %s\nHostname: %s\nPublic key fingerprint: %s\n' \
        "$ENROLL_AGENT_ID" "$(hostname)" "${ENROLL_FINGERPRINT:0:16}"
}

enroll_send() {
    # Do not inherit export attributes for values that can carry secrets.
    unset -v enrollment_secret enrollment_request response
    local first="$1" endpoint delay response code status safe_code curl_rc
    local enrollment_secret enrollment_request

    endpoint="$(runuser -u infraguard -- sed -n 's/^MASTER_ENDPOINT=//p' "$AGENT_CONFIG_FILE")" || return 1
    [[ "$endpoint" == https://* ]] || {
        echo "Enrollment requires an HTTPS Master endpoint." >&2
        return 1
    }
    endpoint="$(enrollment_endpoint_from_master_endpoint "$endpoint")" || return 1
    if ! load_transport_policy "$endpoint"; then
        echo "$TRANSPORT_LAST_ERROR" >&2
        return 1
    fi
    if ! { : < /dev/tty; } 2>/dev/null ||
       ! IFS= read -rsp 'Enrollment token: ' enrollment_secret < /dev/tty; then
        echo "Enrollment requires a controlling terminal." >&2
        return 1
    fi
    printf '\n' > /dev/tty
    [[ "$enrollment_secret" =~ ^[0-9a-f]{64}$ ]] || {
        echo "Invalid enrollment token format." >&2
        return 1
    }
    enrollment_request="$(
        printf '%s\n' "$enrollment_secret" |
            runuser -u infraguard -- env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin \
                INFRAGUARD_CONFIG_DIR="$AGENT_CONFIG_DIR" bash -c '
                source "$1"
                IFS= read -r token || exit 1
                public_key="$(cat -- "$AGENT_PUBLIC_KEY")"
                fingerprint="$(printf "%s" "$public_key" | sha256sum)"
                [[ "${fingerprint%% *}" == "$3" ]] || exit 1
                create_enrollment_request_message "$2" "$(get_agent_hostname)" \
                    "$(get_agent_version)" "$public_key" "$token" "$(date +%s)"
                format_message_json
            ' enroll-request "$ENROLL_DIR/enrollment.sh" "$ENROLL_AGENT_ID" "$ENROLL_FINGERPRINT"
    )" || return 1
    unset enrollment_secret

    # By the time curl can attempt the request, the fence is durable.
    # A blocked or killed installer must retain the identity it may have sent.
    if [[ "$first" == yes ]]; then
        systemctl disable --now "$ENROLL_UNIT" || return 1
        # Flush every involved filesystem, including on hosts where /usr
        # and /etc live on separate mounts. A committed remote identity must
        # still have its original keys and software after a power loss.
        sync -f "$ENROLL_INSTALL_DIR" "$(dirname -- "$ENROLL_UNIT_PATH")" \
            "$AGENT_CONFIG_DIR" || return 1
        enroll_write_fence pending || return 1
    fi
    if ! enroll_set_config_marker pending; then
        # The root fence is the recovery authority, even if mirroring the
        # marker in Agent config fails before the first network attempt.
        echo "Could not write the pending marker in Agent configuration. Preserve this identity and run --resume." >&2
        return 1
    fi

    for delay in 0 2 4 8; do
        if (( delay > 0 )); then sleep "$delay" || return 1; fi
        curl_rc=0
        response="$(printf '%s\n' "$enrollment_request" | send_enrollment_http "$endpoint")" ||
            curl_rc=$?
        status="${response##*$'\n'}"
        response="${response%$'\n'*}"
        if [[ "$curl_rc" == 0 && "$status" == 200 ]] &&
            printf '%s' "$response" | python3 -I -c '
import json, sys
try:
    body = json.load(sys.stdin)
    if isinstance(body, dict) and body.get("status") == "enrolled" and body.get("agent_id") == sys.argv[1]:
        sys.exit(0)
except ValueError:
    pass
sys.exit(1)
' "$ENROLL_AGENT_ID" 2>/dev/null; then
            unset enrollment_request
            enroll_write_fence confirmed
            return $?
        fi
        if [[ "$status" == 4[0-9][0-9] ]]; then
            code="$(printf '%s' "$response" | python3 -I -c '
import json, sys
try:
    body = json.load(sys.stdin)
    code = body.get("code") if isinstance(body, dict) else None
    allowed = {
        "identity_exists", "invalid_timestamp", "invalid_token", "session_cancelled",
        "session_claimed", "session_closed", "session_expired", "session_failed", "session_replaced",
    }
    print(code if isinstance(code, str) and code in allowed else "")
except ValueError:
    pass
' 2>/dev/null)" || code=""
            safe_code="${code:-http_$status}"
            echo "Master refused enrollment ($safe_code)." >&2
            return 1
        fi
    done
    echo "Enrollment was not confirmed after retries." >&2
    return 1
}

enroll_finish() {
    [[ "$ENROLL_PHASE" == confirmed ]] || return 1
    enroll_set_config_marker clear || return 1
    rm -- "$ENROLL_FENCE" || return 1
    sync -f "$(dirname -- "$ENROLL_FENCE")" || return 1
    enroll_report_identity
}

enroll_activate() {
    if systemctl enable --now "$ENROLL_UNIT" && enroll_finish; then
        return 0
    fi
    echo "Enrollment is confirmed, but service activation did not finish. Retry --resume." >&2
    return 1
}

# The root-owned fence records an explicitly authorized abandonment. If
# cleanup is interrupted after an identity file is removed, retrying the
# same command can finish without reconstructing any identity or keys.
enroll_load_abandonment() {
    local phase extra
    [[ -f "$ENROLL_FENCE" && ! -L "$ENROLL_FENCE" ]] || return 1
    read -r phase ENROLL_AGENT_ID ENROLL_FINGERPRINT extra < "$ENROLL_FENCE" || return 1
    [[ "$phase" == abandoning && "$ENROLL_AGENT_ID" == "$1" &&
       "$ENROLL_FINGERPRINT" =~ ^[0-9a-f]{64}$ && -z "$extra" ]]
}

enroll_abandon() {
    local id="$1" confirmation
    if ! enroll_load_abandonment "$id"; then
        if ! enroll_identity || ! enroll_read_fence ||
           [[ "$ENROLL_PHASE" != pending || "$id" != "$ENROLL_AGENT_ID" ]]; then
            echo "Abandon requires the exact pending Agent ID." >&2
            return 1
        fi
    fi
    printf 'Verify the Master returns not found for Agent %s. Type NOT REGISTERED %s to discard this installation: ' \
        "$id" "$id" > /dev/tty || return 1
    IFS= read -r confirmation < /dev/tty || return 1
    [[ "$confirmation" == "NOT REGISTERED $id" ]] || return 1
    enroll_write_fence abandoning || return 1
    # Repeat safely if an earlier cleanup already removed the unit.
    if [[ -e "$ENROLL_UNIT_PATH" || -L "$ENROLL_UNIT_PATH" ]]; then
        systemctl disable --now "$ENROLL_UNIT" || return 1
        rm -f -- "$ENROLL_UNIT_PATH" || return 1
    fi
    systemctl daemon-reload || return 1
    rm -f -- "$AGENT_CONFIG_FILE" "$AGENT_CONFIG_DIR/agent.key" "$AGENT_PUBLIC_KEY" || return 1
    sync -f "$AGENT_CONFIG_DIR" || return 1
    # Leave the command available while the recovery fence exists.
    rm -- "$ENROLL_FENCE" || return 1
    sync -f "$(dirname -- "$ENROLL_FENCE")" || return 1
    rm -rf -- "$ENROLL_INSTALL_DIR"
}

enroll_require_installer_lock() {
    [[ /proc/self/fd/9 -ef "$ENROLL_LOCK" ]] || return 1
    local result=0
    flock -n -E 73 "$ENROLL_LOCK" true || result=$?
    # A separate open must see a lock, and the inherited open description
    # must own it. An fd on the correct file alone does not prove either.
    [[ "$result" == 73 ]] && flock -n 9
}

enroll_main() {
    [[ "$EUID" == 0 ]] || { echo "Run enrollment with sudo." >&2; return 1; }
    case "$*" in
        --install|--finish|--resume|"--resume --confirm-enrolled") ;;
        --abandon\ --agent-id\ *) [[ "$#" == 3 ]] || return 1 ;;
        *) echo "Use --resume [--confirm-enrolled] or --abandon --agent-id <Agent ID>." >&2; return 1 ;;
    esac
    # The installer owns this same lock across --install and --finish.
    if [[ "$1" == --install || "$1" == --finish ]]; then
        enroll_require_installer_lock || {
            echo "This option requires the Agent installer transaction." >&2
            return 1
        }
    else
        exec 9>"$ENROLL_LOCK" || return 1
        flock -n 9 || { echo "Another Agent installation or enrollment is running." >&2; return 1; }
    fi
    if [[ "$1" == --abandon ]]; then
        enroll_abandon "$3"
        return $?
    fi
    enroll_identity || { echo "Agent identity is missing or invalid." >&2; return 1; }

    if [[ "$1" == --install ]]; then
        [[ ! -e "$ENROLL_FENCE" && ! -L "$ENROLL_FENCE" ]] || return 1
        if enroll_send yes; then return 0; fi
    else
        enroll_read_fence || { echo "No matching pending Agent identity." >&2; return 1; }
        case "$1" in
            --finish) enroll_finish; return $? ;;
        esac
        if [[ "$ENROLL_PHASE" == confirmed ]] ||
           { [[ "${2:-}" == --confirm-enrolled ]] &&
             enroll_manual_confirmation && enroll_write_fence confirmed; } ||
           { [[ "$#" == 1 ]] && enroll_send no; }; then
            ENROLL_PHASE=confirmed
            enroll_activate
            return $?
        fi
    fi

    if [[ -e "$ENROLL_FENCE" ]]; then
        enroll_report_identity
        echo "Enrollment is pending. Match the Agent ID and fingerprint in the panel, then run:" >&2
        printf '  sudo %s --resume\n' "$ENROLL_DIR/enroll.sh" >&2
        echo "If your matching Agent is enrolled and its replay window has closed, use --resume --confirm-enrolled." >&2
    fi
    return 1
}

enroll_manual_confirmation() {
    local confirmation
    enroll_report_identity
    printf 'Compare this Agent ID and fingerprint with the enrolled record on the Master. Type %s to confirm: ' \
        "$ENROLL_AGENT_ID" > /dev/tty || return 1
    IFS= read -r confirmation < /dev/tty && [[ "$confirmation" == "$ENROLL_AGENT_ID" ]]
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    enroll_main "$@"
fi
