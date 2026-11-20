#!/bin/bash

# InfraGuard
# HTTP Transport


# Description of the last failed delivery, for the caller to log.
# The transport itself prints nothing: during a Master outage every
# message fails, and the runtime logs the problem once instead.
TRANSPORT_LAST_ERROR=""

# curl exit code and HTTP status (000 when there was no reply) of the
# last attempt, so callers can tell an unreachable Master from a
# rejected message (is_master_unreachable).
TRANSPORT_LAST_RC=0
TRANSPORT_LAST_HTTP_CODE="000"


# Send a message with bounded HTTP execution and explicit transport status.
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

    # The Master's reply body is not needed: success is the HTTP status.
    # Discarding it stops one JSON line per message reaching the journal.
    # --write-out prints the HTTP status (000 when there was no reply)
    # after curl's own error message, if any.
    if output="$(
        curl \
            --silent \
            --show-error \
            --fail \
            --connect-timeout 5 \
            --max-time 15 \
            --request POST \
            --header "Content-Type: application/json" \
            --data "$message" \
            --output /dev/null \
            --write-out '%{http_code}' \
            "$endpoint" 2>&1
    )"; then

        TRANSPORT_LAST_HTTP_CODE="$output"
        return 0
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
        6|7|28|35|52|55|56)
            TRANSPORT_LAST_ERROR="Connectivity failure (curl exit=$rc): ${detail:-no details}"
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

# Identify failures attributable to HTTP delivery.
is_http_delivery_failure() {
    local rc="$1"

    case "$rc" in
        6|7|18|22|28|35|52|55|56|60)
            return 0
            ;;
        *)
            return 1
            ;;
    esac
}


# True when the last attempt failed because the Master could not take
# the message: no connection, a timeout, or an HTTP 5xx reply. False for
# a 4xx reply, which means the Master read the message and refused it,
# so sending it again would fail the same way.
is_master_unreachable() {

    case "$TRANSPORT_LAST_RC" in
        6|7|18|28|35|52|55|56)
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
