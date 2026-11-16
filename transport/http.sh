#!/bin/bash

# InfraGuard
# HTTP Transport


# Send a message with bounded HTTP execution and explicit transport status.
send_message_http() {

    local endpoint="$1"
    local message="$2"
    local rc

    if curl \
        --silent \
        --show-error \
        --fail \
        --connect-timeout 5 \
        --max-time 15 \
        --request POST \
        --header "Content-Type: application/json" \
        --data "$message" \
        "$endpoint"; then

        return 0
    else
        rc=$?
    fi

    case "$rc" in
        6|7|28|35|52|55|56)
            printf '[TRANSPORT] Connectivity failure: curl exit=%s\n' \
                "$rc" >&2
            ;;
        22)
            printf '[TRANSPORT] HTTP request rejected by server.\n' >&2
            ;;
        *)
            printf '[TRANSPORT] Unexpected HTTP transport error: %s\n' \
                "$rc" >&2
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