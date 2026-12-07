#!/bin/bash

# InfraGuard
# Agent → Master transport: the one path every Agent message takes
# (heartbeat, diagnostic, delayed resend, enrollment).
#
# Connection policy (docs/architecture/agent-tls.md):
#   https:// endpoint  curl verifies the Master certificate against the
#                      separately provisioned trust file only (never the
#                      system store), checks the host name, requires
#                      TLS 1.2 or later, and requires the public key of
#                      the certificate the Master presents (its SPKI) to
#                      match one of the configured pins. Pins are
#                      mandatory. No redirect, proxy or ~/.curlrc is used.
#   http:// endpoint   only when the root-owned policy says
#                      ALLOW_PLAIN_HTTP=yes (lab or staged migration).
#   anything else      refused, as is any endpoint with user
#                      information, a query, a fragment or unusual
#                      characters.
# A refusal by policy sends nothing and keeps the message for a later
# attempt (is_master_unreachable), so a trust problem never discards
# queued results and never falls back to a weaker connection.

# The policy and trust files are provisioned by the installer as root
# (root:infraguard 0640 in root:infraguard 0750 /etc/infraguard-tls).
# Every file and every directory up to AGENT_TLS_TRUST_ROOT must be owned
# by AGENT_TLS_TRUSTED_UID (root) and not writable by group or others.
# These are assigned here unconditionally: no environment variable (and
# so nothing in the Agent-writable agent.conf) can move or relax them.
# Tests reassign them after sourcing this file.
AGENT_TLS_POLICY_FILE="/etc/infraguard-tls/master-tls.conf"
AGENT_TLS_TRUSTED_UID=0
AGENT_TLS_TRUST_ROOT="/"

# Exit status of a send refused by the policy before any connection.
# curl's own exit codes stay below 100.
TRANSPORT_POLICY_RC=111

# Description of the last failed delivery, for the caller to log.
# The transport itself prints nothing: during a Master outage every
# message fails, and the runtime logs the problem once instead.
TRANSPORT_LAST_ERROR=""

# curl exit code and HTTP status (000 when there was no reply) of the
# last attempt, so callers can tell an unreachable Master from a
# rejected message (is_master_unreachable).
TRANSPORT_LAST_RC=0
TRANSPORT_LAST_HTTP_CODE="000"

# Set by load_transport_policy.
TRANSPORT_CURL_ARGS=()


