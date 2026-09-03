#!/bin/bash

check_connectivity() {

    # Get default gateway
    DEFAULT_GATEWAY=$(ip route | awk '/^default/ {print $3; exit}')

    # Check gateway connectivity
    if [[ -n "$DEFAULT_GATEWAY" ]] && \
       ping -c 1 -W "$CONNECTIVITY_TIMEOUT" "$DEFAULT_GATEWAY" >/dev/null 2>&1; then
        GATEWAY_STATUS="OK"
    else
        GATEWAY_STATUS="FAILED"
    fi

    # Check DNS resolution
    if getent hosts "$CONNECTIVITY_HOST" >/dev/null 2>&1; then
        DNS_STATUS="OK"
    else
        DNS_STATUS="FAILED"
    fi

    # Check external HTTPS connectivity
    if curl -IsS --max-time "$CONNECTIVITY_TIMEOUT" \
        "$HEALTHCHECK_URL" >/dev/null 2>&1; then
        INTERNET_STATUS="OK"
    else
        INTERNET_STATUS="FAILED"
    fi

    # Determine overall connectivity status
    if [[ "$GATEWAY_STATUS" == "OK" &&
          "$DNS_STATUS" == "OK" &&
          "$INTERNET_STATUS" == "OK" ]]; then
        CONNECTIVITY_STATUS="OK"
    else
        CONNECTIVITY_STATUS="CRITICAL"
    fi

    echo "Gateway Reachability  : ${GATEWAY_STATUS}"
    echo "DNS Resolution        : ${DNS_STATUS}"
    echo "Internet Connectivity : ${INTERNET_STATUS}"
    echo "Connectivity Status   : ${CONNECTIVITY_STATUS}"
}
