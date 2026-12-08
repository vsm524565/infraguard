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
    if [[ "$DNS_STATUS" != "OK" || "$INTERNET_STATUS" != "OK" ]]; then
        CONNECTIVITY_STATUS="CRITICAL"
    elif [[ "$GATEWAY_STATUS" != "OK" ]]; then
        # Gateways can decline ICMP while routing the working HTTPS traffic.
        CONNECTIVITY_STATUS="WARNING"
    else
        CONNECTIVITY_STATUS="OK"
    fi

    create_result \
        "connectivity" \
        "$RUN_TIMESTAMP" \
        "$CONNECTIVITY_STATUS"

    set_result_metric "gateway_status" "$GATEWAY_STATUS"
    set_result_metric "dns_status" "$DNS_STATUS"
    set_result_metric "internet_status" "$INTERNET_STATUS"
    set_result_metric "connectivity_status" "$CONNECTIVITY_STATUS"
}
