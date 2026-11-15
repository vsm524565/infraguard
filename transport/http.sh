#!/bin/bash

# InfraGuard
# HTTP Transport


# Description of the last failed delivery, for the caller to log.
# The transport itself prints nothing: during a Master outage every
# message fails, and the runtime logs the problem once instead.
TRANSPORT_LAST_ERROR=""


# Send a message with bounded HTTP execution and explicit transport status.
send_message_http() {

    local endpoint="$1"
    local message="$2"
    local output
    local rc
    local http_code
    local detail

    TRANSPORT_LAST_ERROR=""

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