# True when PATH (not a link) is owned by the trusted owner (or, for a
# directory, by root) and neither the group nor others can write it.
transport_path_is_controlled() {
    local path="$1"
    local info owner mode

    [[ ! -L "$path" ]] || return 1
    info="$(stat -c '%u %a' -- "$path" 2>/dev/null)" || return 1
    read -r owner mode <<< "$info"
    [[ "$owner" =~ ^[0-9]+$ && "$mode" =~ ^[0-7]{3,4}$ ]] || return 1
    [[ "$owner" == "$AGENT_TLS_TRUSTED_UID" || ( "$owner" == 0 && -d "$path" ) ]] || return 1
    (( (8#$mode & 8#022) == 0 ))
}

# True when FILE is a readable regular file and it and every directory
# above it, up to AGENT_TLS_TRUST_ROOT, are controlled as above: nobody
# but the trusted owner can replace it.
transport_file_is_safe() {
    local file="$1"
    local dir

    [[ -f "$file" && ! -L "$file" && -r "$file" ]] || return 1
    transport_path_is_controlled "$file" || return 1

    dir="$(dirname -- "$file")"
    while :; do
        [[ -d "$dir" ]] && transport_path_is_controlled "$dir" || return 1
        [[ "$dir" == "$AGENT_TLS_TRUST_ROOT" || "$dir" == / ]] && break
        dir="$(dirname -- "$dir")"
    done
    [[ "$dir" == "$AGENT_TLS_TRUST_ROOT" ]]
}

# True for an endpoint the transport is willing to contact: http or https,
# a host name, IPv4 or bracketed IPv6 address, an optional port and a plain
# path. No user information, query, fragment, spaces or control characters.
transport_endpoint_is_valid() {
    local endpoint="$1"

    [[ "$endpoint" =~ ^https?://([A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?|\[[0-9A-Fa-f:.]{2,45}\])(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?$ ]]
}


# Build TRANSPORT_CURL_ARGS for ENDPOINT, or set TRANSPORT_LAST_ERROR
# and return 1. Reads the policy file on every call, so a changed trust
# file takes effect at once and a removed one stops delivery at once.
load_transport_policy() {
    local endpoint="$1"
    local policy="$AGENT_TLS_POLICY_FILE"
    local ca_file
    local allow_http="no"
    local pins=""
    local line key value pin pinned=""
    local -a pin_list=()

    TRANSPORT_CURL_ARGS=()

    if ! transport_endpoint_is_valid "$endpoint"; then
        TRANSPORT_LAST_ERROR="Transport policy refused: the Master endpoint must be a plain http(s)://host[:port]/path URL (no user information, query or fragment)."
        return 1
    fi

    if [[ -e "$policy" || -L "$policy" ]]; then
        if ! transport_file_is_safe "$policy"; then
            TRANSPORT_LAST_ERROR="Transport policy refused: $policy or a directory above it is not controlled by root (owner, mode or link)."
            return 1
        fi

        while IFS= read -r line || [[ -n "$line" ]]; do
            [[ -z "$line" || "$line" == \#* ]] && continue
            key="${line%%=*}"
            value="${line#*=}"
            [[ "$line" == *=* ]] || key=""

            case "$key" in
                ALLOW_PLAIN_HTTP)
                    [[ "$value" == yes || "$value" == no ]] || {
                        TRANSPORT_LAST_ERROR="Transport policy refused: ALLOW_PLAIN_HTTP must be yes or no."
                        return 1
                    }
                    allow_http="$value"
                    ;;
                PIN_SHA256)
                    pins="$value"
                    ;;
                *)
                    TRANSPORT_LAST_ERROR="Transport policy refused: unexpected line in $policy."
                    return 1
                    ;;
            esac
        done < "$policy"
    fi

    case "$endpoint" in
        https://*)
            ca_file="$(dirname -- "$policy")/master-ca.pem"

            if [[ ! -e "$ca_file" && ! -L "$ca_file" ]]; then
                TRANSPORT_LAST_ERROR="Transport policy refused: no trusted Master certificate at $ca_file."
                return 1
            fi

            if ! transport_file_is_safe "$ca_file"; then
                TRANSPORT_LAST_ERROR="Transport policy refused: $ca_file or a directory above it is not controlled by root (owner, mode or link)."
                return 1
            fi

            # Pins are mandatory: one, or two during a key rotation.
            if [[ -z "$pins" ]]; then
                TRANSPORT_LAST_ERROR="Transport policy refused: HTTPS needs PIN_SHA256 (the Master public key pin)."
                return 1
            fi

            IFS=',' read -r -a pin_list <<< "$pins"

            if (( ${#pin_list[@]} < 1 || ${#pin_list[@]} > 2 )); then
                TRANSPORT_LAST_ERROR="Transport policy refused: PIN_SHA256 holds one or two pins."
                return 1
            fi

            for pin in "${pin_list[@]}"; do
                if ! [[ "$pin" =~ ^[A-Za-z0-9+/]{43}=$ ]]; then
                    TRANSPORT_LAST_ERROR="Transport policy refused: PIN_SHA256 is not a base64 SHA-256."
                    return 1
                fi
                pinned+="${pinned:+;}sha256//$pin"
            done

            TRANSPORT_CURL_ARGS=(
                --proto =https
                --tlsv1.2
                --cacert "$ca_file"
                --capath /nonexistent-infraguard-capath
                --pinnedpubkey "$pinned"
            )
            ;;
        http://*)
            if [[ "$allow_http" != yes ]]; then
                TRANSPORT_LAST_ERROR="Transport policy refused: plain HTTP to the Master is not allowed (ALLOW_PLAIN_HTTP=yes is a lab or migration setting)."
                return 1
            fi

            TRANSPORT_CURL_ARGS=(--proto =http)
            ;;
        *)
            TRANSPORT_LAST_ERROR="Transport policy refused: the Master endpoint must be an https:// or http:// URL."
            return 1
            ;;
    esac

    return 0
}


# Send a message under the connection policy, with bounded execution
# and explicit transport status. The message goes to curl on standard
# input, never on its command line, so other local users cannot read it
# (enrollment requests carry a token).
send_message_http() {

    local endpoint="$1"
    local message="$2"
    local output
    local rc
    local http_code
    local detail

    TRANSPORT_LAST_ERROR=""
    TRANSPORT_LAST_RC=0
    TRANSPORT_LAST_HTTP_CODE="000"

    if ! load_transport_policy "$endpoint"; then
        TRANSPORT_LAST_RC="$TRANSPORT_POLICY_RC"
        return "$TRANSPORT_POLICY_RC"
    fi

    # The Master's reply body is not needed: success is the HTTP status.
    # Discarding it stops one JSON line per message reaching the journal.
    # --write-out prints the HTTP status (000 when there was no reply)
    # after curl's own error message, if any. No --location: a redirect
    # (for example to http://) is never followed. -q (first argument)
    # ignores any ~/.curlrc; --noproxy '*' ignores proxy variables, so the
    # connection always goes directly to the configured host.
    if output="$(
        curl \
            -q \
            "${TRANSPORT_CURL_ARGS[@]}" \
            --noproxy '*' \
            --silent \
            --show-error \
            --fail \
            --connect-timeout 5 \
            --max-time 15 \
            --request POST \
            --header "Content-Type: application/json" \
            --data-binary @- \
            --output /dev/null \
            --write-out '%{http_code}' \
            "$endpoint" 2>&1 <<< "$message"
    )"; then

        TRANSPORT_LAST_HTTP_CODE="$output"

        # --fail only covers 4xx/5xx; anything but 2xx (a redirect, for
        # instance) is not a delivery.
        if [[ "$output" =~ ^2[0-9][0-9]$ ]]; then
            return 0
        fi

        TRANSPORT_LAST_RC=22
        TRANSPORT_LAST_ERROR="Rejected by Master (HTTP $output)"
        return 22
    else
        rc=$?
    fi

    # Split "curl: (7) Failed to connect ...<newline>000" into parts.
    output="${output//$'\n'/ }"
    http_code="${output: -3}"
    detail="${output%???}"
    detail="${detail% }"
    detail="${detail#curl: (*) }"

    TRANSPORT_LAST_RC="$rc"
    [[ "$http_code" =~ ^[0-9]{3}$ ]] && TRANSPORT_LAST_HTTP_CODE="$http_code"

    case "$rc" in
        6|7|28|52|55|56)
            TRANSPORT_LAST_ERROR="Connectivity failure (curl exit=$rc): ${detail:-no details}"
            ;;
        35|51|53|54|58|59|60|64|66|77|80|82|83|90|91)
            TRANSPORT_LAST_ERROR="TLS verification failure (curl exit=$rc): ${detail:-no details}"
            ;;
        22)
            TRANSPORT_LAST_ERROR="Rejected by Master (HTTP $http_code)"
            ;;
        *)
            TRANSPORT_LAST_ERROR="Unexpected transport error (curl exit=$rc): ${detail:-no details}"
            ;;
    esac

    return "$rc"
}

# Enrollment needs the bounded response body to distinguish a confirmed
# registration from a malformed 200. The caller checks the HTTPS policy
# before making the Agent identity durable and sends the request on stdin.
send_enrollment_http() (
    local endpoint="$1"
    [[ "$endpoint" == https://* ]] || return "$TRANSPORT_POLICY_RC"
    load_transport_policy "$endpoint" || return "$TRANSPORT_POLICY_RC"
    unset SSLKEYLOGFILE
    curl -q "${TRANSPORT_CURL_ARGS[@]}" --noproxy '*' \
        --silent --connect-timeout 5 --max-time 15 --max-filesize 4096 \
        --request POST --header 'Content-Type: application/json' \
        --data-binary @- --write-out '\n%{http_code}' "$endpoint" 2>/dev/null
)

# Identify failures attributable to delivery (including TLS and policy).
is_http_delivery_failure() {
    local rc="$1"

    case "$rc" in
        6|7|18|22|28|35|51|52|53|54|55|56|58|59|60|64|66|77|80|82|83|90|91|111)
            return 0
            ;;
        *)
            return 1
            ;;
    esac
}


# True when the last attempt failed because the Master could not take
# the message: no connection, a timeout, an HTTP 5xx reply, a TLS
# verification failure or a policy refusal (nothing was sent, so the
# message is kept for later). False for a 4xx reply, which means the
# Master read the message and refused it, so sending it again would
# fail the same way.
is_master_unreachable() {

    case "$TRANSPORT_LAST_RC" in
        6|7|18|28|35|51|52|53|54|55|56|58|59|60|64|66|77|80|82|83|90|91|111)
            return 0
            ;;
        22)
            [[ "$TRANSPORT_LAST_HTTP_CODE" == 5[0-9][0-9] ]]
            ;;
        *)
            return 1
            ;;
    esac
}
